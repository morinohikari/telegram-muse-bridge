"""Voice replies: text -> Telegram voice note (OGG/Opus), pluggable TTS.

When a request arrived as voice/audio/video_note and the worker's reply
has text, the daemon can speak the reply back as a voice note instead
of sending text (config ``voice_reply_to_voice``, default on; a reply
may force it with ``"voice": true`` or opt out with ``"voice": false``).
If synthesis or the voice send fails, the daemon falls back to the
plain text reply — the user always gets an answer.

Backends (``BRIDGE_TTS_BACKEND`` = auto|command|piper|muse|off):

- ``command``: any local command via ``BRIDGE_TTS_CMD`` with ``{text}``
  / ``{out}`` / ``{lang}`` placeholders; it must write an audio file to
  ``{out}``. Universal hook for espeak-ng, a wrapper script, anything.
- ``piper``: offline Piper TTS. Needs a voice model: set
  ``BRIDGE_TTS_PIPER_MODEL`` to a ``.onnx`` path (e.g. the Persian
  ``fa_IR-amir-medium``), or drop models in ``.tts/voices/`` next to the
  repo. The piper executable is ``BRIDGE_TTS_PIPER_BIN``, else
  ``.tts/venv/bin/python -m piper``, else ``piper`` on PATH. Output is
  converted to OGG/Opus with ffmpeg when available (Telegram voice
  notes want Opus); without ffmpeg the WAV is sent as-is.
- ``muse``: the Muse ``/opt/hatch/bin/tts`` CLI, when present. Note it
  does not support Persian (fa) — synthesis then fails and the daemon
  falls back to text.

``auto`` order: command (if configured) -> piper (if a model is found)
-> muse (if the CLI exists) -> unavailable.

CLI::

    python3 -m bridge.tts --check            # which backend, if any
    python3 -m bridge.tts "سلام" out.ogg    # synthesize one file
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
VOICE_KINDS = ("voice", "audio", "video_note")
MAX_TTS_CHARS = 1500  # longer replies stay text (links/code don't speak well)


@dataclass
class TtsResult:
    ok: bool
    path: Path | None = None
    backend: str = "unavailable"
    detail: str = ""


def clean_for_speech(text: str) -> str:
    """Strip markdown/emoji-ish noise so TTS reads words, not symbols."""
    t = re.sub(r"```.*?```", " ", text, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[*_#>|~]", " ", t)
    t = re.sub(r"[\U0001F000-\U0001FAFF☀-➿️]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def detect_lang(text: str) -> str:
    return "fa" if re.search(r"[؀-ۿ]", text) else "en"


# Voice presets: (label_fa, label_en). Real Persian voices, no
# pitch-shifted stand-ins (the old Piper presets all sounded male):
# - voca_female/voca_male: tiny-voca-persian (Apache-2.0 lineage)
# - parisa/mana: tiny-ava v2 Persian female (CC BY 4.0 — credit
#   Mehdi Allahyari / OncillaAI, see README)
# - maya: tiny-ava v2 English female (CC BY 4.0, same credit)
# Persian text is spoken as Persian; English stays English (Maya).
# Synthesis runs in fa_voice.py under the fa-tts venv; Piper
# remains the fallback when the fa models are not installed.
VOICE_PRESETS = {
    "parisa": ("پریسا (زن فارسی)", "Parisa (Persian female)"),
    "mana": ("مانا (زن فارسی)", "Mana (Persian female)"),
    "voca_female": ("زن فارسی ۲", "Persian female 2"),
    "voca_male": ("مرد فارسی", "Persian male"),
    "maya": ("مایا (زن انگلیسی)", "Maya (English female)"),
}
DEFAULT_PRESET = "parisa"


def _fa_python() -> Path | None:
    env = os.environ.get("BRIDGE_TTS_FA_PYTHON")
    cands = [Path(env).expanduser()] if env else []
    cands += [REPO / ".tts" / "fa-venv" / "bin" / "python",
              REPO.parent / ".bridge-tts" / "fa-venv" / "bin" / "python"]
    return next((c for c in cands if c.exists()), None)


def _fa_available() -> bool:
    if _fa_python() is None:
        return False
    dirs = []
    if os.environ.get("BRIDGE_TTS_FA_DIR"):
        dirs.append(Path(os.environ["BRIDGE_TTS_FA_DIR"]).expanduser())
    dirs += [REPO / ".tts" / "fa", REPO.parent / ".bridge-tts" / "fa"]
    return any((d / "ava" / "tiny-ava-v2.onnx").exists() for d in dirs)


def _voices_dirs():
    return (REPO / ".tts" / "voices", REPO.parent / ".bridge-tts" / "voices")


def _piper_model(preset: str = DEFAULT_PRESET, lang: str = "fa") -> Path | None:
    env = os.environ.get("BRIDGE_TTS_PIPER_MODEL")
    if env and Path(env).expanduser().exists():
        return Path(env).expanduser()
    for voices in _voices_dirs():
        if voices.is_dir():
            models = sorted(voices.glob("*.onnx"))
            if models:
                return models[0]
    return None


def _piper_cmd() -> list[str] | None:
    env = os.environ.get("BRIDGE_TTS_PIPER_BIN")
    if env:
        return shlex.split(env)
    for venv_py in (REPO / ".tts" / "venv" / "bin" / "python",
                    REPO.parent / ".bridge-tts" / "venv" / "bin" / "python"):
        if venv_py.exists():
            return [str(venv_py), "-m", "piper"]
    exe = shutil.which("piper")
    return [exe] if exe else None


def backend_status() -> dict:
    forced = os.environ.get("BRIDGE_TTS_BACKEND", "auto").lower()
    if forced == "off":
        return {"backend": "off", "detail": "BRIDGE_TTS_BACKEND=off"}
    if os.environ.get("BRIDGE_TTS_CMD"):
        return {"backend": "command", "detail": "BRIDGE_TTS_CMD set"}
    if _fa_available():
        return {"backend": "fa", "detail": "tiny-voca + tiny-ava Persian voices"}
    model, cmd = _piper_model(), _piper_cmd()
    if model and cmd:
        return {"backend": "piper", "detail": f"model {model.name}"}
    if Path("/opt/hatch/bin/tts").exists():
        return {"backend": "muse",
                "detail": "/opt/hatch/bin/tts (no Persian support)"}
    return {"backend": "unavailable",
            "detail": "no BRIDGE_TTS_CMD, piper model, or muse tts"}


def _to_opus(src: Path, dest: Path, pitch: float = 1.0,
             tempo: float = 1.0, extra: str = "") -> Path:
    if dest.suffix == ".ogg" and shutil.which("ffmpeg"):
        filt = []
        if pitch != 1.0 or tempo != 1.0:
            # Rubberband: formant-preserved pitch shift (natural voice,
            # not chipmunk) plus independent tempo.
            filt.append(f"rubberband=pitch={pitch}:tempo={tempo}:"
                        "formant=preserved")
        if extra:
            filt.append(extra)
        if filt:
            filt.append("aresample=48000")  # loudnorm upsamples to 192k
        args = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
        if filt:
            args += ["-af", ",".join(filt)]
        args += ["-ar", "48000", "-ac", "1", "-c:a", "libopus", "-b:a", "48k", str(dest)]
        r = subprocess.run(args, capture_output=True, timeout=120)
        if r.returncode == 0 and dest.exists() and dest.stat().st_size > 0:
            return dest
    if src != dest:
        shutil.copyfile(src, dest)
    return dest


def synthesize(text: str, dest: Path, lang: str | None = None,
               preset: str = DEFAULT_PRESET) -> TtsResult:
    """Never raises; failure returns ok=False so caller sends text."""
    spoken = clean_for_speech(text)
    if not spoken:
        return TtsResult(False, detail="nothing speakable")
    if len(spoken) > MAX_TTS_CHARS:
        return TtsResult(False, detail=f"text too long ({len(spoken)} chars)")
    lang = lang or detect_lang(spoken)
    dest.parent.mkdir(parents=True, exist_ok=True)
    timeout = int(os.environ.get("BRIDGE_TTS_TIMEOUT", "120"))
    status = backend_status()
    backend = status["backend"]
    try:
        if backend == "command":
            cmd = os.environ["BRIDGE_TTS_CMD"].format(
                text=shlex.quote(spoken), out=shlex.quote(str(dest)),
                lang=lang)
            r = subprocess.run(["bash", "-c", cmd], capture_output=True,
                               text=True, timeout=timeout)
            if r.returncode != 0 or not dest.exists() \
                    or dest.stat().st_size == 0:
                return TtsResult(False, backend=backend,
                                 detail=(r.stderr or "command failed")[:200])
            return TtsResult(True, dest, backend)
        if backend == "fa":
            wav = dest.with_suffix(".wav")
            preset = preset if preset in VOICE_PRESETS else DEFAULT_PRESET
            r = subprocess.run(
                [str(_fa_python()), str(REPO / "fa_voice.py"),
                 preset, lang, str(wav)],
                input=spoken, capture_output=True, text=True,
                timeout=timeout)
            if r.returncode != 0 or not wav.exists() \
                    or wav.stat().st_size == 0:
                return TtsResult(False, backend=backend,
                                 detail=(r.stderr or "fa tts failed")[:200])
            out = _to_opus(wav, dest, extra="loudnorm=I=-16:TP=-1.5")
            wav.unlink(missing_ok=True)
            return TtsResult(True, out, backend)
        if backend == "piper":
            wav = dest.with_suffix(".wav")
            r = subprocess.run(
                _piper_cmd() + ["-m", str(_piper_model(preset, lang)),
                                "--noise-scale", "0.55",
                                "--noise-w-scale", "0.8",
                                "--sentence-silence", "0.25",
                                "-f", str(wav)],
                input=spoken, capture_output=True, text=True,
                timeout=timeout)
            if r.returncode != 0 or not wav.exists() \
                    or wav.stat().st_size == 0:
                return TtsResult(False, backend=backend,
                                 detail=(r.stderr or "piper failed")[:200])
            out = _to_opus(wav, dest)
            wav.unlink(missing_ok=True)
            return TtsResult(True, out, backend)
        if backend == "muse":
            mp3 = dest.with_suffix(".mp3")
            r = subprocess.run(
                ["/opt/hatch/bin/tts", "speak", "--text-stdin",
                 "--language", lang, "--output", str(mp3)],
                input=spoken, capture_output=True, text=True,
                timeout=timeout)
            if r.returncode != 0 or not mp3.exists() \
                    or mp3.stat().st_size == 0:
                return TtsResult(False, backend=backend,
                                 detail=(r.stderr or "muse tts failed")[:200])
            out = _to_opus(mp3, dest)
            mp3.unlink(missing_ok=True)
            return TtsResult(True, out, backend)
        return TtsResult(False, backend=backend, detail=status["detail"])
    except Exception as e:  # timeout, missing binary, ...
        return TtsResult(False, backend=backend, detail=str(e)[:200])


def wants_voice_reply(req: dict, data: dict, cfg_enabled: bool) -> bool:
    """Voice in -> voice out, unless the reply says otherwise."""
    if "voice" in data:
        return data["voice"] is True
    if not cfg_enabled:
        return False
    kinds = set(req.get("input_kinds") or [])
    media_kind = (req.get("media") or {}).get("kind")
    return bool(kinds & set(VOICE_KINDS)) or media_kind in VOICE_KINDS


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--check"]:
        print(backend_status())
        return 0
    if len(argv) == 2:
        res = synthesize(argv[0], Path(argv[1]))
        print(res)
        return 0 if res.ok else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
