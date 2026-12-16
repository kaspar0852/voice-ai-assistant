import pytest
from pydantic import ValidationError

from app.config import Settings


def test_live_model_defaults_to_gpt_live_1_1() -> None:
    assert Settings(_env_file=None).openai_live_model == "gpt-live-1.1"


def test_live_model_can_be_set_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_LIVE_MODEL", "gpt-live-1")
    assert Settings(_env_file=None).openai_live_model == "gpt-live-1"


def test_live_model_cannot_be_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_LIVE_MODEL", "")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_live_model_is_separate_from_the_live_transcription_model() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.openai_live_model != cfg.openai_live_stt_model
