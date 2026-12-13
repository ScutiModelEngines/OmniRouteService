"""Build OmniRoute combos from the live model list: `pull`, edit the CSV, `push`.

pull   reads every model from /v1/models and writes _omniroute_models.csv with a proposed combo per row.
test   sends a tiny request to every model in a combo and writes _omniroute_tests.csv (`test 20` tries 20).
push   creates or updates one combo per name in the `combo` column (row order = fallback order).
       When a test log exists, chat combos keep only the models whose result is ok,
       and other combos lose the models that tested dead.
score  scores each source from the test log into _omniroute_sources.csv; a full `test` runs it itself.
refresh asks every active connection to import its current model list.
weekly refresh, pull, test (known paid models are not sent anything), then ask to push the combos, then ask to score the sources.
       pull rewrites the CSV, so hand edits to it are lost.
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
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import free
import model_test
import sources
import tiers

URL = os.environ.get("OMNIROUTE_URL", "http://scutiserver1.local:29651").rstrip("/")
HERE = Path(__file__).resolve().parent.parent
CSV_PATH = HERE / "_omniroute_models.csv"
TEST_PATH = HERE / "_omniroute_tests.csv"
SOURCES_PATH = HERE / "_omniroute_sources.csv"
CHAT_COMBOS = {"light", "standard", "heavy", "extreme", "chats"}  # chats: models that answered without calling a tool
# Model id prefix -> public API of that provider, for the free check.
PRICE_URLS = {"naga": "https://api.naga.ac/v1", "naga-ac": "https://api.naga.ac/v1", "naga-ai": "https://api.naga.ac/v1",
              "llmgateway": "https://api.llmgateway.io/v1", "fastrouter": "https://api.fastrouter.ai/api/v1",
              "meganova-ai": "https://api.meganova.ai/v1", "ofoxai": "https://api.ofox.ai/v1",
              "routeway": "https://api.routeway.ai/v1", "runcrate": "https://api.runcrate.ai/v1",
              "novita": "https://api.novita.ai/openai", "inet": "https://api.inference.net/v1",
              "mnn-ai": "https://api.mnnai.ru/v1", "openrouter": "https://openrouter.ai/api/v1"}
# One vector size for combo/embeddings. Changing it means re-indexing whatever stored the old vectors.
EMBED_DIM = 1024
PREFIX = "combo/"  # saved combo names are PREFIX + the short name used in the CSV
STRATEGY = "round-robin"
CHAT_STRATEGY = "priority"  # best model first, the next one only when it fails
COMBOS = ["light", "standard", "heavy", "extreme", "chats", "video", "embeddings", "rerank", "image",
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


def refresh() -> None:
    """Import each active connection's model list; its own free-only setting still applies."""
    key = token()
    active = [c for c in call("GET", "/api/providers", key)["connections"] if c.get("isActive")]

    def sync(connection: dict) -> str:
        try:
            call("POST", f"/api/providers/{connection['id']}/sync-models?mode=import", key)
            return ""
        except (OSError, RuntimeError, ValueError) as error:
            return f"{connection.get('provider')}: {str(error)[-120:]}"

    print(f"importing model lists from {len(active)} connections")
    with ThreadPoolExecutor(4) as pool:
        failed = [f for f in pool.map(sync, active) if f]
    for line in failed:
        print("could not import", line)
    print(f"{len(active) - len(failed)} of {len(active)} connections imported")


def price_of(lists: dict, model_id: str) -> str:
    """The published price verdict for a `provider/model` id, "" when unknown."""
    prefix, _, name = model_id.partition("/")
    return lists.get(PRICE_URLS.get(prefix), {}).get(name, "")


def test(limit: str = "", then_score: bool = True) -> None:
    """Test the models that sit in a combo."""
    combo_of = {r["id"]: r["combo"].strip() for r in read_csv(CSV_PATH) if r["combo"].strip()}
    skip = sources.not_due(source_state(), date.today())
    models = [m for m, c in combo_of.items() if c not in CHAT_COMBOS or sources.source_of(m) not in skip]
    if skip:
        print(f"not testing {len(skip)} disabled sources until their monthly check")
    if limit:
        models = models[:int(limit)]
    lists = free.price_lists(sorted(set(PRICE_URLS.values())))
    paid = [m for m in models if price_of(lists, m) == "no"]
    models = [m for m in models if m not in set(paid)]
    if paid:
        print(f"not testing {len(paid)} paid models")
    key = token()
    all_combos(key)  # fail early on a wrong key or a server that is down
    print(f"testing {len(models)} models, this can take hours for the full list")
    send = lambda url, key, model: model_test.probe(url, key, model, combo_of[model])
    counts = asyncio.run(model_test.run(URL, key, models, TEST_PATH, send))
    print(dict(counts), "| log:", TEST_PATH)
    with TEST_PATH.open("a", newline="", encoding="utf-8") as file:  # logged so push can leave them out
        writer = csv.DictWriter(file, model_test.FIELDS, restval="")
        writer.writerows({"id": m, "combo": combo_of[m], "status": "paid", "tested_at": date.today().isoformat()}
                         for m in paid)
    print("free:", free.annotate(TEST_PATH, lambda r: free.verdict(r["id"], r["status"], price_of(lists, r["id"]))))
    if then_score and not limit:  # a trial run is too small to judge a source
        score()


