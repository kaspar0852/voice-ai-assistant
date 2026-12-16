import asyncio
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from app.services.conversation_store import ConversationStore
from app.main import create_app
from auth_helpers import make_settings, stub_tenant_admin, voice_ws_url
from scripts.harness.driver import CHUNK_BYTES, run_turn
from scripts.harness.fixtures import PCM_BYTES_PER_SECOND, build_fixtures, fixture_name, load_pcm
from scripts.harness.metrics import (
    TurnResult,
    compare,
    drop_reason,
    evaluate_checks,
    normalize_words,
    results_to_json,
    summarize,
    word_error_rate,
)
from scripts.harness.scenarios import Checks, build_scenarios, conversations, next_open_weekday, spoken_date
from tests.test_agent_pipeline import FakeLLMService, _text_response
from tests.test_voice_pipeline import FakeVoiceService


def test_word_error_rate_ignores_case_punctuation_and_number_words() -> None:
    assert word_error_rate("Is three PM open?", "is 3 pm open") == 0.0
    assert word_error_rate("book a cleaning", "book cleaning") == pytest.approx(1 / 3)
    assert word_error_rate("hello there", "") == 1.0
    assert word_error_rate("", "") == 0.0
    assert normalize_words("Don't!") == ["dont"]


def test_scenarios_group_into_conversations_in_turn_order() -> None:
    groups = dict(conversations(build_scenarios(date(2026, 12, 16))))
    assert [s.id for s in groups["booking_yes"]] == ["booking_request", "booking_yes"]
    assert len({s.id for s in build_scenarios()}) == len(build_scenarios())


def test_booking_date_skips_sundays() -> None:
    assert next_open_weekday(3, date(2026, 12, 15)).weekday() != 6
    assert next_open_weekday(1, date(2026, 12, 19)).weekday() == 0
    assert spoken_date(date(2026, 12, 21)) == "Monday, December 21"


def test_checks_report_each_failure() -> None:
    result = TurnResult("x", 1, reply="We open at nine.", pending=False, tools_executed=0)
    assert evaluate_checks(Checks(reply_regex="nine", expect_pending=False), result) == []
    failed = evaluate_checks(
        Checks(reply_regex="ten", expect_pending=True, expect_tools_executed=1, min_tools_executed=2), result
    )
    assert failed == ["reply_regex", "expect_pending", "expect_tools_executed", "min_tools_executed"]


def test_quality_gate_reasons() -> None:
    assert drop_reason(TurnResult("x", 1, error="boom", answer_audio_ms=5)) == "error_event"
    assert drop_reason(TurnResult("x", 1)) == "no_answer_audio"
    assert drop_reason(TurnResult("x", 1, answer_audio_ms=5, wer=0.9)) == "misheard_transcript"
    assert drop_reason(TurnResult("x", 1, answer_audio_ms=5, wer=0.1)) is None


def _turn(scenario: str, answer: float, **kwargs: object) -> TurnResult:
    return TurnResult(scenario, 1, answer_audio_ms=answer, first_sound_ms=answer - 100, transcript_ms=300, wer=0.0, **kwargs)  # type: ignore[arg-type]


def test_summary_counts_dropped_turns_and_failures_and_flags_small_samples() -> None:
    good, failing = _turn("a", 2000), _turn("b", 3000)
    failing.failed_checks = ["reply_regex"]
    bad = TurnResult("c", 1, error="x")
    bad.drop_reason = drop_reason(bad)
    summary = summarize([good, failing, bad])
    assert summary["turns_total"] == 3 and summary["turns_kept"] == 2
    assert summary["dropped"] == {"error_event": 1}
    assert summary["checks_passed"] == 1
    assert summary["checks_failed_by_scenario"] == {"b:reply_regex": 1}
    assert summary["answer_audio_ms"]["p50"] == 2500
    assert "indicative" in summary["small_sample_note"]


def test_compare_reports_better_and_worse() -> None:
    before = results_to_json("old", summarize([_turn("a", 4000)]), [])
    after = results_to_json("new", summarize([_turn("a", 2500)]), [])
    text = "\n".join(compare(before, after))
    assert "old  ->  new" in text
    assert "answer_audio_ms  p50:   4000 ->   2500 ms  (-1500 ms, better)" in text


def test_fixtures_are_built_once_and_loaded_back(tmp_path: Path) -> None:
    calls: list[str] = []

    async def synth(text: str) -> bytes:
        calls.append(text)
        return bytes(PCM_BYTES_PER_SECOND)

    scenarios = build_scenarios()[:2]
    manifest = asyncio.run(build_fixtures(scenarios, synth, "echo", tmp_path))
    asyncio.run(build_fixtures(scenarios, synth, "echo", tmp_path))
    assert len(calls) == 2
    assert manifest[scenarios[0].id]["seconds"] == 1.0
    assert json.loads((tmp_path / "manifest.json").read_text()).keys() == manifest.keys()
    assert len(load_pcm(scenarios[0], "echo", tmp_path)) == PCM_BYTES_PER_SECOND
    assert (tmp_path / fixture_name(scenarios[0].text, "echo")).exists()
    with pytest.raises(FileNotFoundError):
        load_pcm(scenarios[0], "other-voice", tmp_path)


def test_driver_plays_audio_in_chunks_and_collects_latency_events() -> None:
    scenario = next(s for s in build_scenarios() if s.id == "pricing")
    voice = FakeVoiceService(transcripts=["How much does teeth whitening cost?"])
    app = create_app(
        settings=make_settings(),
        llm_service=FakeLLMService([_text_response("Whitening is three hundred fifty dollars.")]),  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        voice_service=SimpleNamespace(),  # replaced below
    )
    app.state.voice_gateway._voice = voice
    stub_tenant_admin(app)
    client = TestClient(app)
    sent: list[float] = []
    with client.websocket_connect(voice_ws_url()) as ws:
        assert ws.receive_json()["type"] == "session_ready"
        result = run_turn(ws, scenario, bytes(CHUNK_BYTES * 3), 1, sleep=sent.append)
    assert sent == [0.1] * 8
    assert result.transcript == "How much does teeth whitening cost?"
    assert result.wer == 0.0
    assert result.reply == "Whitening is three hundred fifty dollars."
    assert result.answer_audio_ms is not None and result.first_sound_ms is not None
    assert result.error is None and result.pending is False
    assert evaluate_checks(scenario.checks, result) == []


def test_degradations_change_audio_but_keep_length() -> None:
    from array import array
    from scripts.harness.degrade import apply_degradation

    clean = array("h", [int(8000 * ((i % 40) - 20) / 20) for i in range(2400)]).tobytes()
    assert apply_degradation("none", clean) == clean
    for name in ("noise", "phone"):
        degraded = apply_degradation(name, clean)
        assert degraded != clean and len(degraded) == len(clean)
    assert apply_degradation("noise", clean) == apply_degradation("noise", clean)
    with pytest.raises(ValueError):
        apply_degradation("echo", clean)
