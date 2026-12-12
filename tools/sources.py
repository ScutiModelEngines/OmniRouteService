"""Score each source (the provider prefix of a model id) from a test log, and disable the unreliable ones.

The same file lives in OmniRouteService and FreeLLMApiService; change both together.

score = percent of models that answered ok, plus up to USAGE_BONUS for how much the source is used.
A failing week gives a warning; the second failing week in a row disables the source.
A disabled source is tested again every RETEST_DAYS, and one passing test enables it.
"""
from datetime import date

FIELDS = ["source", "score", "ok", "tested", "uses", "warnings", "status", "failed_week", "last_tested"]
FAIL_BELOW, MAX_WARNINGS, USAGE_BONUS, RETEST_DAYS = 20, 2, 10, 28


def source_of(model_id: str) -> str:
    return model_id.split("/")[0]


def disabled(state: list[dict]) -> set[str]:
    return {r["source"] for r in state if r["status"] == "disabled"}


def not_due(state: list[dict], today: date) -> set[str]:
    """Disabled sources tested too recently to be tested again."""
    return {r["source"] for r in state
            if r["status"] == "disabled" and (today - date.fromisoformat(r["last_tested"])).days < RETEST_DAYS}


def update(state: list[dict], results: list[dict], uses: dict[str, int], of=None) -> list[dict]:
    """Return the new state. Scoring the same log twice gives the same state.

    `of(row)` names the source of a log row; the default is the prefix of its model id.
    """
    of = of or (lambda r: source_of(r["id"]))
    if not any(r["status"] == "ok" for r in results):
        raise ValueError("no model answered; the server or key looks broken, so no source was scored")
    day = date.fromisoformat(max(r["tested_at"] for r in results)[:10])
    week = "{}-W{:02}".format(*day.isocalendar()[:2])
    grouped: dict[str, list[str]] = {}
    cooled: dict[str, int] = {}
    for r in results:
        source = of(r)
        # The server repeats one stored error ("reset after 23h") for a whole source while it cools down.
        if r["status"] != "ok" and "reset after" in r.get("detail", ""):
            cooled[source] = cooled.get(source, 0) + 1
        elif r["status"] != "rate_limit":  # a rate limit says nothing about whether the model works
            grouped.setdefault(source, []).append(r["status"])
    most = max(uses.values(), default=0)
    rows = {r["source"]: r for r in state}
    for source, statuses in grouped.items():
        if cooled.get(source, 0) > len(statuses):
            continue  # mostly cooldown replies: not enough evidence to judge this week
        old = rows.get(source, {})
        ok, used = statuses.count("ok"), uses.get(source, 0)
        score = round(min(100, 100 * ok / len(statuses) + (USAGE_BONUS * used / most if most else 0)))
        warnings, failed_week = int(old.get("warnings") or 0), old.get("failed_week", "")
        status = old.get("status") or "active"
        if score >= FAIL_BELOW:
            warnings, failed_week, status = 0, "", "active"
        elif failed_week != week:
            warnings, failed_week = warnings + 1, week
            if warnings >= MAX_WARNINGS:
                status = "disabled"
        rows[source] = {"source": source, "score": score, "ok": ok, "tested": len(statuses), "uses": used,
                        "warnings": warnings, "status": status, "failed_week": failed_week,
                        "last_tested": day.isoformat()}
    return sorted(rows.values(), key=lambda r: (r["status"] != "active", -int(r["score"]), r["source"]))