def source_state() -> list[dict]:
    return read_csv(SOURCES_PATH) if SOURCES_PATH.exists() else []


def usage(key: str) -> dict[str, int]:
    """Successful combo requests per source in the last 7 days. The model test does not use combos."""
    owners = {m["id"].split("/")[0]: m.get("owned_by") for m in call("GET", "/v1/models", key)["data"]}
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    # shortcut: reads at most 10000 log rows and only what the server still keeps; use a stored
    # per-week total if combo traffic grows past that.
    logs = call("GET", "/api/usage/call-logs?combo=1&limit=10000", key)
    counts = Counter(r["provider"] for r in logs if r["status"] == 200 and r["timestamp"] >= since)
    return {alias: counts[owner] for alias, owner in owners.items()}


def score() -> None:
    # Only chat results judge a source; a log without the combo column is all chat.
    results = [r for r in read_csv(TEST_PATH) if r.get("combo", "light") in CHAT_COMBOS and r["status"] != "paid"]
    key = token()
    try:
        uses = usage(key)
    except (OSError, RuntimeError, KeyError, TypeError) as error:
        print(f"warning: no usage data, scoring without the bonus ({error})")
        uses = {}
    before = source_state()
    after = sources.update(before, results, uses)
    with SOURCES_PATH.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, sources.FIELDS)
        writer.writeheader()
        writer.writerows(after)
    was_off, off = sources.disabled(before), sources.disabled(after)
    for r in after:
        if str(r["warnings"]) != "0" and r["source"] not in off:
            print(f"warning: {r['source']} scored {r['score']}")
    print("newly disabled:", sorted(off - was_off) or "none", "| enabled again:", sorted(was_off - off) or "none")
    print(f"{len(off)} of {len(after)} sources disabled | {SOURCES_PATH}")


def working_only(rows: list[dict], results: list[dict], off: set[str] = frozenset(),
                 current: dict[str, set[str]] = {}) -> list[dict]:
    """Drop chat-combo rows that did not test ok, then put the smartest and fastest first.

    A model already in a chat combo (`current`) stays unless it is dead or paid: a rate limit or timeout can pass.
    Other combos only lose rows that tested dead, and stay in file order.
    """
    dead = {r["id"] for r in results if r["status"] in model_test.DEAD or r.get("free") == "no"}
    no_tools = {r["id"] for r in results if r.get("tools") == "no"}
    # A model that answered without calling the test tool leaves its tier for combo/chats. The tiers keep only
    # models that did call it, unless the log has no tool data at all (a log from before the tool test).
    answered = {r["id"] for r in results if r["status"] == "ok"}
    held = {m for members in current.values() for m in members
            if m not in answered and m not in dead and sources.source_of(m) not in off}
    stay_chats = held & current.get("chats", set())
    rows = [{**r, "combo": "chats"} if r["combo"].strip() in CHAT_COMBOS and r["id"] in no_tools | stay_chats else r
            for r in rows]
    tool_models = {r["id"] for r in results if r.get("tools") == "yes"}
    needs_tools = bool(tool_models or no_tools)
    seconds = {r["id"]: float(r["seconds"]) for r in results
               if r["status"] == "ok" and r.get("free") != "no" and sources.source_of(r["id"]) not in off}
    kept = [r for r in rows
            if (r["id"] in seconds or r["id"] in held if r["combo"].strip() in CHAT_COMBOS else r["id"] not in dead)]
    kept = [r for r in kept
            if r["combo"].strip() in COMBOS[4:] or not needs_tools or r["id"] in tool_models or r["id"] in held]
    sizes = {r["id"]: r["detail"] for r in results if str(r.get("detail", "")).startswith("dim=")}
    if sizes:  # a log from before sizes were recorded filters nothing here
        kept = [r for r in kept if r["combo"].strip() != "embeddings" or sizes.get(r["id"]) == f"dim={EMBED_DIM}"]
    return sorted(kept, key=lambda r: (-int(r["score"]), seconds.get(r["id"], float("inf"))) if r["combo"].strip() in CHAT_COMBOS else (0, 0))


