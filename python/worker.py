"""Transcribes queued audio files and posts the text back to the main API.

var/audio/{domain}/{id}.{ext}  ->  var/transcripted/{id}.json  ->  POST API_ENDPOINT

Transcription runs in whisper.cpp (bin/whisper-cli, C/C++), not in Python/torch (api-whisper#26):
each file is converted to 16 kHz mono WAV with ffmpeg and transcribed by a short-lived whisper-cli
process. The model is in memory only while that process runs, so the idle worker stays tiny and
the shared server keeps its memory for the other services. Failed callbacks are retried.
"""
import json
import logging
import os
import subprocess
import tempfile
import time

import requests
from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
AUDIO_IN = os.path.join(BASE_DIR, "var/audio")
TRANSCRIPTED = os.path.join(BASE_DIR, "var/transcripted")
META = os.path.join(BASE_DIR, "var/meta")

load_dotenv(os.path.join(BASE_DIR, ".env"))

WEBHOOK_BASE_URL = os.getenv("WEBHOOK_BASE_URL") or "https://webhook.controleonline.com"
# Used when a request brings no callback_url.
API_ENDPOINT = os.getenv("API_ENDPOINT") or f"{WEBHOOK_BASE_URL.rstrip('/')}/webhook/transcription"
CALLBACK_TOKEN = os.getenv("API_TOKEN", "")
MODEL_NAME = os.getenv("WHISPER_MODEL", "base")
LANGUAGE = os.getenv("WHISPER_LANGUAGE", "pt")
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "2"))
RETRY_SECONDS = int(os.getenv("CALLBACK_RETRY_SECONDS", "60"))
WHISPER_CPP_BIN = os.getenv("WHISPER_CPP_BIN") or os.path.join(BASE_DIR, "bin/whisper-cli")
# ggml model from https://huggingface.co/ggerganov/whisper.cpp (deploy/install-whisper-cpp.sh).
WHISPER_MODEL_PATH = os.getenv("WHISPER_MODEL_PATH") or os.path.join(BASE_DIR, f"var/models/ggml-{MODEL_NAME}.bin")
WHISPER_THREADS = int(os.getenv("WHISPER_THREADS", "2"))
# Greedy decoding (beam 1) is what openai-whisper's transcribe() did by default; whisper-cli
# defaults to beam 5, which costs several times more CPU on this small server.
WHISPER_BEAM_SIZE = int(os.getenv("WHISPER_BEAM_SIZE", "1"))
WHISPER_TIMEOUT = int(os.getenv("WHISPER_TIMEOUT", "900"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("whisper-worker")

_next_try = {}


class EngineMissing(RuntimeError):
    """whisper-cli or the model is not installed: keep the audio queued instead of reporting empty text."""


def engine_ready():
    if not os.access(WHISPER_CPP_BIN, os.X_OK):
        raise EngineMissing(f"whisper-cli not found or not executable: {WHISPER_CPP_BIN}")
    if not os.path.isfile(WHISPER_MODEL_PATH):
        raise EngineMissing(f"whisper model not found: {WHISPER_MODEL_PATH}")


def run_whisper(path):
    """Returns the text of an audio file (any format ffmpeg reads)."""
    engine_ready()
    with tempfile.TemporaryDirectory(prefix="whisper-") as tmp:
        wav = os.path.join(tmp, "audio.wav")
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-i", path, "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav],
            check=True, capture_output=True, timeout=WHISPER_TIMEOUT,
        )
        result = subprocess.run(
            [WHISPER_CPP_BIN, "-m", WHISPER_MODEL_PATH, "-f", wav, "-l", LANGUAGE,
             "-t", str(WHISPER_THREADS), "-bs", str(WHISPER_BEAM_SIZE),
             "-nt", "-np"],
            check=True, capture_output=True, text=True, timeout=WHISPER_TIMEOUT,
        )
    # -nt prints one plain segment per line: join them like openai-whisper's "text".
    return " ".join(line.strip() for line in result.stdout.splitlines() if line.strip())


def pending_audio():
    for root, _, files in os.walk(AUDIO_IN):
        for name in sorted(files):
            if not name.endswith(".part") and not name.startswith("."):
                yield os.path.join(root, name)


def transcribe(path):
    domain = os.path.basename(os.path.dirname(path))
    file_id, _ = os.path.splitext(os.path.basename(path))
    out = os.path.join(TRANSCRIPTED, f"{file_id}.json")
    if os.path.exists(out):
        return
    started = time.time()
    try:
        text = run_whisper(path)
    except EngineMissing:
        raise
    except Exception as error:  # unreadable audio: report empty text, do not loop on it
        detail = getattr(error, "stderr", "") or ""
        log.warning("transcription failed for %s: %s %s", path, error, str(detail)[-300:])
        text = ""
    callback = ""
    meta = os.path.join(META, f"{file_id}.json")
    if os.path.exists(meta):
        with open(meta, encoding="utf-8") as f:
            callback = json.load(f).get("callback", "")
    with open(out + ".part", "w", encoding="utf-8") as f:
        json.dump({"id": file_id, "domain": domain, "text": text, "callback": callback}, f, ensure_ascii=False)
    os.replace(out + ".part", out)
    log.info("transcribed %s/%s (%d chars, %.1fs)", domain, file_id, len(text), time.time() - started)


def deliver(json_path):
    if time.time() < _next_try.get(json_path, 0):
        return
    with open(json_path, encoding="utf-8") as f:
        payload = json.load(f)
    endpoint = payload.pop("callback", "") or API_ENDPOINT
    # The API host's firewall answers 403 to the default "python-requests" User-Agent (app-community#1768).
    headers = {
        "Content-Type": "application/json",
        "X-Whisper-Token": CALLBACK_TOKEN,
        "App-Domain": payload["domain"],
        "User-Agent": "ControleOnline-Whisper/1.0",
    }
    try:
        response = requests.post(endpoint, json=payload, headers=headers, timeout=30)
        ok = 200 <= response.status_code < 300
    except requests.RequestException as error:
        log.warning("callback error for %s: %s", payload["id"], error)
        ok = False
    if not ok:
        _next_try[json_path] = time.time() + RETRY_SECONDS
        return
    for path in pending_audio():
        if os.path.splitext(os.path.basename(path))[0] == payload["id"]:
            os.remove(path)
    os.remove(json_path)
    meta = os.path.join(META, f"{payload['id']}.json")
    if os.path.exists(meta):
        os.remove(meta)
    _next_try.pop(json_path, None)
    log.info("delivered %s", payload["id"])


def main():
    os.makedirs(AUDIO_IN, exist_ok=True)
    os.makedirs(TRANSCRIPTED, exist_ok=True)
    log.info("worker started (whisper.cpp %s, model %s)", WHISPER_CPP_BIN, WHISPER_MODEL_PATH)
    missing_logged = False
    while True:
        try:
            for path in pending_audio():
                transcribe(path)
            missing_logged = False
        except EngineMissing as error:
            if not missing_logged:
                log.error("%s (audio stays queued)", error)
                missing_logged = True
        for name in sorted(os.listdir(TRANSCRIPTED)):
            if name.endswith(".json"):
                deliver(os.path.join(TRANSCRIPTED, name))
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
