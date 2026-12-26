"""Environment configuration for the alexaBitchord v1 relay."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


@dataclass(frozen=True)
class Settings:
    bind_host: str
    port: int
    public_base_url: str
    data_dir: Path
    cache_dir: Path
    tmp_dir: Path
    state_file: Path
    alexa_auth_file: Path
    cache_max_bytes: int
    max_upload_bytes: int
    api_token: str
    alexa_webhook_token: str
    alexa_skill_id: str
    verify_alexa_signature: bool
    amazon_domain: str
    alexa_locale: str
    skill_invocation: str
    default_device_name: str
    transcode_bitrate: str
    transcode_sample_rate: int
    pause_text_command: str
    allow_direct_echo_url: bool

    @property
    def cache_max_mb(self) -> int:
        return self.cache_max_bytes // (1024 * 1024)


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("DATA_DIR", "/app/data")).resolve()
    cache_max_mb = max(32, _env_int("CACHE_MAX_MB", 250))
    max_upload_mb = max(10, _env_int("MAX_UPLOAD_MB", 100))
    return Settings(
        bind_host=os.environ.get("BIND_HOST", "0.0.0.0").strip() or "0.0.0.0",
        port=_env_int("PORT", 8080),
        public_base_url=os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/"),
        data_dir=data_dir,
        cache_dir=data_dir / "cache",
        tmp_dir=data_dir / "tmp",
        state_file=data_dir / "state.json",
        alexa_auth_file=data_dir / "alexa_auth.json",
        cache_max_bytes=cache_max_mb * 1024 * 1024,
        max_upload_bytes=max_upload_mb * 1024 * 1024,
        api_token=os.environ.get("API_TOKEN", "").strip(),
        alexa_webhook_token=os.environ.get("ALEXA_WEBHOOK_TOKEN", "").strip().strip("/"),
        alexa_skill_id=os.environ.get("ALEXA_SKILL_ID", "").strip(),
        verify_alexa_signature=_env_bool("VERIFY_ALEXA_SIGNATURE", True),
        amazon_domain=os.environ.get("AMAZON_DOMAIN", "amazon.in").strip().lstrip(".").lower() or "amazon.in",
        alexa_locale=os.environ.get("ALEXA_LOCALE", "en-IN").strip() or "en-IN",
        skill_invocation=os.environ.get("SKILL_INVOCATION", "truffle shark").strip() or "truffle shark",
        default_device_name=os.environ.get("DEFAULT_DEVICE_NAME", "").strip(),
        transcode_bitrate=os.environ.get("TRANSCODE_BITRATE", "192k").strip() or "192k",
        transcode_sample_rate=_env_int("TRANSCODE_SAMPLE_RATE", 44100),
        pause_text_command=os.environ.get("PAUSE_TEXT_COMMAND", "pause").strip() or "pause",
        allow_direct_echo_url=_env_bool("ALLOW_DIRECT_ECHO_URL", True),
    )
