"""
Runtime configuration for Prelude.

Exposes:
    configs          — dict populated from api/config/lang.json (and extensions if added)
    WIKI_AUTH_MODE   — bool, gates the UI behind an access code when True
    WIKI_AUTH_CODE   — str, the access code compared against user input
"""

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


# Auth settings
raw_auth_mode = os.environ.get("PRELUDE_AUTH_MODE", "False")
WIKI_AUTH_MODE = raw_auth_mode.lower() in ("true", "1", "t")
WIKI_AUTH_CODE = os.environ.get("PRELUDE_AUTH_CODE", "")

# Optional override for the config directory
CONFIG_DIR = os.environ.get("PRELUDE_CONFIG_DIR", None)


def _load_json_config(filename: str) -> dict:
    """Load a JSON config file from CONFIG_DIR (if set) or api/config/."""
    try:
        config_path = Path(CONFIG_DIR) / filename if CONFIG_DIR else Path(__file__).parent / "config" / filename
        logger.info(f"Loading configuration from {config_path}")
        if not config_path.exists():
            logger.warning(f"Configuration file {config_path} does not exist")
            return {}
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Error loading configuration file {filename}: {e}")
        return {}


_DEFAULT_LANG_CONFIG = {
    "supported_languages": {
        "en": "English",
        "ja": "Japanese (日本語)",
        "zh": "Mandarin Chinese (中文)",
        "zh-tw": "Traditional Chinese (繁體中文)",
        "es": "Spanish (Español)",
        "kr": "Korean (한국어)",
        "vi": "Vietnamese (Tiếng Việt)",
        "pt-br": "Brazilian Portuguese (Português Brasileiro)",
        "fr": "Français (French)",
        "ru": "Русский (Russian)",
    },
    "default": "en",
}


configs: dict = {}

_lang = _load_json_config("lang.json")
if _lang and "supported_languages" in _lang and "default" in _lang:
    configs["lang_config"] = _lang
else:
    configs["lang_config"] = _DEFAULT_LANG_CONFIG
