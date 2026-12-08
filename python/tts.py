"""Text to speech with Piper (local, open-source, CPU) for the AI answers in audio (api-whisper#19).

Voices are Piper models in var/voices ({id}.onnx + {id}.onnx.json); a new voice is just a new pair of files.
A voice is loaded only when used and released after TTS_IDLE_UNLOAD seconds idle (small shared server).
The audio leaves as OGG/Opus mono: WhatsApp plays it as a voice message.
"""
import gc
import json
import os
import re
import subprocess
import threading
import time

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

SPEED_MIN, SPEED_MAX = 0.5, 2.0
PAUSE_MIN, PAUSE_MAX = 0.0, 2.0
VOICE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")

# Names shown in the admin for the known Piper voices (others show their file name).
LABELS = {
    "pt_BR-faber-medium": "Faber (masculina, pt-BR)",
    "pt_BR-cadu-medium": "Cadu (masculina, pt-BR)",
    "pt_BR-jeff-medium": "Jeff (masculina, pt-BR)",
    "pt_BR-edresson-low": "Edresson (masculina, pt-BR, qualidade baixa)",
}


class TtsError(Exception):
    """Invalid request (status 400) or synthesis failure (status 500)."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def voices_dir():
    return os.getenv("TTS_VOICES_DIR") or os.path.join(BASE_DIR, "var/voices")


def default_voice():
    return os.getenv("TTS_DEFAULT_VOICE", "pt_BR-faber-medium")


def max_chars():
    return int(os.getenv("TTS_MAX_CHARS", "2000"))


def list_voices():
    """Installed voices, sorted by id."""
    folder = voices_dir()
    if not os.path.isdir(folder):
        return []
    out = []
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".onnx"):
            continue
        voice_id = name[: -len(".onnx")]
        config_path = os.path.join(folder, name + ".json")
        if not VOICE_RE.match(voice_id) or not os.path.isfile(config_path):
            continue
        try:
            with open(config_path, encoding="utf-8") as f:
                config = json.load(f)
        except (OSError, ValueError):
            continue
        language = (config.get("language") or {}).get("code") or config.get("espeak", {}).get("voice", "")
        out.append({
            "id": voice_id,
            "label": LABELS.get(voice_id, voice_id),
            "language": language,
            "quality": (config.get("audio") or {}).get("quality", ""),
        })
    return out


def resolve_voice(voice):
    """The requested voice when installed, else the default one, else the first installed."""
    ids = [v["id"] for v in list_voices()]
    if not ids:
        raise TtsError("no voice installed", status=503)
    for candidate in (voice or "", default_voice()):
        if candidate in ids:
            return candidate
    return ids[0]


def clamp(value, low, high, default):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return max(low, min(high, value))


def clean_text(text):
    """Plain speakable text: no markdown marks, links read as words, limited size."""
    text = str(text or "")
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", text)  # [label](url) -> label
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_`#>~|]+", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text).strip()
    if not text:
        raise TtsError("empty text")
    if len(text) > max_chars():
        text = text[: max_chars()].rsplit(" ", 1)[0]
    return text


class _Voices:
    """Loaded Piper voices, released when idle."""

    def __init__(self):
        self._lock = threading.Lock()
        self._loaded = {}
        self._last_used = 0.0

    def synthesize(self, voice_id, text, speed, pause):
        from piper_tts import SynthesisConfig  # heavy import: only when needed

        with self._lock:
            voice = self._load(voice_id)
            config = SynthesisConfig(length_scale=1.0 / speed)
            pcm = bytearray()
            rate = 22050
            # One chunk per sentence; synthesize() ignores sentence_silence (only synthesize_wav applies it).
            for i, chunk in enumerate(voice.synthesize(text, syn_config=config)):
                rate = chunk.sample_rate
                if i > 0 and pause > 0:
                    pcm.extend(b"\0\0" * int(rate * pause))
                pcm.extend(chunk.audio_int16_bytes)
            self._last_used = time.time()
            return bytes(pcm), rate

    def _load(self, voice_id):
        if voice_id not in self._loaded:
            from piper_tts import PiperVoice

            # One voice in memory at a time: the server is small.
            self._loaded.clear()
            gc.collect()
            self._loaded[voice_id] = PiperVoice.load(os.path.join(voices_dir(), voice_id + ".onnx"))
        return self._loaded[voice_id]

    def release_idle(self, idle_seconds):
        with self._lock:
            if self._loaded and time.time() - self._last_used > idle_seconds:
                self._loaded.clear()
                gc.collect()


VOICES = _Voices()


def to_ogg_opus(pcm, rate):
    """16-bit mono PCM -> OGG/Opus (WhatsApp voice message format)."""
    try:
        result = subprocess.run(
            [
                os.getenv("FFMPEG_BIN", "ffmpeg"), "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
                "-c:a", "libopus", "-b:a", "32k", "-application", "voip", "-f", "ogg", "pipe:1",
            ],
            input=pcm, capture_output=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise TtsError("audio encoding failed: " + str(e), status=500) from e
    if result.returncode != 0 or not result.stdout:
        raise TtsError("audio encoding failed: " + result.stderr.decode(errors="replace")[:200], status=500)
    return result.stdout


def speak(text, voice=None, speed=1.0, pause=0.3):
    """Returns (ogg_bytes, voice_id)."""
    text = clean_text(text)
    voice_id = resolve_voice(voice)
    speed = clamp(speed, SPEED_MIN, SPEED_MAX, 1.0)
    pause = clamp(pause, PAUSE_MIN, PAUSE_MAX, 0.3)
    pcm, rate = VOICES.synthesize(voice_id, text, speed, pause)
    return to_ogg_opus(pcm, rate), voice_id


def start_idle_release(idle_seconds):
    def loop():
        while True:
            time.sleep(30)
            VOICES.release_idle(idle_seconds)

    threading.Thread(target=loop, name="tts-idle-release", daemon=True).start()
