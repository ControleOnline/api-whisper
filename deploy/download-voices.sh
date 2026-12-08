#!/bin/bash
# Downloads the Piper voices used by POST /speak into var/voices (run as the whisper user).
# Any other Piper voice works too: https://huggingface.co/rhasspy/piper-voices
set -e
cd "$(dirname "$0")/.."
mkdir -p var/voices
venv/bin/python -m piper_tts.download_voices --data-dir var/voices \
  ${@:-pt_BR-faber-medium pt_BR-cadu-medium pt_BR-jeff-medium pt_BR-edresson-low}