def members(combo: dict) -> list[str]:
    return [m if isinstance(m, str) else m["model"] for m in combo.get("models", [])]


def prune(groups: dict[str, list[str]], saved: list[dict], listed: set[str]) -> list[str]:
    """For a combo with no working model, keep its old list minus the names the server no longer lists.

    Adds those lists to `groups` and returns the warnings to print.
    """
    notes = []
    for combo in saved:
        name = combo["name"].removeprefix(PREFIX)
        if not combo["name"].startswith(PREFIX) or name not in COMBOS or name in groups:
            continue
        old = members(combo)
        left = [m for m in old if m in listed]
        if left and left != old:
            groups[name] = left
            notes.append(f"{combo['name']}: removing {len(old) - len(left)} models the server no longer lists")
        elif old and not left:  # an empty combo would fail just the same
            notes.append(f"warning: the server lists none of {combo['name']}'s models any more; fix it by hand")
    return notes


def push(ask: bool = True) -> None:
    rows = read_csv(CSV_PATH)
    key = token()
    saved = all_combos(key)
    if TEST_PATH.exists():
        current = {c["name"].removeprefix(PREFIX): set(members(c))
                   for c in saved if c["name"].removeprefix(PREFIX) in CHAT_COMBOS}
        kept = working_only(rows, read_csv(TEST_PATH), sources.disabled(source_state()), current)
        tested = time.strftime("%Y-%m-%d %H:%M", time.localtime(TEST_PATH.stat().st_mtime))
        print(f"test log from {tested}: {len(rows) - len(kept)} models left out (failed, dead or disabled source)")
        rows = kept
    else:
        print("no test log, pushing the CSV unfiltered")
    groups = plan(rows)
    for name in sorted({r["combo"].strip() for r in read_csv(CSV_PATH) if r["combo"].strip()} - groups.keys()):
        print(f"warning: no working model for {PREFIX}{name}; the server keeps its old list")
    existing = {c["name"]: c["id"] for c in saved}
    listed = {m["id"] for kind in KINDS
              for m in call("GET", "/v1/models?" + urllib.parse.urlencode({"kind": kind}), key).get("data", [])}
    if listed:  # an empty answer means the server is not ready, not that every model is gone
        for note in prune(groups, saved, listed):
            print(note)
    if "embeddings" in groups:
        # The server judges by the size in its catalog, which can differ from what the model returns.
        listed = {m["id"]: m.get("dimensions") for m in call("GET", "/v1/models?kind=embedding", key)["data"]}
        groups["embeddings"] = [m for m in groups["embeddings"] if listed.get(m) in (None, EMBED_DIM)]
    for name in COMBOS:
        if name in groups:
            print(f"{PREFIX}{name}: {len(groups[name])} models, {'update' if PREFIX + name in existing else 'create'}")
    if not groups or ask and not confirm("Apply?"):
        print("Nothing changed.")
        return
    for name, models in groups.items():
        full = PREFIX + name
        body = {"name": full, "models": models, "strategy": CHAT_STRATEGY if name in CHAT_COMBOS | {"embeddings"} else STRATEGY}
        try:
            if full in existing:
                call("PUT", f"/api/combos/{existing[full]}", key, body)
            else:
                call("POST", "/api/combos", key, body)
            print(f"{full}: done")
        except RuntimeError as error:
            print(f"{full}: FAILED {error}")


def confirm(question: str) -> bool:
    return input(f"{question} [y/N] ").strip().lower() == "y"


def weekly() -> None:
    os.environ["OMNIROUTE_API_KEY"] = token()  # ask once for all steps
    refresh()
    pull()
    test(then_score=False)
    if confirm("Apply the results (push the working models into the combos)?"):
        push(ask=False)
    if confirm("Score the sources from this test?"):
        score()


