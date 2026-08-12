import json
import os
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("AICC_DATA_DIR", BASE_DIR / "data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR = DATA_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "cinema.db"
SETTINGS_PATH = DATA_DIR / "settings.json"


def _load_settings() -> dict:
    if SETTINGS_PATH.exists():
        try:
            return json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


SETTINGS = _load_settings()


def save_settings(data: dict) -> None:
    SETTINGS.clear()
    SETTINGS.update(data or {})
    SETTINGS_PATH.write_text(json.dumps(SETTINGS, ensure_ascii=False, indent=2), encoding="utf-8")


MODELS = {
    "openai-compatible-text": {
        "vision": False,
        "model": os.environ.get("AICC_TEXT_MODEL", "gpt-4.1-mini"),
    },
    "openai-compatible-vision": {
        "vision": True,
        "model": os.environ.get("AICC_VISION_MODEL", "gpt-4.1"),
    },
}

SETTINGS.setdefault("cinema_root", os.environ.get("AICC_MOVIES_DIR", str(BASE_DIR / "movies")))
SETTINGS.setdefault("cinema_model_key", os.environ.get("AICC_CINEMA_MODEL_KEY", "openai-compatible-vision"))
SETTINGS.setdefault("cinema_text_model_key", os.environ.get("AICC_CINEMA_TEXT_MODEL_KEY", "openai-compatible-text"))


def load_worldbook() -> dict:
    return {
        "ai_name": os.environ.get("AICC_AI_NAME", "AI"),
        "ai_persona": os.environ.get("AICC_AI_PERSONA", "温和、简短、像陪朋友看电影时随口说话。"),
        "user_name": os.environ.get("AICC_USER_NAME", "你"),
        "user_persona": "",
    }
