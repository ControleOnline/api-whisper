"""Receives audio files to transcribe (queued on disk, processed by worker.py) and speaks text (TTS).

POST /transcrip  (multipart: domain, id, audio) — header X-Whisper-Token required.
POST /speak      (JSON: text, voice, engine, speed, pause) -> audio/ogg (Opus) — header X-Whisper-Token required.
GET  /voices     voices of every available engine (engine, gender, language) — header X-Whisper-Token required.
"""
import hmac
import json
import os
import re
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastapi import FastAPI, Form, Header, HTTPException, UploadFile
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

import tts

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
AUDIO_IN = os.path.join(BASE_DIR, "var/audio")
META = os.path.join(BASE_DIR, "var/meta")

load_dotenv(os.path.join(BASE_DIR, ".env"))

WHISPER_TOKEN = os.getenv("WHISPER_TOKEN", "")
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "25"))
# One instance serves dev, staging and production: each request may say where to deliver the text,
# but only to these hosts (comma separated).
CALLBACK_HOSTS = {h.strip().lower() for h in os.getenv("CALLBACK_HOSTS", "").split(",") if h.strip()}
# Callbacks come back through the webhook host (api-whisper#33): always accepted.
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_BASE_URL") or "https://webhook.controleonline.com"
CALLBACK_HOSTS.add((urlparse(WEBHOOK_BASE_URL).hostname or "").lower())
CALLBACK_HOSTS.discard("")
# Names become paths: only safe characters (no "/", "..", etc.).
DOMAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,190}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EXTENSIONS = {".webm", ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".mp4", ".aac", ".wav", ".amr", ".3gp"}

app = FastAPI(title="Controle Online Transcription API")
tts.start_idle_release(int(os.getenv("TTS_IDLE_UNLOAD", "300")))


def require_token(token: str):
    if not WHISPER_TOKEN or not hmac.compare_digest(token, WHISPER_TOKEN):
        raise HTTPException(status_code=401, detail="invalid token")


class SpeakRequest(BaseModel):
    text: str = Field(max_length=20000)
    voice: str = ""
    # Optional: piper, edge, kokoro or gemini. Used when the voice is missing or not available.
    engine: str = ""
    speed: float = 1.0
    pause: float = 0.3


@app.get("/")
def root():
    return RedirectResponse(url="/docs")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/transcrip")
async def transcrip(
    domain: str = Form(...),
    id: str = Form(...),
    audio: UploadFile = Form(...),
    callback_url: str = Form(default=""),
    x_whisper_token: str = Header(default=""),
):
    require_token(x_whisper_token)
    if not DOMAIN_RE.match(domain) or ".." in domain or not ID_RE.match(id):
        raise HTTPException(status_code=400, detail="invalid domain or id")

    if callback_url:
        parsed = urlparse(callback_url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() not in CALLBACK_HOSTS:
            raise HTTPException(status_code=400, detail="callback host not allowed")

    ext = os.path.splitext(audio.filename or "")[1].lower()
    if ext not in EXTENSIONS:
        raise HTTPException(status_code=415, detail="unsupported audio type")

    content = await audio.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
    if len(content) > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail="audio too large")

    os.makedirs(META, exist_ok=True)
    with open(os.path.join(META, f"{id}.json"), "w", encoding="utf-8") as f:
        json.dump({"callback": callback_url}, f)

    target_dir = os.path.join(AUDIO_IN, domain)
    os.makedirs(target_dir, exist_ok=True)
    file_path = os.path.join(target_dir, f"{id}{ext}")
    # Written under a temporary name and renamed: the worker never reads a half-written file.
    with open(file_path + ".part", "wb") as f:
        f.write(content)
    os.replace(file_path + ".part", file_path)

    return {"status": "queued", "id": id, "domain": domain}


@app.get("/voices")
def voices(x_whisper_token: str = Header(default="")):
    require_token(x_whisper_token)
    installed = tts.list_voices()
    ids = [v["id"] for v in installed]
    default = tts.default_voice() if tts.default_voice() in ids else (ids[0] if ids else None)
    return {
        "voices": installed,
        "engines": sorted({v["engine"] for v in installed}),
        "default": default,
        "speed": {"min": tts.SPEED_MIN, "max": tts.SPEED_MAX, "default": 1.0},
        "pause": {"min": tts.PAUSE_MIN, "max": tts.PAUSE_MAX, "default": 0.3},
    }


# Plain def: FastAPI runs it in a worker thread, the synthesis does not block the event loop.
@app.post("/speak")
def speak(request: SpeakRequest, x_whisper_token: str = Header(default="")):
    require_token(x_whisper_token)
    try:
        audio, voice = tts.speak(request.text, request.voice, request.speed, request.pause, request.engine or None)
    except tts.TtsError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e
    return Response(content=audio, media_type="audio/ogg", headers={"X-Voice": voice, "X-Engine": tts.engine_of(voice)})
