from typing import Literal
from functools import lru_cache
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration loaded from environment variables or .env."""

    openai_api_key: str = ""
    openai_model: str = "gpt-4.1-mini"
    openai_temperature: float | None = None
    openai_max_output_tokens: int | None = None
    openai_top_p: float | None = None
    openai_reasoning_effort: str | None = None
    openai_timeout_seconds: float = 20.0
    openai_embedding_model: str = "text-embedding-3-small"
    openai_stt_model: str = "gpt-4o-mini-transcribe"
    openai_live_stt_model: str = "gpt-live-transcribe"
    openai_live_model: str = Field(default="gpt-live-1.1", min_length=1)
    voice_backend: Literal["cascade", "gpt_live"] = "cascade"
    openai_live_delegate_model: str = Field(default="gpt-4.1-mini", min_length=1)
    openai_live_voice: str = Field(default="marin", min_length=1)
    openai_live_custom_voice_id: str = ""
    live_max_session_seconds: int = Field(default=900, ge=30, le=7200)
    live_max_concurrent_sessions: int = Field(default=5, ge=1, le=500)
    live_idle_timeout_seconds: int = Field(default=60, ge=5, le=600)
    live_response_silence_seconds: float = Field(default=0.8, ge=0.2, le=3.0)
    live_active_dollars_per_minute: float = Field(default=0.05, ge=0)
    live_speak_first: bool = False
    schedule_backend: Literal["memory", "google"] = "memory"
    google_calendar_id: str = ""
    schedule_sync_interval_seconds: float = Field(default=30.0, ge=1, le=3600)
    reminder_sender: Literal["outbox", "twilio"] = "outbox"
    reminder_lead_hours: float = Field(default=24.0, gt=1, le=168)
    reminder_check_interval_seconds: float = Field(default=60.0, ge=5)
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    store_transcripts: bool = True
    transcript_retention_days: int = Field(default=90, ge=1, le=3650)
    phone_validation: Literal["strict", "digits"] = "strict"
    phone_region: str = "US"
    google_busy_cache_seconds: float = Field(default=8.0, ge=0, le=60)
    google_service_account_file: str = ""
    google_service_account_json: str = ""
    google_sa_type: str = Field(default="", validation_alias=AliasChoices("TYPE", "google_sa_type"))
    google_project_id: str = Field(default="", validation_alias=AliasChoices("project_id", "google_project_id"))
    google_private_key_id: str = Field(default="", validation_alias=AliasChoices("private_key_id", "google_private_key_id"))
    google_private_key: str = Field(default="", validation_alias=AliasChoices("private_key", "google_private_key"))
    google_client_email: str = Field(default="", validation_alias=AliasChoices("client_email", "google_client_email"))
    google_client_id: str = Field(default="", validation_alias=AliasChoices("client_id", "google_client_id"))
    google_token_uri: str = Field(default="", validation_alias=AliasChoices("token_uri", "google_token_uri"))
    google_auth_provider_cert_url: str = Field(default="", validation_alias=AliasChoices("auth_provider_x509_cert_url", "google_auth_provider_cert_url"))
    google_client_cert_url: str = Field(default="", validation_alias=AliasChoices("client_x509_cert_url", "google_client_cert_url"))
    google_universe_domain: str = Field(default="", validation_alias=AliasChoices("universe_domain", "google_universe_domain"))
    live_preload_facts: bool = True
    live_facts_max_words: int = Field(default=1200, ge=50, le=5000)
    live_pilot_tenant_ids: str = ""

    def voice_backend_for(self, tenant_id: str, clinic_choice: str | None = None) -> str:
        if clinic_choice in ("cascade", "gpt_live"):
            return clinic_choice
        pilots = {item.strip() for item in self.live_pilot_tenant_ids.split(",") if item.strip()}
        return "gpt_live" if tenant_id in pilots else self.voice_backend
    openai_tts_model: str = "gpt-4o-mini-tts"
    openai_tts_voice: str = "alloy"
    openai_tts_speed: float = Field(default=1.1, ge=0.9, le=1.25)
    openai_tts_instructions: str = (
        "Speak as a warm, grounded dental receptionist talking to one person. "
        "Keep a consistent calm, attentive vocal character, pitch, and pace throughout each reply; use only subtle natural variation. "
        "Make brief check-ins sound like the same speaker and keep names, dates, and times clear. "
        "Use natural punctuation pauses without inserting extra hesitation. Avoid a polished announcer cadence or exaggerated emotion."
    )
    knowledge_base_path: str = "data/bright_smile_kb.md"
    knowledge_prefetch_enabled: bool = True
    voice_first_sentence_tts: bool = True
    knowledge_prefetch_timeout_seconds: float = 1.5
    clinic_name: str = "Bright Smile Dental Clinic"
    clinic_timezone: str = "America/New_York"
    max_tool_iterations: int = 5
    database_url: str = ""
    redis_url: str = ""
    auth_jwt_secret: str = ""
    tenant_admin_url: str = "http://localhost:8002"
    identity_service_url: str = "http://localhost:8001"
    identity_service_token: str = ""
    frontend_origin: str = "http://localhost:5173"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
