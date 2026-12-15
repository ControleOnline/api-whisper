#!/bin/bash
# Installs the whisper.cpp transcription engine used by python/worker.py (api-whisper#26).
#
#   deploy/install-whisper-cpp.sh <dir with whisper-cli + whisper-cli.sha256> [model]
#
# The binary comes from the "Build whisper.cpp (whisper-cli)" workflow artifact
# (gh run download <run-id> -R ControleOnline/api-whisper). The model (default: WHISPER_MODEL or
# "base") is downloaded once into var/models and checked against the Hugging Face sha256.
# Run as the whisper user from anywhere; nothing outside the project folder is touched.
set -euo pipefail
cd "$(dirname "$0")/.."

src=${1:?usage: $0 <dir with whisper-cli> [model]}
model=${2:-${WHISPER_MODEL:-base}}

(cd "$src" && sha256sum -c whisper-cli.sha256)
mkdir -p bin var/models
install -m 0755 "$src/whisper-cli" bin/whisper-cli.new
mv -f bin/whisper-cli.new bin/whisper-cli
[ -f "$src/VERSION" ] && cp "$src/VERSION" bin/whisper-cli.version

target="var/models/ggml-$model.bin"
if [ ! -s "$target" ]; then
  url="https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-$model.bin"
  expected=$(curl -fsSI "$url" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-linked-etag"{gsub(/"/,"",$2); print $2}')
  curl -fsSL --retry 3 -o "$target.part" "$url"
  if [ -n "$expected" ]; then
    echo "$expected  $target.part" | sha256sum -c -
  fi
  mv -f "$target.part" "$target"
fi

bin/whisper-cli --help >/dev/null 2>&1 || bin/whisper-cli -h >/dev/null
echo "whisper.cpp $(cat bin/whisper-cli.version 2>/dev/null || echo '?') + $target installed"