def check() -> None:
    free.check()
    pair = [{"id": i, "combo": "heavy", "score": "80"} for i in ("agent", "talker")]
    log = [{"id": "agent", "status": "ok", "seconds": "1", "tools": "yes"},
           {"id": "talker", "status": "ok", "seconds": "1", "tools": "no"}]
    assert [(r["id"], r["combo"]) for r in working_only(pair, log)] == [("agent", "heavy"), ("talker", "chats")]
    blind = [{"id": "agent", "status": "ok", "seconds": "1", "tools": ""}]
    assert [r["id"] for r in working_only(pair, blind)] == ["agent"]  # no tool data: tiers stay as they were
    assert model_test.payload("a/b", "heavy", True)[1].count(b"report_ok") == 2
    log = [{"id": "agent", "status": "ok", "seconds": "1", "tools": "yes"},
           {"id": "talker", "status": "rate_limit", "seconds": "1", "tools": ""}]
    assert [r["id"] for r in working_only(pair, log)] == ["agent"]
    assert [(r["id"], r["combo"]) for r in working_only(pair, log, current={"chats": {"talker"}})] == [
        ("agent", "heavy"), ("talker", "chats")]
    assert [r["id"] for r in working_only(pair, log, current={"heavy": {"talker"}})] == ["agent", "talker"]
    log[1]["status"] = "not_found"
    assert [r["id"] for r in working_only(pair, log, current={"heavy": {"talker"}})] == ["agent"]
    saved = [{"name": PREFIX + n, "models": m} for n, m in (("heavy", ["a", "gone"]), ("light", ["gone"]), ("chats", ["a"]))]
    groups = {}
    assert len(prune(groups, saved, {"a"})) == 2 and groups == {"heavy": ["a"]}
    vectors = [{"id": i, "combo": "embeddings", "score": "0"} for i in ("same", "other")]
    sized = [{"id": "same", "status": "ok", "seconds": "1", "detail": f"dim={EMBED_DIM}"},
             {"id": "other", "status": "ok", "seconds": "1", "detail": "dim=7"}]
    assert [r["id"] for r in working_only(vectors, sized)] == ["same"]
    def log(day: str, *statuses: str) -> list[dict]:
        return [{"id": f"{s}/m", "status": v, "tested_at": day} for s, v in zip(("good", "bad"), statuses)]
    one = sources.update([], log("2026-01-05", "ok", "timeout"), {})
    assert sources.disabled(sources.update(one, log("2026-01-06", "ok", "timeout"), {})) == set()  # same week, one warning
    two = sources.update(one, log("2026-01-12", "ok", "timeout"), {})
    assert sources.disabled(one) == set() and sources.disabled(two) == {"bad"}
    assert sources.not_due(two, date(2026, 1, 19)) == {"bad"} and not sources.not_due(two, date(2026, 2, 9))
    assert sources.disabled(sources.update(two, log("2026-02-09", "ok", "ok"), {})) == set()
    used = sources.update([], log("2026-01-05", "ok", "timeout"), {"bad": 5})
    assert {r["source"]: r["score"] for r in used} == {"good": 100, "bad": 10}
    cold = [{"id": f"cold/{i}", "status": "bad_request", "tested_at": "2026-01-05", "detail": "(reset after 23h)"} for i in (1, 2)]
    assert [r["source"] for r in sources.update([], log("2026-01-05", "ok") + cold, {})] == ["good"]
    rows = [{"id": i, "combo": c, "score": s} for i, c, s in
            [("slow", "light", "40"), ("dead", "light", "50"), ("fast", "light", "40"), ("best", "light", "45"), ("img", "image", "30")]]
    log = [{"id": "slow", "status": "ok", "seconds": "9.0"}, {"id": "dead", "status": "timeout", "seconds": "45.0"},
           {"id": "fast", "status": "ok", "seconds": "1.0"}, {"id": "best", "status": "ok", "seconds": "5.0"}]
    assert [r["id"] for r in working_only(rows, log) if r["combo"] == "light"] == ["best", "fast", "slow"]
    assert [r["id"] for r in working_only(rows, log) if r["combo"] == "image"] == ["img"]
    assert not [r for r in working_only(rows, [*log, {"id": "img", "status": "invalid"}]) if r["combo"] == "image"]
    assert model_test.payload("a/b", "rerank")[0] == "/v1/rerank" and b"RIFF" in model_test.payload("a/b", "transcription")[1]
    assert model_test.verdict({"choices": [{"message": {"content": "OK"}}]})[0] == "ok"
    assert model_test.verdict({"choices": []})[0] == "empty"
    assert model_test.verdict({"error": {"message": "x"}})[0] == "error"
    assert chat_combo(98) == "extreme" and chat_combo(80) == "heavy" and chat_combo(60) == "standard"
    assert chat_combo(40) == "light" and chat_combo(22) == ""
    assert classify("chat", "typhoon/typhoon-ocr-v1.5")[0] == ""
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
    commands = {"refresh": refresh, "pull": pull, "test": test, "score": score, "push": push, "weekly": weekly, "check": check}
    command = commands.get(sys.argv[1] if len(sys.argv) > 1 else "")
    if command is None:
        sys.exit("usage: combos.py refresh|pull|test [N]|score|push|weekly|check")
    try:
        command(*sys.argv[2:3])
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        sys.exit(str(error))
