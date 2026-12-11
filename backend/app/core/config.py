"""Pydantic Settings configuration boundary."""

from functools import lru_cache
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Validated process configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_env: Literal["development", "test", "staging", "production"] = "development"
    app_name: str = "Kishan Saathi API"
    app_version: str = "0.1.0"
    api_v1_prefix: str = "/api/v1"
    log_level: str = "INFO"
    debug: bool = False

    database_url: str = "postgresql+asyncpg://krishisathi:krishisathi@localhost:5432/krishisathi"
    # Component form used on AWS ECS, where Amazon RDS injects the managed password
    # from Secrets Manager. When DATABASE_HOST is set these values build DATABASE_URL.
    database_host: str = ""
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_name: str = "krishisathi"
    database_user: str = ""
    database_password: SecretStr = SecretStr("")
    # RDS-managed secret (JSON with "password") read for each new connection so the
    # app survives automatic rotation; DATABASE_PASSWORD then only seeds start-up.
    database_password_secret_id: str = ""
    database_connect_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    database_pool_size: int = Field(default=10, ge=1, le=100)
    database_max_overflow: int = Field(default=10, ge=0, le=100)

    cognito_region: str = ""
    cognito_user_pool_id: str = ""
    cognito_app_client_id: str = ""
    cognito_jwks_cache_seconds: int = Field(default=3600, ge=60, le=86400)
    cognito_jwks_min_refresh_seconds: int = Field(default=60, ge=10, le=3600)
    cognito_jwks_max_bytes: int = Field(default=256 * 1024, ge=1024, le=1024 * 1024)
    external_request_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    aws_region: str = "ap-southeast-2"
    # Call an OpenAI model directly (api.openai.com). When set, this is preferred
    # over both Claude transports everywhere a language/vision model is used.
    openai_api_key: SecretStr = SecretStr("")
    openai_model: str = "gpt-5.6-luna"
    openai_reasoning_effort: Literal["low", "medium", "high"] = "low"
    # Call Claude directly (api.anthropic.com), bypassing Bedrock entirely.
    # When set, this is preferred over Bedrock everywhere a Claude call is
    # made (chat, leaf-vision diagnosis, progression comparison): the same
    # tested orchestration logic runs against either transport unchanged.
    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_model_id: str = "claude-sonnet-4-5-20250929"
    bedrock_api_key: SecretStr = SecretStr("")
    # Sign Bedrock requests with the AWS default credential chain (ECS task role,
    # environment, or profile) instead of a Bedrock API key.
    bedrock_use_iam: bool = False
    bedrock_model_id: str = "global.anthropic.claude-sonnet-4-6"
    bedrock_region: str = "ap-southeast-2"
    # Bedrock can spend several minutes compiling a new structured-output
    # grammar, so allow that cold path while retaining a strict upper bound.
    bedrock_request_timeout_seconds: float = Field(default=300.0, gt=5, le=600)
    bedrock_max_retries: int = Field(default=2, ge=0, le=5)
    leaf_inference_backend: Literal["disabled", "bedrock_claude", "local_onnx"] = "disabled"
    # Directory holding leaf_classifier.onnx, labels.json and metrics.json (local_onnx only).
    leaf_model_dir: str = ""
    # claude (vision-model comparison) | local_onnx (trained classifier + symptom metrics)
    progression_backend: Literal["claude", "local_onnx"] = "claude"
    leaf_inference_model_id: str = ""
    # Second LLM pass that reviews chat replies. Deterministic diagnosis/treatment checks
    # in the chat service always run; disabling this trades one model call of latency.
    chat_safety_review_enabled: bool = True
    leaf_inference_max_tokens: int = Field(default=1500, ge=256, le=4096)
    voice_max_audio_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=25 * 1024 * 1024)
    voice_max_transcript_characters: int = Field(default=4000, ge=100, le=12000)
    voice_max_speech_characters: int = Field(default=12000, ge=100, le=20000)
    voice_transcriptions_per_minute: int = Field(default=6, ge=1, le=60)
    voice_speech_requests_per_minute: int = Field(default=12, ge=1, le=120)
    realtime_voice_api_key: SecretStr = SecretStr("")
    realtime_voice_all_farmers: bool = False
    realtime_voice_pilot_farmers: frozenset[UUID] = frozenset()
    voice_audio_backend: Literal["elevenlabs", "openai"] = "elevenlabs"
    progression_requests_per_minute: int = Field(default=4, ge=1, le=60)
    diagnosis_requests_per_minute: int = Field(default=6, ge=1, le=60)
    chat_requests_per_minute: int = Field(default=8, ge=1, le=120)
    weather_requests_per_minute: int = Field(default=12, ge=1, le=120)
    auth_requests_per_minute: int = Field(default=10, ge=1, le=120)
    auth_ip_requests_per_minute: int = Field(default=120, ge=1, le=1000)
    auth_rate_limit_hmac_key: SecretStr = SecretStr("")
    memory_connections_per_minute: int = Field(default=2, ge=1, le=30)
    # Server-wide cap on in-flight paid AI calls; extra requests queue briefly instead of
    # failing, and each farmer may hold only a few slots so one user cannot starve others.
    paid_provider_max_concurrent_requests: int = Field(default=48, ge=1, le=256)
    paid_provider_queue_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    paid_provider_max_concurrent_per_farmer: int = Field(default=3, ge=1, le=16)
    mem0_api_key: str = ""
    tavily_api_key: str = ""

    # ElevenLabs speech: low-latency streaming TTS + STT for in-app voice turns.
    elevenlabs_api_key: str = ""
    elevenlabs_voice_id: str = ""
    elevenlabs_tts_model_id: str = "eleven_flash_v2_5"
    elevenlabs_stt_model_id: str = "scribe_v1"
    # 0 (off) to 4 (max latency optimization, some quality/normalization trade-off).
    elevenlabs_streaming_latency: int = Field(default=3, ge=0, le=4)

    # ElevenLabs Conversational AI phone calls (two-way telephony): the agent
    # routes every turn through our own Bedrock-backed Saathi Agent via a
    # Custom LLM endpoint, rather than ElevenLabs' own model.
    elevenlabs_agent_id: str = ""
    elevenlabs_agent_phone_number_id: str = ""
    # Verifies the signed post-call webhook (elevenlabs-signature: t=...,v0=...).
    elevenlabs_webhook_secret: SecretStr = SecretStr("")
    # Authenticates ElevenLabs' own calls into us (conversation-initiation and
    # the custom-LLM endpoint), which carry no user JWT. Configured as a
    # bearer token / custom header on the ElevenLabs agent, not end-user-facing.
    elevenlabs_inbound_shared_secret: SecretStr = SecretStr("")
    memory_capture_interval_seconds: float = Field(default=30.0, ge=1, le=3600)
    memory_capture_batch_size: int = Field(default=20, ge=1, le=100)
    memory_capture_max_attempts: int = Field(default=10, ge=1, le=100)
    openweather_api_key: str = ""
    openweather_base_url: str = "https://api.openweathermap.org/data/2.5"
    open_meteo_base_url: str = "https://api.open-meteo.com/v1"
    open_meteo_geocoding_base_url: str = "https://geocoding-api.open-meteo.com/v1"
    nominatim_geocoding_base_url: str = "https://nominatim.openstreetmap.org"
    weather_cache_seconds: int = Field(default=3600, ge=300, le=21600)
    weather_max_stale_seconds: int = Field(default=21600, ge=3600, le=86400)

    storage_backend: Literal["local", "s3"] = "local"
    local_storage_path: str = "./storage"
    s3_bucket: str = ""
    s3_region: str = ""
    s3_prefix: str = "kishan-saathi-private"
    # Optional customer-managed KMS key; SSE-S3 (AES256) is used when empty.
    s3_kms_key_id: str = ""
    # Only for S3-compatible local emulators; leave empty for Amazon S3.
    s3_endpoint_url: str = ""
    max_image_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    max_diagnosis_upload_bytes: int = Field(
        default=50 * 1024 * 1024,
        ge=1024,
        le=250 * 1024 * 1024,
    )
    max_diagnosis_images: int = Field(default=12, ge=1, le=50)
    max_diagnosis_case_images: int = Field(default=36, ge=2, le=200)
    diagnosis_capture_future_tolerance_minutes: int = Field(default=10, ge=0, le=1440)
    diagnosis_capture_max_age_days: int = Field(default=3650, ge=1, le=36500)
    stored_image_max_dimension: int = Field(default=2048, ge=512, le=4096)
    source_image_max_pixels: int = Field(default=25_000_000, ge=1_000_000, le=100_000_000)
    stored_image_jpeg_quality: int = Field(default=90, ge=70, le=95)
    object_cleanup_interval_seconds: float = Field(default=30.0, ge=1, le=3600)
    object_cleanup_batch_size: int = Field(default=50, ge=1, le=500)
    object_cleanup_backoff_base_seconds: int = Field(default=60, ge=1, le=3600)
    object_cleanup_backoff_max_seconds: int = Field(default=21600, ge=60, le=86400)
    diagnosis_low_confidence_threshold: float = Field(default=0.50, gt=0, lt=1)
    diagnosis_high_confidence_threshold: float = Field(default=0.75, gt=0, lt=1)
    progression_max_images_per_timepoint: int = Field(default=3, ge=1, le=6)
    progression_max_total_image_bytes: int = Field(
        default=15 * 1024 * 1024,
        ge=1024,
        le=60 * 1024 * 1024,
    )
    progression_history_scan_limit: int = Field(default=20, ge=2, le=100)
    progression_min_image_dimension: int = Field(default=160, ge=32, le=1024)
    progression_min_image_quality_score: float = Field(default=0.45, ge=0, le=1)
    cors_allowed_origins: list[str] = Field(default_factory=list)

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: object) -> object:
        """Accept Supabase dashboard URLs while always using the asyncpg dialect."""

        if not isinstance(value, str):
            return value
        normalized = value.strip()
        if normalized.startswith("postgres://"):
            normalized = "postgresql+asyncpg://" + normalized.removeprefix("postgres://")
        elif normalized.startswith("postgresql://"):
            normalized = "postgresql+asyncpg://" + normalized.removeprefix("postgresql://")
        if "sslmode=" in normalized:
            normalized = normalized.replace("sslmode=", "ssl=")
        return normalized

    @model_validator(mode="after")
    def validate_settings(self) -> "Settings":
        if self.database_host.strip():
            if not self.database_user.strip():
                raise ValueError("DATABASE_USER_REQUIRED")
            self.database_url = (
                "postgresql+asyncpg://"
                f"{quote(self.database_user, safe='')}:"
                f"{quote(self.database_password.get_secret_value(), safe='')}@"
                f"{self.database_host.strip()}:{self.database_port}/"
                f"{quote(self.database_name, safe='')}?ssl=require"
            )
        if not self.s3_region:
            self.s3_region = self.aws_region
        if not self.cognito_region and self.cognito_user_pool_id:
            self.cognito_region = self.cognito_user_pool_id.partition("_")[0]
        if self.cognito_user_pool_id and not self.cognito_region:
            raise ValueError("COGNITO_REGION_REQUIRED")
        if not self.bedrock_model_id.strip():
            raise ValueError("BEDROCK_MODEL_ID_REQUIRED")
        if not self.bedrock_region.strip():
            raise ValueError("BEDROCK_REGION_REQUIRED")
        if self.storage_backend == "s3" and not self.s3_configured:
            raise ValueError("S3_CONFIGURATION_REQUIRED")
        if not self.s3_prefix.replace("-", "").replace("_", "").isalnum():
            raise ValueError("S3_PREFIX_INVALID")
        if self.openai_configured and not self.openai_model.strip():
            raise ValueError("OPENAI_MODEL_REQUIRED")
        if self.leaf_inference_backend == "bedrock_claude" and not self.llm_configured:
            raise ValueError("LEAF_INFERENCE_REQUIRES_BEDROCK")
        if (
            self.leaf_inference_backend == "local_onnx" or self.progression_backend == "local_onnx"
        ) and not self.leaf_model_dir.strip():
            raise ValueError("LEAF_MODEL_DIR_REQUIRED")
        if any(origin == "*" for origin in self.cors_allowed_origins):
            raise ValueError("CORS_WILDCARD_FORBIDDEN")
        # A Secrets Manager "key/value" secret injected without a JSON key arrives as a
        # whole JSON object; fail fast instead of sending it to providers as a credential.
        for name, value in (
            ("OPENAI_API_KEY", self.openai_api_key.get_secret_value()),
            ("ANTHROPIC_API_KEY", self.anthropic_api_key.get_secret_value()),
            ("COGNITO_APP_CLIENT_ID", self.cognito_app_client_id),
            ("AUTH_RATE_LIMIT_HMAC_KEY", self.auth_rate_limit_hmac_key.get_secret_value()),
            ("MEM0_API_KEY", self.mem0_api_key),
            ("TAVILY_API_KEY", self.tavily_api_key),
            ("ELEVENLABS_API_KEY", self.elevenlabs_api_key),
            ("ELEVENLABS_VOICE_ID", self.elevenlabs_voice_id),
            ("OPENWEATHER_API_KEY", self.openweather_api_key),
        ):
            stripped = value.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                raise ValueError(f"{name}_IS_A_JSON_OBJECT")
        if self.app_env == "production":
            if self.debug:
                raise ValueError("PRODUCTION_DEBUG_FORBIDDEN")
            database_url = self.database_url.casefold()
            uses_tls = "ssl=" in database_url or "sslmode=" in database_url
            if "localhost" in database_url or not uses_tls:
                raise ValueError("PRODUCTION_DATABASE_TLS_REQUIRED")
            if self.storage_backend != "s3" or not self.s3_configured:
                raise ValueError("PRODUCTION_REQUIRES_S3_STORAGE")
            if self.s3_endpoint_url:
                raise ValueError("PRODUCTION_FORBIDS_S3_ENDPOINT_OVERRIDE")
            if not self.cognito_configured:
                raise ValueError("PRODUCTION_REQUIRES_COGNITO")
            if len(self.auth_rate_limit_hmac_key.get_secret_value()) < 32:
                raise ValueError("PRODUCTION_REQUIRES_AUTH_RATE_LIMIT_HMAC_KEY")
            if not self.llm_configured:
                raise ValueError("PRODUCTION_REQUIRES_BEDROCK")
            if not self.openweather_configured:
                raise ValueError("PRODUCTION_REQUIRES_OPENWEATHER")
            if not self.mem0_api_key.strip():
                raise ValueError("PRODUCTION_REQUIRES_MEM0")
        return self

    @property
    def cognito_configured(self) -> bool:
        return bool(
            self.cognito_region and self.cognito_user_pool_id and self.cognito_app_client_id
        )

    @property
    def bedrock_configured(self) -> bool:
        return self.bedrock_use_iam or bool(self.bedrock_api_key.get_secret_value().strip())

    @property
    def anthropic_configured(self) -> bool:
        return bool(self.anthropic_api_key.get_secret_value().strip())

    @property
    def openai_configured(self) -> bool:
        return bool(self.openai_api_key.get_secret_value().strip())

    @property
    def llm_configured(self) -> bool:
        """Whether any language/vision model transport is available."""

        return self.openai_configured or self.anthropic_configured or self.bedrock_configured

    @property
    def effective_llm_model_id(self) -> str:
        """The model id string passed to the selected transport.

        The OpenAI model when OpenAI is configured. Otherwise Anthropic's own id
        when calling Claude directly (a "global."-prefixed Bedrock inference-profile
        id would mean nothing to it), else Bedrock's model id.
        """

        if self.openai_configured:
            return self.openai_model.strip()
        return self.anthropic_model_id if self.anthropic_configured else self.bedrock_model_id

    @property
    def s3_configured(self) -> bool:
        return bool(self.s3_bucket.strip() and self.s3_region.strip())

    @property
    def effective_leaf_inference_model_id(self) -> str:
        return self.leaf_inference_model_id.strip() or self.effective_llm_model_id

    @property
    def openweather_configured(self) -> bool:
        return bool(self.openweather_api_key)

    @property
    def tavily_configured(self) -> bool:
        return bool(self.tavily_api_key.strip())

    @property
    def elevenlabs_configured(self) -> bool:
        return bool(self.elevenlabs_api_key.strip() and self.elevenlabs_voice_id.strip())

    @property
    def voice_audio_configured(self) -> bool:
        if self.voice_audio_backend == "openai":
            return bool(self.realtime_voice_api_key.get_secret_value().strip())
        return self.elevenlabs_configured

    @property
    def elevenlabs_calling_configured(self) -> bool:
        return bool(
            self.elevenlabs_configured
            and self.elevenlabs_agent_id.strip()
            and self.elevenlabs_webhook_secret.get_secret_value().strip()
            and self.elevenlabs_inbound_shared_secret.get_secret_value().strip()
        )


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance."""

    return Settings()
