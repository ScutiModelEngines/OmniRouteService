"""Build OmniRoute combos from the live model list: `pull`, edit the CSV, `push`.

pull   reads every model from /v1/models and writes _omniroute_models.csv with a proposed combo per row.
test   sends a tiny request to every chat-combo model and writes _omniroute_tests.csv (`test 20` tries 20).
push   creates or updates one combo per name in the `combo` column (row order = fallback order).
       When a test log exists, chat combos keep only the models whose result is ok.
weekly pull, test, push. pull rewrites the CSV, so hand edits to it are lost.
check  runs the offline self-check.

Credentials: OMNIROUTE_API_KEY in the environment or in .env.client (not .env, which Docker passes
into the container). The key needs the `manage` scope; create it under API Manager in the dashboard.
Set OMNIROUTE_URL for another server.
"""
import asyncio
import csv
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import model_test
import tiers

URL = os.environ.get("OMNIROUTE_URL", "http://scutiserver1.local:29651").rstrip("/")
HERE = Path(__file__).resolve().parent.parent
CSV_PATH = HERE / "_omniroute_models.csv"
TEST_PATH = HERE / "_omniroute_tests.csv"
CHAT_COMBOS = {"light", "standard", "heavy", "extreme"}
PREFIX = "combo/"  # saved combo names are PREFIX + the short name used in the CSV
STRATEGY = "round-robin"
CHAT_STRATEGY = "priority"  # best model first, the next one only when it fails
COMBOS = ["light", "standard", "heavy", "extreme", "video", "embeddings", "rerank", "image",
          "transcription", "speech", "music"]
KINDS = ["chat", "audio", "embedding", "rerank", "image", "video", "music"]  # moderation gets no combo
KIND_COMBO = {"embedding": "embeddings", "rerank": "rerank", "image": "image", "video": "video", "music": "music"}
TRANSCRIBE = re.compile(r"whisper|transcri|stt|speech-to-text|scribe|asr|parakeet|canary|moonshine|listen|voxtral|speechmatics|nova-|chirp")
SPEAK = re.compile(r"tts|text-to-speech|speech|voice|eleven|kokoro|orpheus|bark|piper|kitten|aura|sonic|chatterbox|fastpitch|tacotron")
# Gateways list many media models as chat; route them by name.
IMAGE_NAME = re.compile(r"flux|diffusion|sdxl|stable-image|midjourney|dall-e|gpt-image|imagen|juggernaut|seedream|nano-banana|recraft|ideogram|hidream|qwen-image|image-(edit|gen)")
VIDEO_NAME = re.compile(r"wan-?2|veo-?\d|sora|kling|seedance|hailuo|runway|omnihuman|pika|ltx-video|video")
EMBED_NAME = re.compile(r"embed")
RERANK_NAME = re.compile(r"rerank")
# Variants of another entry, not separate models.
SKIP_VARIANT = re.compile(r"^no-think/|:batch$|^~|/~")
SKIP_CHAT = re.compile(r"^auto(/|$)")  # built-in OmniRoute routes, not models


def chat_combo(score: int) -> str:
    """Tier a chat model by its 0-100 score; guard and tiny models (score < 30) get no combo."""
    if score < 30:
        return ""
    return "extreme" if score >= 90 else "heavy" if score >= 78 else "standard" if score >= 55 else "light"


def audio_combo(model_id: str) -> str:
    """Transcription or speech by name; blank when the name does not say, so the user decides."""
    name = model_id.lower()
    if TRANSCRIBE.search(name):
        return "transcription"
    return "speech" if SPEAK.search(name) else ""


def classify(kind: str, model_id: str) -> tuple[str, int]:
    """Return (combo, score) for one catalog row."""
    score = tiers.intel(model_id.lower())[0]
    if kind == "chat":
        name = model_id.lower()
        for rx, combo in ((IMAGE_NAME, "image"), (VIDEO_NAME, "video"), (RERANK_NAME, "rerank"), (EMBED_NAME, "embeddings")):
            if rx.search(name):
                return combo, score
        return chat_combo(score), score
    if kind == "audio":
        return audio_combo(model_id), score
    return KIND_COMBO.get(kind, ""), score


