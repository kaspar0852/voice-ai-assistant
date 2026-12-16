from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any

from scripts.harness.scenarios import Checks
from scripts.summarize_metrics import percentile

_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
}
MAX_ACCEPTED_WER = 0.5


def normalize_words(text: str) -> list[str]:
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", text.lower().replace("'", ""))
    return [_NUMBER_WORDS.get(word, word) for word in cleaned.split()]


def word_error_rate(reference: str, hypothesis: str) -> float:
    ref, hyp = normalize_words(reference), normalize_words(hypothesis)
    if not ref:
        return 0.0 if not hyp else 1.0
    previous = list(range(len(hyp) + 1))
    for i, ref_word in enumerate(ref, start=1):
        current = [i]
        for j, hyp_word in enumerate(hyp, start=1):
            cost = 0 if ref_word == hyp_word else 1
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost))
        previous = current
    return previous[-1] / len(ref)


@dataclass
class TurnResult:
    scenario_id: str
    repeat: int
    transcript: str = ""
    reply: str = ""
    wer: float | None = None
    transcript_ms: float | None = None
    first_sound_ms: float | None = None
    answer_audio_ms: float | None = None
    first_text_ms: float | None = None
    done_ms: float | None = None
    spoken_seconds: float = 0.0
    max_gap_ms: float = 0.0
    filler_played: bool = False
    tools_executed: int = 0
    pending: bool = False
    error: str | None = None
    drop_reason: str | None = None
    failed_checks: list[str] = field(default_factory=list)


def evaluate_checks(checks: Checks, result: TurnResult) -> list[str]:
    failed: list[str] = []
    if checks.reply_regex and not re.search(checks.reply_regex, result.reply):
        failed.append("reply_regex")
    if checks.expect_pending is not None and result.pending != checks.expect_pending:
        failed.append("expect_pending")
    if checks.expect_tools_executed is not None and result.tools_executed != checks.expect_tools_executed:
        failed.append("expect_tools_executed")
    if checks.min_tools_executed is not None and result.tools_executed < checks.min_tools_executed:
        failed.append("min_tools_executed")
    return failed


def drop_reason(result: TurnResult) -> str | None:
    if result.error:
        return "error_event"
    if result.answer_audio_ms is None:
        return "no_answer_audio"
    if result.wer is not None and result.wer > MAX_ACCEPTED_WER:
        return "misheard_transcript"
    return None


def _stats(values: list[float]) -> dict[str, float]:
    return {
        "p50": round(percentile(values, 0.5)),
        "p90": round(percentile(values, 0.9)),
        "p95": round(percentile(values, 0.95)),
    } if values else {}


def summarize(results: list[TurnResult]) -> dict[str, Any]:
    kept = [r for r in results if r.drop_reason is None]
    dropped: dict[str, int] = {}
    for r in results:
        if r.drop_reason:
            dropped[r.drop_reason] = dropped.get(r.drop_reason, 0) + 1
    failures: dict[str, int] = {}
    for r in kept:
        for name in r.failed_checks:
            key = f"{r.scenario_id}:{name}"
            failures[key] = failures.get(key, 0) + 1
    wers = [r.wer for r in kept if r.wer is not None]
    return {
        "turns_total": len(results),
        "turns_kept": len(kept),
        "dropped": dropped,
        "answer_audio_ms": _stats([r.answer_audio_ms for r in kept if r.answer_audio_ms is not None]),
        "first_sound_ms": _stats([r.first_sound_ms for r in kept if r.first_sound_ms is not None]),
        "transcript_ms": _stats([r.transcript_ms for r in kept if r.transcript_ms is not None]),
        "silent_gap_ms": _stats([r.max_gap_ms for r in kept if r.spoken_seconds > 0]),
        "mean_wer": round(sum(wers) / len(wers), 3) if wers else None,
        "checks_passed": sum(1 for r in kept if not r.failed_checks),
        "checks_failed_by_scenario": failures,
        "small_sample_note": "p95 is indicative only below 30 kept turns" if len(kept) < 30 else None,
    }


def results_to_json(label: str, summary: dict[str, Any], results: list[TurnResult]) -> dict[str, Any]:
    return {"label": label, "summary": summary, "turns": [asdict(r) for r in results]}


def compare(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    lines = [f"{before['label']}  ->  {after['label']}"]
    for metric in ("answer_audio_ms", "first_sound_ms", "transcript_ms", "silent_gap_ms"):
        a, b = before["summary"].get(metric, {}), after["summary"].get(metric, {})
        for pct in ("p50", "p90", "p95"):
            if pct in a and pct in b:
                delta = b[pct] - a[pct]
                verdict = "better" if delta < 0 else ("worse" if delta > 0 else "same")
                lines.append(f"  {metric:<16} {pct}: {a[pct]:>6} -> {b[pct]:>6} ms  ({delta:+d} ms, {verdict})")
    for key in ("turns_kept", "checks_passed", "mean_wer"):
        lines.append(f"  {key:<16}: {before['summary'].get(key)} -> {after['summary'].get(key)}")
    return lines
