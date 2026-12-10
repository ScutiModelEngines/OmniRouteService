"""Send one tiny chat request to each model and log whether it answered.

Runs requests concurrently, with a cap per provider so the test does not cause its own rate limits.
Each result is written as soon as it arrives, so a stopped run still leaves a log.
"""
import asyncio
import csv
import json
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

FIELDS = ["id", "status", "http", "seconds", "detail", "tested_at"]
TOTAL, PER_PROVIDER, TIMEOUT = 32, 4, 45  # raise for speed; too high makes false rate_limit results
HTTP_STATUS = {401: "auth", 403: "auth", 402: "no_credit", 404: "not_found", 408: "timeout", 429: "rate_limit"}
RETRY = {"rate_limit", "timeout", "server_error", "connection"}


def verdict(body: dict) -> tuple[str, str]:
    """Judge a 200 reply: ok only when the model returned some text."""
    if body.get("error"):
        return "error", json.dumps(body["error"])
    message = ((body.get("choices") or [{}])[0] or {}).get("message") or {}
    if any(message.get(k) for k in ("content", "reasoning_content", "reasoning", "tool_calls")):
        return "ok", ""
    return "empty", "no text in reply"


def probe(url: str, key: str, model: str) -> dict:
    """One blocking request, run in a worker thread."""
    body = {"model": model, "messages": [{"role": "user", "content": "Reply with the word OK."}],
            "max_tokens": 256, "stream": False}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-OmniRoute-No-Cache": "true"}
    request = urllib.request.Request(url + "/v1/chat/completions", json.dumps(body).encode(), headers)
    code, start = "", time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            code = response.status
            status, detail = verdict(json.load(response))
    except urllib.error.HTTPError as error:
        code, detail = error.code, error.read(500).decode(errors="replace")
        status = HTTP_STATUS.get(code, "server_error" if code >= 500 else "bad_request")
        if code == 400 and "not available in the active live catalog" in detail:
            status = "not_found"
    except TimeoutError:
        status, detail = "timeout", f"no reply in {TIMEOUT}s"
    except OSError as error:
        reason = getattr(error, "reason", error)
        status, detail = "timeout" if isinstance(reason, TimeoutError) else "connection", str(reason)
    except (ValueError, AttributeError, KeyError) as error:
        status, detail = "bad_response", str(error)
    return {"id": model, "status": status, "http": code, "seconds": round(time.monotonic() - start, 1),
            "detail": " ".join(detail.split())[:200], "tested_at": datetime.now().isoformat(timespec="seconds")}


async def run(url: str, key: str, models: list[str], out: Path, send=probe) -> Counter:
    """Test every model, append each result to `out`, return the count per status."""
    loop = asyncio.get_running_loop()
    total = asyncio.Semaphore(TOTAL)
    providers: dict[str, asyncio.Semaphore] = defaultdict(lambda: asyncio.Semaphore(PER_PROVIDER))
    counts: Counter = Counter()

    with ThreadPoolExecutor(TOTAL) as pool, out.open("w", newline="", encoding="utf-8-sig") as file:
        async def attempt(model: str) -> dict:
            async with providers[model.split("/")[0]], total:
                return await loop.run_in_executor(pool, send, url, key, model)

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
            print(f"[{done}/{len(models)}] {result['status']:<12} {result['id']}")
    return counts