def token() -> str:
    if os.environ.get("OMNIROUTE_API_KEY"):
        return os.environ["OMNIROUTE_API_KEY"]
    try:
        for line in (HERE / ".env.client").read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "OMNIROUTE_API_KEY":
                return value.strip().strip("\"'")
    except OSError:
        pass
    return getpass.getpass("OmniRoute API key (manage scope): ")


def call(method: str, path: str, key: str, body: dict | None = None):
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(URL + path, data, headers, method=method)
    for attempt in range(6):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            # 503 catalog_build_timeout: the server is still building its model list, so wait and retry.
            if error.code == 503 and method == "GET" and attempt < 5:
                time.sleep(10)
                continue
            raise RuntimeError(f"{method} {path}: {error.code} {error.read().decode()[:300]}") from None


def all_combos(key: str) -> list[dict]:
    """Every saved combo; the API caps a page at 200."""
    found: list[dict] = []
    while True:
        page = call("GET", f"/api/combos?limit=200&offset={len(found)}", key)
        found += page.get("combos", [])
        if not page.get("combos") or len(found) >= page.get("total", 0):
            return found


def pull() -> None:
    key = token()
    combo_names = {c["name"] for c in all_combos(key)}
    rows = []
    for kind in KINDS:
        listing = call("GET", "/v1/models?" + urllib.parse.urlencode({"kind": kind}), key)
        if listing.get("has_more"):
            print(f"warning: {kind} list is paged, only the first page was read")
        for model in listing.get("data", []):
            model_id = model["id"]
            if model_id in combo_names or SKIP_VARIANT.search(model_id) or (kind == "chat" and SKIP_CHAT.match(model_id)):
                continue
            combo, score = classify(kind, model_id)
            rows.append({"id": model_id, "kind": kind, "score": score, "combo": combo})
    rows.sort(key=lambda r: (COMBOS.index(r["combo"]) if r["combo"] else 99, -r["score"], r["id"]))
    with CSV_PATH.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, ["id", "kind", "score", "combo"])
        writer.writeheader()
        writer.writerows(rows)
    counts = {name: sum(r["combo"] == name for r in rows) for name in COMBOS}
    print(f"{len(rows)} models written to {CSV_PATH}")
    print(counts, "| no combo:", sum(not r["combo"] for r in rows))


def plan(rows: list[dict]) -> dict[str, list[str]]:
    """Group model ids by short combo name, keeping row order. Raises on an unknown combo name."""
    groups: dict[str, list[str]] = {}
    for row in rows:
        name = row["combo"].strip()
        if not name:
            continue
        if name not in COMBOS:
            raise ValueError(f"unknown combo {name!r} for {row['id']}; use one of {COMBOS}")
        groups.setdefault(name, []).append(row["id"])
    return groups


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def test(limit: str = "") -> None:
    """Test the models that sit in a chat combo."""
    models = [r["id"] for r in read_csv(CSV_PATH) if r["combo"].strip() in CHAT_COMBOS]
    if limit:
        models = models[:int(limit)]
    key = token()
    all_combos(key)  # fail early on a wrong key or a server that is down
    print(f"testing {len(models)} models, this can take hours for the full list")
    counts = asyncio.run(model_test.run(URL, key, models, TEST_PATH))
    print(dict(counts), "| log:", TEST_PATH)


def working_only(rows: list[dict], results: list[dict]) -> list[dict]:
    """Drop chat-combo rows that did not test ok, then put the smartest and fastest first.

    Other combos are not tested, so their rows stay in file order.
    """
    seconds = {r["id"]: float(r["seconds"]) for r in results if r["status"] == "ok"}
    kept = [r for r in rows if r["combo"].strip() not in CHAT_COMBOS or r["id"] in seconds]
    return sorted(kept, key=lambda r: (-int(r["score"]), seconds[r["id"]]) if r["combo"].strip() in CHAT_COMBOS else (0, 0))


