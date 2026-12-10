"""Shared configuration for RM Que Voice.

Loads .env from the project root (idempotent — never overrides variables
that are already set in the environment). If FREELLMAPI_API_KEY is still
missing, it falls back to reading ~/ai-it-agent/.env so the beta works on
this Mac with zero setup. Key values are never printed or logged.
"""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

_FALLBACK_ENV = Path.home() / "ai-it-agent" / ".env"


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def _ensure_fallback() -> None:
    if not os.environ.get("FREELLMAPI_API_KEY"):
        _load_env_file(_FALLBACK_ENV)


_load_env_file(PROJECT_ROOT / ".env")


def freellm_api_key() -> str:
    """The freellmapi key, falling back to RM Que Bot's .env if needed."""
    _ensure_fallback()
    return os.environ.get("FREELLMAPI_API_KEY", "").strip()


def freellm_base_url() -> str:
    """Base URL for the OpenAI-compatible brain (must include /v1)."""
    _ensure_fallback()
    return os.environ.get("FREELLMAPI_BASE_URL", "http://127.0.0.1:31415/v1").rstrip("/")


def model_name() -> str:
    _ensure_fallback()
    return os.environ.get("QUEBOT_MODEL", "auto").strip() or "auto"


def audio_model_name() -> str:
    """Model for the STT/TTS endpoints.

    freellmapi's chat router understands routing suffixes like "auto:smart",
    but its audio router only accepts bare model ids — so strip the suffix
    ("auto:smart" -> "auto").
    """
    return model_name().split(":")[0]


# ---------------------------------------------------------------------------
# overflow lane (flavor 2): when the local brain is at capacity, live calls
# can spill over to a cloud brain instead of being dropped
# ---------------------------------------------------------------------------

def local_capacity() -> int:
    """How many simultaneous live calls the local Mac serves on its own brain.
    Beyond this, calls use the cloud lane (if configured) or overflow to
    voicemail (see /twiml)."""
    try:
        return max(1, int(os.environ.get("SOFIA_MAX_LOCAL_CALLS", "2")))
    except ValueError:
        return 2


def cloud_lane_base_url() -> str:
    """Optional cloud brain (any OpenAI-compatible audio+chat endpoint).
    Empty = no cloud lane; overflow falls back to voicemail."""
    return os.environ.get("FREELLMAPI_CLOUD_BASE_URL", "").strip().rstrip("/")


def cloud_lane_api_key() -> str:
    """Never printed or logged."""
    return os.environ.get("FREELLMAPI_CLOUD_API_KEY", "").strip()


def cloud_lane_model() -> str:
    return os.environ.get("FREELLMAPI_CLOUD_MODEL", "auto").strip() or "auto"


def cloud_lane_enabled() -> bool:
    return bool(cloud_lane_base_url() and cloud_lane_api_key())
