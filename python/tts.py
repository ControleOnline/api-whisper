"""Text to speech for the AI answers in audio (api-whisper#19, #22).

Engines (all free; each one is listed only when installed/configured, see TTS_ENGINES):
- piper:  local, CPU. Voices are Piper models in var/voices ({id}.onnx + {id}.onnx.json). Voice id = file name.
- edge:   Microsoft Edge neural voices (online, no key; package edge-tts). Voice id = "edge:<ShortName>".
- kokoro: local, CPU (package kokoro, ~330 MB in memory while loaded). Voice id = "kokoro:<name>".
- gemini: Gemini TTS on the free tier (online, GEMINI_API_KEY). Voice id = "gemini:<name>".
Local models are loaded only when used and released after TTS_IDLE_UNLOAD seconds idle (small shared server).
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
ENGINE_VOICE_RE = re.compile(r"^(edge|kokoro|gemini):([A-Za-z0-9_.-]{1,100})$")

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


# Gender of the known Piper voices ("" when unknown).
PIPER_GENDERS = {
    "pt_BR-faber-medium": "male",
    "pt_BR-cadu-medium": "male",
    "pt_BR-jeff-medium": "male",
    "pt_BR-edresson-low": "male",
}

# Voices offered by the other engines (pt-BR first; the engines have more, add them here).
EDGE_VOICES = [
    ("pt-BR-FranciscaNeural", "Francisca (feminina, pt-BR)", "female", "pt-BR"),
    ("pt-BR-ThalitaMultilingualNeural", "Thalita (feminina, pt-BR)", "female", "pt-BR"),
    ("pt-BR-AntonioNeural", "Antonio (masculina, pt-BR)", "male", "pt-BR"),
]
KOKORO_VOICES = [
    ("pf_dora", "Dora (feminina, pt-BR)", "female", "pt-BR"),
    ("pm_alex", "Alex (masculina, pt-BR)", "male", "pt-BR"),
    ("pm_santa", "Santa (masculina, pt-BR)", "male", "pt-BR"),
]
GEMINI_VOICES = [
    ("Kore", "Kore (feminina, multilíngue)", "female", "pt-BR"),
    ("Aoede", "Aoede (feminina, multilíngue)", "female", "pt-BR"),
    ("Leda", "Leda (feminina, multilíngue)", "female", "pt-BR"),
    ("Puck", "Puck (masculina, multilíngue)", "male", "pt-BR"),
    ("Charon", "Charon (masculina, multilíngue)", "male", "pt-BR"),
]


def enabled_engines():
    """Engines allowed by TTS_ENGINES (comma separated); each still needs to be installed/configured."""
    raw = os.getenv("TTS_ENGINES", "piper,edge,kokoro,gemini")
    return [e.strip().lower() for e in raw.split(",") if e.strip()]


def _module_available(name):
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def engine_available(engine):
    if engine not in enabled_engines():
        return False
    if engine == "piper":
        return True
    if engine == "edge":
        return _module_available("edge_tts")
    if engine == "kokoro":
        return _module_available("kokoro")
    if engine == "gemini":
        return bool(os.getenv("GEMINI_API_KEY"))
    return False


def voices_dir():
    return os.getenv("TTS_VOICES_DIR") or os.path.join(BASE_DIR, "var/voices")


def default_voice():
    return os.getenv("TTS_DEFAULT_VOICE", "pt_BR-faber-medium")


def max_chars():
    return int(os.getenv("TTS_MAX_CHARS", "2000"))


def list_voices():
    """Voices of every available engine: Piper first (sorted by id), then the other engines."""
    out = _piper_voices() if engine_available("piper") else []
    for engine, table in (("edge", EDGE_VOICES), ("kokoro", KOKORO_VOICES), ("gemini", GEMINI_VOICES)):
        if engine_available(engine):
            for name, label, gender, language in table:
                out.append({
                    "id": engine + ":" + name, "label": label, "language": language,
                    "quality": "", "engine": engine, "gender": gender,
                })
    return out


def _piper_voices():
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
            "engine": "piper",
            "gender": PIPER_GENDERS.get(voice_id, ""),
        })
    return out


def resolve_voice(voice, engine=None):
    """The requested voice when available, else the first voice of the requested engine,
    else the default one, else the first available."""
    voices = list_voices()
    ids = [v["id"] for v in voices]
    if not ids:
        raise TtsError("no voice installed", status=503)
    if voice and voice in ids:
        return voice
    if engine:
        for v in voices:
            if v["engine"] == engine:
                return v["id"]
    if default_voice() in ids:
        return default_voice()
    return ids[0]


def engine_of(voice_id):
    match = ENGINE_VOICE_RE.match(voice_id or "")
    return match.group(1) if match else "piper"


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
    return encode_ogg_opus(pcm, ["-f", "s16le", "-ar", str(rate), "-ac", "1"])


def atempo_filter(speed):
    """ffmpeg filter for engines without a native speed setting (atempo accepts 0.5..2.0)."""
    if abs(speed - 1.0) < 0.01:
        return []
    return ["-filter:a", "atempo=%.3f" % speed]


def encode_ogg_opus(data, input_args, extra_args=()):
    """Any audio ffmpeg reads (raw PCM described by input_args, MP3, WAV...) -> mono OGG/Opus."""
    try:
        result = subprocess.run(
            [
                os.getenv("FFMPEG_BIN", "ffmpeg"), "-hide_banner", "-loglevel", "error",
                *input_args, "-i", "pipe:0", *extra_args, "-ac", "1",
                "-c:a", "libopus", "-b:a", "32k", "-application", "voip", "-f", "ogg", "pipe:1",
            ],
            input=data, capture_output=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise TtsError("audio encoding failed: " + str(e), status=500) from e
    if result.returncode != 0 or not result.stdout:
        raise TtsError("audio encoding failed: " + result.stderr.decode(errors="replace")[:200], status=500)
    return result.stdout


def _edge_synthesize(name, text, speed):
    """Edge neural voice -> MP3 bytes (online, no key)."""
    import asyncio

    import edge_tts

    rate = "%+d%%" % round((speed - 1.0) * 100)

    async def run():
        audio = bytearray()
        async for chunk in edge_tts.Communicate(text, name, rate=rate).stream():
            if chunk.get("type") == "audio":
                audio.extend(chunk["data"])
        return bytes(audio)

    try:
        data = asyncio.run(run())
    except Exception as e:  # network or service failure
        raise TtsError("edge synthesis failed: " + str(e)[:200], status=502) from e
    if not data:
        raise TtsError("edge synthesis returned no audio", status=502)
    return data


def _gemini_synthesize(name, text):
    """Gemini TTS (free tier) -> 16-bit mono PCM at 24 kHz."""
    import base64

    import requests

    model = os.getenv("GEMINI_TTS_MODEL", "gemini-2.5-flash-preview-tts")
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model
    body = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": name}}},
        },
    }
    try:
        res = requests.post(url, json=body, timeout=60, headers={"x-goog-api-key": os.getenv("GEMINI_API_KEY", "")})
    except requests.RequestException as e:
        raise TtsError("gemini synthesis failed: " + str(e)[:200], status=502) from e
    if res.status_code != 200:
        raise TtsError("gemini synthesis failed: HTTP %d" % res.status_code, status=502)
    try:
        part = res.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
        return base64.b64decode(part["data"]), 24000
    except (KeyError, IndexError, ValueError) as e:
        raise TtsError("gemini returned no audio", status=502) from e


class _Kokoro:
    """Kokoro pipeline (pt-BR), loaded on first use and released when idle."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pipeline = None
        self._last_used = 0.0

    def synthesize(self, name, text, speed, pause):
        with self._lock:
            if self._pipeline is None:
                from kokoro import KPipeline  # heavy import: only when needed

                self._pipeline = KPipeline(lang_code="p")  # p = Brazilian Portuguese
            pcm = bytearray()
            rate = 24000
            for i, (_, _, audio) in enumerate(self._pipeline(text, voice=name, speed=speed)):
                if i > 0 and pause > 0:
                    pcm.extend(b"\0\0" * int(rate * pause))
                pcm.extend(_float_to_int16(audio))
            self._last_used = time.time()
            return bytes(pcm), rate

    def release_idle(self, idle_seconds):
        with self._lock:
            if self._pipeline is not None and time.time() - self._last_used > idle_seconds:
                self._pipeline = None
                gc.collect()