def push() -> None:
    rows = read_csv(CSV_PATH)
    if TEST_PATH.exists():
        kept = working_only(rows, read_csv(TEST_PATH))
        tested = time.strftime("%Y-%m-%d %H:%M", time.localtime(TEST_PATH.stat().st_mtime))
        print(f"test log from {tested}: {len(rows) - len(kept)} chat models left out (failed or not tested)")
        rows = kept
    else:
        print("no test log, pushing the CSV unfiltered")
    groups = plan(rows)
    for name in sorted(CHAT_COMBOS - groups.keys()):
        print(f"warning: no working model for {PREFIX}{name}; the server keeps its old list")
    key = token()
    existing = {c["name"]: c["id"] for c in all_combos(key)}
    for name in COMBOS:
        if name in groups:
            print(f"{PREFIX}{name}: {len(groups[name])} models, {'update' if PREFIX + name in existing else 'create'}")
    if not groups or input("Apply? [y/N] ").lower() != "y":
        print("Nothing changed.")
        return
    for name, models in groups.items():
        full = PREFIX + name
        body = {"name": full, "models": models, "strategy": CHAT_STRATEGY if name in CHAT_COMBOS else STRATEGY}
        try:
            if full in existing:
                call("PUT", f"/api/combos/{existing[full]}", key, body)
            else:
                call("POST", "/api/combos", key, body)
            print(f"{full}: done")
        except RuntimeError as error:
            print(f"{full}: FAILED {error}")


def weekly() -> None:
    os.environ["OMNIROUTE_API_KEY"] = token()  # ask once for all three steps
    pull()
    test()
    push()


def check() -> None:
    rows = [{"id": i, "combo": c, "score": s} for i, c, s in
            [("slow", "light", "40"), ("dead", "light", "50"), ("fast", "light", "40"), ("best", "light", "45"), ("img", "image", "30")]]
    log = [{"id": "slow", "status": "ok", "seconds": "9.0"}, {"id": "dead", "status": "timeout", "seconds": "45.0"},
           {"id": "fast", "status": "ok", "seconds": "1.0"}, {"id": "best", "status": "ok", "seconds": "5.0"}]
    assert [r["id"] for r in working_only(rows, log) if r["combo"] == "light"] == ["best", "fast", "slow"]
    assert [r["id"] for r in working_only(rows, log) if r["combo"] == "image"] == ["img"]
    assert model_test.verdict({"choices": [{"message": {"content": "OK"}}]})[0] == "ok"
    assert model_test.verdict({"choices": []})[0] == "empty"
    assert model_test.verdict({"error": {"message": "x"}})[0] == "error"
    assert chat_combo(98) == "extreme" and chat_combo(80) == "heavy" and chat_combo(60) == "standard"
    assert chat_combo(40) == "light" and chat_combo(22) == ""
    assert audio_combo("openai/whisper-large-v3") == "transcription"
    assert audio_combo("elevenlabs/eleven-multilingual-tts") == "speech" and audio_combo("x/foo") == ""
    assert classify("chat", "naga-ac/rundiffusion/juggernaut-flux-lightning")[0] == "image"
    assert classify("chat", "x/wan-2.2-a14b-turbo")[0] == "video"
    assert classify("embedding", "jina-ai/jina-embeddings-v5")[0] == "embeddings"
    assert classify("rerank", "jina-ai/jina-reranker-v3.5")[0] == "rerank"
    rows = [{"id": "a", "combo": "light"}, {"id": "b", "combo": ""}, {"id": "c", "combo": "light"}]
    assert plan(rows) == {"light": ["a", "c"]}
    try:
        plan([{"id": "z", "combo": "huge"}])
    except ValueError:
        print("ok")
    else:
        raise AssertionError("unknown combo accepted")


if __name__ == "__main__":
    commands = {"pull": pull, "test": test, "push": push, "weekly": weekly, "check": check}
    command = commands.get(sys.argv[1] if len(sys.argv) > 1 else "")
    if command is None:
        sys.exit("usage: combos.py pull|test [N]|push|weekly|check")
    try:
        command(*sys.argv[2:3])
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        sys.exit(str(error))
