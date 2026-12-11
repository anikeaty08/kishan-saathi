"""Startup dependency container and provider/plugin bindings."""

from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.config import Settings
from app.integrations.anthropic.client import AnthropicDirectClient
from app.integrations.audio.calls_provider import CallingProvider, UnavailableCallingProvider
from app.integrations.audio.elevenlabs import ElevenLabsAudioProvider
from app.integrations.audio.elevenlabs_calls import ElevenLabsCallingProvider
from app.integrations.audio.openai_speech import OpenAIAudioProvider
from app.integrations.audio.provider import AudioProvider, UnavailableAudioProvider
from app.integrations.auth.accounts import AccountAuthProvider, UnavailableAccountAuthProvider
from app.integrations.auth.cognito import CognitoAuthProvider
from app.integrations.auth.cognito_accounts import CognitoAccountAuthProvider
from app.integrations.auth.provider import AuthProvider, UnavailableAuthProvider
from app.integrations.bedrock.client import BedrockConverseClient, ConverseTransport
from app.integrations.geocoding.open_meteo import OpenMeteoGeocodingProvider
from app.integrations.geocoding.provider import GeocodingProvider
from app.integrations.inference.bedrock_claude import BedrockClaudeLeafInferenceProvider
from app.integrations.inference.provider import (
    LeafInferenceProvider,
    UnavailableLeafInferenceProvider,
)
from app.integrations.llm.bedrock_converse import BedrockConverseProvider
from app.integrations.llm.provider import LLMProvider, UnavailableLLMProvider
from app.integrations.memory.mem0 import Mem0MemoryProvider
from app.integrations.memory.provider import MemoryProvider, UnavailableMemoryProvider
from app.integrations.progression.bedrock_converse import BedrockProgressionProvider
from app.integrations.progression.provider import (
    ProgressionProvider,
    UnavailableProgressionProvider,
)
from app.integrations.search.provider import UnavailableWebSearchProvider, WebSearchProvider
from app.integrations.search.tavily import TavilySearchProvider
from app.integrations.storage.local import LocalObjectStorage
from app.integrations.storage.provider import ObjectStorageProvider
from app.integrations.storage.s3 import S3ObjectStorage
from app.integrations.usage.provider import AIUsageSink
from app.integrations.weather.open_meteo import OpenMeteoForecastProvider
from app.integrations.weather.openweather import (
    OpenWeatherCurrentProvider,
    UnavailableCurrentWeatherProvider,
)
from app.integrations.weather.provider import CurrentWeatherProvider, ForecastWeatherProvider

if TYPE_CHECKING:
    from app.integrations.inference.local_onnx import LocalOnnxLeafInferenceProvider


def build_auth_provider(settings: Settings) -> AuthProvider:
    """Select the configured authentication adapter once during startup."""

    if not settings.cognito_configured:
        return UnavailableAuthProvider()
    return CognitoAuthProvider(settings)


def build_account_auth_provider(settings: Settings) -> AccountAuthProvider:
    if not settings.cognito_configured:
        return UnavailableAccountAuthProvider()
    return CognitoAccountAuthProvider(settings)


def build_object_storage(settings: Settings) -> ObjectStorageProvider:
    """Select local development storage or private, encrypted Amazon S3."""

    if settings.storage_backend == "s3":
        return S3ObjectStorage(settings)
    return LocalObjectStorage(settings.local_storage_path)


def _claude_transport(settings: Settings) -> ConverseTransport:
    """Prefer calling Claude directly over Bedrock whenever it is configured.

    Both implement the same :class:`ConverseTransport` contract, so every
    caller below is unchanged by which one it receives.
    """

    if settings.anthropic_configured:
        return AnthropicDirectClient(settings)
    return BedrockConverseClient(settings)


def build_leaf_inference_provider(settings: Settings) -> LeafInferenceProvider:
    """Select the vision classifier plugin, or fail honestly if none is configured.

    ``bedrock_claude`` is a provider plugin behind the same typed protocol as any
    future trained checkpoint: swapping this one config value is the only change
    needed anywhere in the codebase once an evaluated model is ready.
    """

    if settings.leaf_inference_backend == "bedrock_claude" and (
        settings.bedrock_configured or settings.anthropic_configured
    ):
        return BedrockClaudeLeafInferenceProvider(settings, client=_claude_transport(settings))
    if settings.leaf_inference_backend == "local_onnx":
        return _local_classifier(settings.leaf_model_dir)
    return UnavailableLeafInferenceProvider()


def build_llm_provider(settings: Settings, usage_sink: AIUsageSink | None = None) -> LLMProvider:
    if not (settings.bedrock_configured or settings.anthropic_configured):
        return UnavailableLLMProvider()
    return BedrockConverseProvider(
        settings, client=_claude_transport(settings), usage_sink=usage_sink
    )


def build_memory_provider(settings: Settings) -> MemoryProvider:
    if not settings.mem0_api_key:
        return UnavailableMemoryProvider()
    return Mem0MemoryProvider(settings.mem0_api_key)


@lru_cache(maxsize=2)
def _local_classifier(model_dir: str) -> "LocalOnnxLeafInferenceProvider":
    """One shared ONNX session per checkpoint for diagnosis and progression."""

    from app.integrations.inference.local_onnx import LocalOnnxLeafInferenceProvider

    return LocalOnnxLeafInferenceProvider(Path(model_dir))


def build_progression_provider(settings: Settings) -> ProgressionProvider:
    """Bind the trained local comparator, or Claude comparison when a transport exists."""

    if settings.progression_backend == "local_onnx":
        from app.integrations.progression.local_onnx import LocalProgressionProvider

        return LocalProgressionProvider(_local_classifier(settings.leaf_model_dir))
    if not (settings.bedrock_configured or settings.anthropic_configured):
        return UnavailableProgressionProvider()
    return BedrockProgressionProvider(settings, client=_claude_transport(settings))


def build_audio_provider(settings: Settings) -> AudioProvider:
    """Select the configured provider for voice notes and reviewed speech."""

    if not settings.voice_audio_configured:
        return UnavailableAudioProvider()
    if settings.voice_audio_backend == "openai":
        return OpenAIAudioProvider(settings.realtime_voice_api_key.get_secret_value())
    return ElevenLabsAudioProvider(settings)


def build_calling_provider(settings: Settings) -> CallingProvider:
    """Select ElevenLabs telephony, or fail honestly until it is configured."""

    if settings.elevenlabs_calling_configured:
        return ElevenLabsCallingProvider(settings)
    return UnavailableCallingProvider()


def build_current_weather_provider(settings: Settings) -> CurrentWeatherProvider:
    if not settings.openweather_api_key:
        return UnavailableCurrentWeatherProvider()
    return OpenWeatherCurrentProvider(settings)


def build_forecast_weather_provider(settings: Settings) -> ForecastWeatherProvider:
    return OpenMeteoForecastProvider(settings)


def build_geocoding_provider(settings: Settings) -> GeocodingProvider:
    return OpenMeteoGeocodingProvider(settings)


def build_web_search_provider(settings: Settings) -> WebSearchProvider:
    if not settings.tavily_configured:
        return UnavailableWebSearchProvider()
    return TavilySearchProvider(settings)
