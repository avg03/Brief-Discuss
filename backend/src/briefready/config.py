"""Load optional local settings while preserving the deployment environment."""

from pathlib import Path
import os
from urllib.parse import urlsplit

from dotenv import load_dotenv


def load_settings() -> None:
    path = Path(__file__).resolve().parents[3] / ".env"
    load_dotenv(dotenv_path=path, override=False, interpolate=False)


def cors_allowed_origins() -> list[str]:
    origins = []
    for value in os.getenv("CORS_ALLOWED_ORIGINS", "").split(","):
        value = value.strip()
        if not value:
            continue
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.password is not None or url.path not in {"", "/"} or "*" in value
                or any(char.isspace() for char in value) or "?" in value or "#" in value):
            raise ValueError("CORS_ALLOWED_ORIGINS must contain exact HTTP or HTTPS origins")
        netloc = url.netloc.lower()
        if (url.scheme, url.port) in {("http", 80), ("https", 443)}:
            netloc = netloc.rsplit(":", 1)[0]
        origins.append(f"{url.scheme}://{netloc}")
    return list(dict.fromkeys(origins))


def model_debug_enabled() -> bool:
    return os.getenv("BRIEFREADY_MODEL_DEBUG", "").strip().casefold() in {"1", "true"}


def living_brief_enabled() -> bool:
    return os.getenv("BRIEFREADY_LIVING_BRIEF_ENABLED", "").strip().casefold() in {"1", "true"}


def public_trial_enabled() -> bool:
    return os.getenv("BRIEFREADY_PUBLIC_TRIAL_ENABLED", "").strip().casefold() in {"1", "true"}


def intelligence_upgrade_enabled() -> bool:
    """The intelligence workflow is a standard product feature."""
    return True
