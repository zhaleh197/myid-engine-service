"""Settings of the service itself (ENGINE_*). The engines keep their own
settings (KYC_*, from the kyc package): thresholds, models, KYC_MODELS_DIR."""

from __future__ import annotations

import secrets
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

GROUPS = ("ocr", "forensics", "selfie", "face_match", "antispoof", "liveness")


class ConfigError(RuntimeError):
    """The service must not start like this."""


class EngineSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ENGINE_", env_file=".env", extra="ignore")

    # {"caller name": "token"}; several entries allow rotation without downtime.
    service_tokens: dict[str, str] = Field(default_factory=dict)
    # Signs selfie and challenge tokens. Never leaves this service.
    signing_key: str = ""
    # Older keys still accepted when verifying (rotation), never used to sign.
    signing_keys_previous: list[str] = Field(default_factory=list)

    dev: bool = Field(False, description="Local development: a random signing key and the token 'dev'")
    docs: bool = Field(False, description="Serve Swagger at /docs (development only)")
    enabled: list[str] = Field(default_factory=lambda: list(GROUPS), description="Route groups this replica serves")

    max_image_bytes: int = 12 * 1024 * 1024
    max_video_bytes: int = 25 * 1024 * 1024
    max_video_seconds: float = 20.0
    video_max_side: int = Field(1280, description="Video frames are downscaled to this long side")
    selfie_sample_fps: float = 4.0
    liveness_sample_fps: float = 5.0

    # MyID (not an end user) may choose per request which selfie checks
    # block, are only reported, or are skipped. False locks them to KYC_*.
    check_overrides: bool = True

    selfie_token_ttl_s: int = 3600
    challenge_ttl_s: int = 300

    def checked(self) -> EngineSettings:
        """Fail closed: no tokens or no signing key means no service, unless
        this is explicitly a developer's machine."""
        unknown = sorted(set(self.enabled) - set(GROUPS))
        if unknown:
            raise ConfigError(f"ENGINE_ENABLED has unknown groups {unknown}; known: {list(GROUPS)}")
        if self.dev:
            updates = {}
            if not self.service_tokens:
                updates["service_tokens"] = {"dev": "dev"}
            if not self.signing_key:
                updates["signing_key"] = secrets.token_urlsafe(32)
            return self.model_copy(update=updates)
        if not self.service_tokens or not all(self.service_tokens.values()):
            raise ConfigError("ENGINE_SERVICE_TOKENS is not set: refusing to serve without caller authentication")
        if len(self.signing_key) < 32:
            raise ConfigError("ENGINE_SIGNING_KEY must be set to at least 32 characters")
        if any(len(t) < 24 for t in self.service_tokens.values()):
            raise ConfigError("Every token in ENGINE_SERVICE_TOKENS must be at least 24 characters")
        return self

    @property
    def verify_keys(self) -> list[str]:
        return [self.signing_key, *self.signing_keys_previous]


@lru_cache
def get_engine_settings() -> EngineSettings:
    return EngineSettings().checked()
