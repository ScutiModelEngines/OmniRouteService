"""Send one tiny request to each model and log whether it answered.

Chat, embeddings, rerank, speech and transcription models get a real request. Image, video and music
generation costs money, so those get a request without a prompt: it only finds models the server rejects.

Runs requests concurrently, with a cap per provider so the test does not cause its own rate limits.
Each result is written as soon as it arrives, so a stopped run still leaves a log.
"""
import asyncio
import csv
import io
import json
import re
import time
import urllib.error
import urllib.request
import wave
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

FIELDS = ["id", "combo", "status", "tools", "http", "seconds", "detail", "tested_at"]
TOTAL, PER_PROVIDER, TIMEOUT = 32, 4, 45  # raise for speed; too high makes false rate_limit results
HTTP_STATUS = {401: "auth", 403: "auth", 402: "no_credit", 404: "not_found", 408: "timeout", 429: "rate_limit"}
# Results that remove a model from a non-chat combo. A bad_request there can be our payload, so it stays.
DEAD = {"not_found", "invalid", "auth", "no_credit", "server_error", "connection"}
# Server replies that mean it can never serve this model on this endpoint.
UNSUPPORTED = ("Use format: provider/model", "Unknown embedding provider", "Model not supported by provider")
RETRY = {"rate_limit", "timeout", "server_error", "connection"}
# The router's own limit (not a provider's): the request never reached a model, so wait and send it again.
LIMITED = re.compile(r"Rate limit exceeded: more than \d+ requests per minute\. Retry in (\d+)")


CREDIT = re.compile(r"credit|balance|payment required|insufficient[ _](funds|quota)|top ?up", re.I)


def verdict(body: dict) -> tuple[str, str]:
    """Judge a 200 reply: ok only when the model returned some text."""
    if body.get("error"):
        return "error", json.dumps(body["error"])
    message = ((body.get("choices") or [{}])[0] or {}).get("message") or {}
    if any(message.get(k) for k in ("content", "reasoning_content", "reasoning", "tool_calls")):
        return "ok", ""
    return "empty", "no text in reply"


PATHS = {"embeddings": "/v1/embeddings", "rerank": "/v1/rerank", "speech": "/v1/audio/speech",
         "transcription": "/v1/audio/transcriptions", "image": "/v1/images/generations",
         "video": "/v1/videos/generations", "music": "/v1/music/generations"}


TOOL = {"type": "function", "function": {"name": "report_ok", "description": "Call this to answer.",
                                        "parameters": {"type": "object", "properties": {}}}}


def payload(model: str, combo: str, tools: bool = False) -> tuple[str, bytes, str]:
    """Return (path, body, content type) for the test request of one combo."""
    if combo == "transcription":
        audio = io.BytesIO()
        with wave.open(audio, "wb") as clip:
            clip.setparams((1, 2, 16000, 0, "NONE", ""))
            clip.writeframes(bytes(32000))  # one second of silence
        head = (f'--clip\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'
                '--clip\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
                'Content-Type: audio/wav\r\n\r\n')
        return PATHS[combo], head.encode() + audio.getvalue() + b"\r\n--clip--\r\n", "multipart/form-data; boundary=clip"
    extra = {"embeddings": {"input": "ok"}, "rerank": {"query": "ok", "documents": ["ok"]},
             "speech": {"input": "ok", "voice": "alloy"}, "image": {}, "video": {}, "music": {}}
    if combo in extra:
        path, body = PATHS[combo], {"model": model, **extra[combo]}
    else:
        path = "/v1/chat/completions"
        body = {"model": model, "messages": [{"role": "user", "content": "Reply with the word OK."}],
                "max_tokens": 256, "stream": False}
        if tools:
            body["messages"][0]["content"] = "Call the function report_ok."
            body["tools"] = [TOOL]
    return path, json.dumps(body).encode(), "application/json"


def probe(url: str, key: str, model: str, combo: str = "light") -> dict:
    """Test one model in a worker thread. A chat model is asked to call a tool; `tools` says if it did."""
    if combo in PATHS:
        return send_one(url, key, model, combo, False)
    result = send_one(url, key, model, combo, True)
    if result["status"] == "bad_request" and re.search("tool|function", result["detail"], re.I):
        result = {**send_one(url, key, model, combo, False), "tools": "no"}  # it refuses tools: plain chat only
    return result


