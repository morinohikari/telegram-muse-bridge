"""Per-user voice preset choice, persisted as JSON next to the queue."""
from __future__ import annotations

import json
from pathlib import Path

from .tts import DEFAULT_PRESET, VOICE_PRESETS


class VoicePrefs:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get(self, user_id) -> str:
        preset = self._load().get(str(user_id), DEFAULT_PRESET)
        return preset if preset in VOICE_PRESETS else DEFAULT_PRESET

    def set(self, user_id, preset: str) -> bool:
        if preset not in VOICE_PRESETS:
            return False
        data = self._load()
        data[str(user_id)] = preset
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(self.path)
        return True