def _float_to_int16(audio):
    values = audio.detach().cpu().numpy() if hasattr(audio, "detach") else audio
    import numpy

    return (numpy.clip(numpy.asarray(values, dtype="float32"), -1.0, 1.0) * 32767).astype("<i2").tobytes()


KOKORO = _Kokoro()


def speak(text, voice=None, speed=1.0, pause=0.3, engine=None):
    """Returns (ogg_bytes, voice_id)."""
    text = clean_text(text)
    voice_id = resolve_voice(voice, engine)
    speed = clamp(speed, SPEED_MIN, SPEED_MAX, 1.0)
    pause = clamp(pause, PAUSE_MIN, PAUSE_MAX, 0.3)
    voice_engine = engine_of(voice_id)
    name = voice_id.split(":", 1)[1] if voice_engine != "piper" else voice_id
    if voice_engine == "edge":
        return encode_ogg_opus(_edge_synthesize(name, text, speed), ["-f", "mp3"]), voice_id
    if voice_engine == "gemini":
        pcm, rate = _gemini_synthesize(name, text)
        return encode_ogg_opus(pcm, ["-f", "s16le", "-ar", str(rate), "-ac", "1"], atempo_filter(speed)), voice_id
    if voice_engine == "kokoro":
        pcm, rate = KOKORO.synthesize(name, text, speed, pause)
        return to_ogg_opus(pcm, rate), voice_id
    pcm, rate = VOICES.synthesize(voice_id, text, speed, pause)
    return to_ogg_opus(pcm, rate), voice_id


def start_idle_release(idle_seconds):
    def loop():
        while True:
            time.sleep(30)
            VOICES.release_idle(idle_seconds)
            KOKORO.release_idle(idle_seconds)

    threading.Thread(target=loop, name="tts-idle-release", daemon=True).start()