def send_one(url: str, key: str, model: str, combo: str, tools: bool) -> dict:
    """One blocking request."""
    path, body, kind = payload(model, combo, tools)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": kind, "X-OmniRoute-No-Cache": "true"}
    request = urllib.request.Request(url + path, body, headers)
    code, start, flag = "", time.monotonic(), ""
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            code = response.status
            if combo == "embeddings":  # the vector size is logged: a combo cannot mix sizes
                status, detail = "ok", f"dim={len(json.load(response)['data'][0]['embedding'])}"
            else:
                reply = json.load(response)
                status, detail = ("ok", "") if combo in PATHS else verdict(reply)
                if tools and status == "ok":
                    message = ((reply.get("choices") or [{}])[0] or {}).get("message") or {}
                    flag = "yes" if message.get("tool_calls") else "no"
    except urllib.error.HTTPError as error:
        code, detail = error.code, error.read(500).decode(errors="replace")
        trail = (error.headers or {}).get("X-Fallback-Trail", "")  # FreeLLMAPI names the upstream failure here
        detail = f"[{trail}] {detail}" if trail else detail
        status = HTTP_STATUS.get(code, "server_error" if code >= 500 else "bad_request")
        for word in ("auth", "rate_limit", "timeout"):
            if f"={word}" in trail:
                status = word
        if "rate-limited or on cooldown" in detail:  # not tried at all, so it says nothing about the model
            status = "rate_limit"
        if CREDIT.search(detail) and status != "rate_limit":
            status = "no_credit"
        if code == 400 and "not available in the active live catalog" in detail:
            status = "not_found"
        if code == 400 and any(text in detail for text in UNSUPPORTED):
            status = "invalid"  # the media endpoint does not know this model
    except TimeoutError:
        status, detail = "timeout", f"no reply in {TIMEOUT}s"
    except OSError as error:
        reason = getattr(error, "reason", error)
        status, detail = "timeout" if isinstance(reason, TimeoutError) else "connection", str(reason)
    except (ValueError, AttributeError, KeyError, IndexError, TypeError) as error:
        status, detail = "bad_response", str(error)
    return {"id": model, "combo": combo, "status": status, "tools": flag, "http": code, "seconds": round(time.monotonic() - start, 1),
            "detail": " ".join(detail.split())[:200], "tested_at": datetime.now().isoformat(timespec="seconds")}


async def run(url: str, key: str, models: list[str], out: Path, send=probe, group=lambda m: m.split("/")[0]) -> Counter:
    """Test every model, append each result to `out`, return the count per status."""
    loop = asyncio.get_running_loop()
    total = asyncio.Semaphore(TOTAL)
    providers: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(PER_PROVIDER))
    counts: Counter = Counter()
    tools: Counter = Counter()

    resume = 0.0  # loop time before which the router accepts nothing

    with ThreadPoolExecutor(TOTAL) as pool, out.open("w", newline="", encoding="utf-8-sig") as file:
        async def attempt(model: str) -> dict:
            nonlocal resume
            async with providers[group(model)], total:
                while True:
                    await asyncio.sleep(max(0, resume - loop.time()))
                    result = await loop.run_in_executor(pool, send, url, key, model)
                    limited = LIMITED.search(result["detail"])
                    if not limited:
                        return result
                    resume = loop.time() + int(limited[1]) + 1

        async def one(model: str) -> dict:
            result = await attempt(model)
            if result["status"] in RETRY:
                await asyncio.sleep(5)  # holds no slot, so other models keep running
                result = await attempt(model)
            return result

        writer = csv.DictWriter(file, FIELDS)
        writer.writeheader()
        for done, task in enumerate(asyncio.as_completed([one(m) for m in models]), 1):
            result = await task
            writer.writerow(result)
            file.flush()
            counts[result["status"]] += 1
            tools[result["tools"]] += bool(result["tools"])
            print(f"[{done}/{len(models)}] {result['status']:<12} {result['id']}")
    if tools:
        print("tool calls (chat models that answered):", {"called": tools["yes"], "not called": tools["no"]})
    return counts
