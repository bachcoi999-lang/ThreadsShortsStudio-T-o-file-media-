"""Application paths and settings persistence."""

from __future__ import annotations

import json
from pathlib import Path

from app.models import AppSettings


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
SETTINGS_PATH = DATA_DIR / "settings.json"
PROJECTS_DIR = PROJECT_ROOT / "Projects"
BROWSER_PROFILE_DIR = PROJECT_ROOT / "browser_profile"


def load_settings(path: Path = SETTINGS_PATH) -> AppSettings:
    """Load settings, returning defaults when the file is absent or invalid JSON."""
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        return AppSettings()
    try:
        with path.open("r", encoding="utf-8") as settings_file:
            payload = json.load(settings_file)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return AppSettings()
    if not isinstance(payload, dict):
        return AppSettings()
    try:
        return AppSettings.from_dict(payload)
    except (TypeError, ValueError):
        return AppSettings()


def save_settings(settings: AppSettings, path: Path = SETTINGS_PATH) -> None:
    """Save settings as readable UTF-8 JSON."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as settings_file:
        json.dump(settings.to_dict(), settings_file, ensure_ascii=False, indent=2)
        settings_file.write("\n")
