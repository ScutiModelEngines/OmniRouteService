"""Decide whether a model is free, from the prices its provider publishes without a key.

The same file lives in OmniRouteService and FreeLLMApiService; change both together.

free = yes     the provider publishes a price of zero
       likely  no published price, but a free-tier platform or "free" in the name
       no      a price above zero, or the test was refused for lack of credit
       unknown nothing says either way
"""
import csv
import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FREE_NAME = re.compile(r"(?<![a-z])free(?![a-z])", re.I)


def amounts(node, priced: bool = False):
    """Yield every number that sits under a price or cost key."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key != "conditions":  # token thresholds, not prices
                yield from amounts(value, priced or bool(re.search("pric|cost", key, re.I)))
    elif isinstance(node, list):
        for value in node:
            yield from amounts(value, priced)
    elif priced and not isinstance(node, bool):
        try:
            yield float(node)
        except (TypeError, ValueError):
            pass


def price(entry: dict) -> str:
    """yes (all zero), no (something costs) or "" (no usable price; negative means it varies)."""
    values = list(amounts(entry))
    if any(v > 0 for v in values):
        return "no"
    return "yes" if values and all(v == 0 for v in values) else ""


def published(base_url: str) -> dict[str, str]:
    """{model id: price()} from a provider's public model list; empty when it wants a key or fails."""
    request = urllib.request.Request(base_url.rstrip("/") + "/models", headers={"User-Agent": "model-lister"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.load(response)
        return {m["id"]: price(m) for m in (data.get("data", []) if isinstance(data, dict) else data)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def price_lists(base_urls: list[str]) -> dict[str, dict[str, str]]:
    with ThreadPoolExecutor(8) as pool:
        return dict(zip(base_urls, pool.map(published, base_urls)))


def verdict(name: str, status: str, listed: str, curated: bool = False) -> str:
    if status == "no_credit" or listed == "no":
        return "no"
    if listed == "yes":
        return "yes"
    return "likely" if curated or FREE_NAME.search(name) else "unknown"


def annotate(path: Path, judge) -> dict[str, int]:
    """Add a `free` column to a test log; `judge(row)` returns its value. Returns the count per value."""
    with path.open(newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    counts: dict[str, int] = {}
    for row in rows:
        row["free"] = judge(row)
        counts[row["free"]] = counts.get(row["free"], 0) + 1
    if rows:
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.DictWriter(file, list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    return counts


def check() -> None:
    assert price({"pricing": {"prompt": "0", "completion": "0.00"}}) == "yes"
    assert price({"pricing": {"prompt": "0", "output_video_per_second": "0.13"}}) == "no"
    assert price({"pricing": [{"price": "0.00000075", "conditions": {"min": 0}}]}) == "no"
    assert price({"pricing": {"prompt": "-1"}}) == "" and price({"id": "x"}) == ""
    assert verdict("a:free", "ok", "") == "likely" and verdict("a:free", "ok", "no") == "no"
    assert verdict("a", "no_credit", "yes") == "no" and verdict("a", "ok", "") == "unknown"
