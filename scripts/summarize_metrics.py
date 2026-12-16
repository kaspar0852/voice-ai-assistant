from __future__ import annotations

from collections import defaultdict
import json
import sys
from typing import Any, Iterable


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def parse_events(lines: Iterable[str]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("event") in {"model_request", "agent_turn"}:
            events.append(payload)
    return events


def _ratio(cached: int, total: int) -> float:
    return cached / total if total else 0.0


def summarize_turns(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        if event.get("event") == "agent_turn":
            groups[(event["flow"], event["path"])].append(event)
    rows = []
    for (flow, path), turns in sorted(groups.items()):
        latencies = [t["latency_ms"] for t in turns]
        input_tokens = sum(t["input_tokens"] for t in turns)
        cached_tokens = sum(t["cached_tokens"] for t in turns)
        cost = sum(t["estimated_cost_usd"] for t in turns)
        rows.append(
            {
                "flow": flow,
                "path": path,
                "turns": len(turns),
                "model_requests": sum(t["request_count"] for t in turns),
                "p50_ms": round(percentile(latencies, 0.5)),
                "p95_ms": round(percentile(latencies, 0.95)),
                "max_ms": round(max(latencies)),
                "input_tokens": input_tokens,
                "cached_tokens": cached_tokens,
                "cached_ratio": round(_ratio(cached_tokens, input_tokens), 3),
                "cost_per_turn_usd": round(cost / len(turns), 6),
                "not_ok": sum(1 for t in turns if t["status"] != "ok"),
            }
        )
    return rows


def summarize_requests(events: list[dict[str, Any]]) -> dict[str, Any]:
    requests = [e for e in events if e.get("event") == "model_request" and e.get("status") == "ok"]
    if not requests:
        return {"requests": 0}
    first_tokens = [r["first_token_ms"] for r in requests if r.get("first_token_ms") is not None]
    estimates = [r["estimated_prompt_tokens"] for r in requests]
    return {
        "requests": len(requests),
        "cache_hit_requests": sum(1 for r in requests if r["cache_hit"]),
        "requests_likely_above_cache_minimum": sum(1 for r in requests if r["cache_minimum_likely_met"]),
        "estimated_prompt_tokens_min": min(estimates),
        "estimated_prompt_tokens_max": max(estimates),
        "model_p50_ms": round(percentile([r["latency_ms"] for r in requests], 0.5)),
        "model_p95_ms": round(percentile([r["latency_ms"] for r in requests], 0.95)),
        "first_token_p50_ms": round(percentile(first_tokens, 0.5)) if first_tokens else None,
        "first_token_p95_ms": round(percentile(first_tokens, 0.95)) if first_tokens else None,
        "unknown_pricing_models": sorted({r["model"] for r in requests if not r.get("pricing_known", True)}),
    }


def summarize_prefetch(events: list[dict[str, Any]]) -> dict[str, Any]:
    turns = [e for e in events if e.get("event") == "agent_turn" and e.get("knowledge_prefetch", "off") != "off"]
    if not turns:
        return {}
    timings = [t["knowledge_prefetch_ms"] for t in turns if t.get("knowledge_prefetch_ms") is not None]
    summary: dict[str, Any] = {
        status: sum(1 for t in turns if t["knowledge_prefetch"] == status) for status in ("hit", "miss", "skipped", "error")
    }
    summary["p50_ms"] = round(percentile(timings, 0.5)) if timings else 0
    summary["p95_ms"] = round(percentile(timings, 0.95)) if timings else 0
    words = [t["reply_words"] for t in events if t.get("event") == "agent_turn" and t.get("reply_words")]
    if words:
        summary["reply_words_p50"] = round(percentile(words, 0.5))
        summary["reply_words_max"] = max(words)
    return summary


def format_report(events: list[dict[str, Any]]) -> str:
    rows = summarize_turns(events)
    if not rows:
        return "No agent_turn events found."
    header = (
        f"{'flow':<12}{'path':<16}{'turns':>6}{'reqs':>6}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}"
        f"{'in tok':>9}{'cached':>9}{'ratio':>8}{'$/turn':>11}{'not ok':>8}"
    )
    lines = [header, "-" * len(header)]
    for r in rows:
        lines.append(
            f"{r['flow']:<12}{r['path']:<16}{r['turns']:>6}{r['model_requests']:>6}{r['p50_ms']:>9}{r['p95_ms']:>9}"
            f"{r['max_ms']:>9}{r['input_tokens']:>9}{r['cached_tokens']:>9}{r['cached_ratio']:>8.3f}"
            f"{r['cost_per_turn_usd']:>11.6f}{r['not_ok']:>8}"
        )
    detail = summarize_requests(events)
    lines.append("")
    lines.append("Model requests: " + ", ".join(f"{k}={v}" for k, v in detail.items()))
    prefetch = summarize_prefetch(events)
    if prefetch:
        lines.append("Knowledge prefetch: " + ", ".join(f"{k}={v}" for k, v in prefetch.items()))
    return "\n".join(lines)


def main() -> None:
    source = open(sys.argv[1], encoding="utf-8") if len(sys.argv) > 1 else sys.stdin
    with source:
        print(format_report(parse_events(source)))


if __name__ == "__main__":
    main()
