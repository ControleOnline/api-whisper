
# Whisper Worker + API

Pipeline assíncrono de transcrição de áudio utilizando Whisper ([whisper.cpp](https://github.com/ggml-org/whisper.cpp), em C/C++) e síntese de voz (texto → áudio) com Piper, para a IA responder por áudio.

---

## Índice

- [Sobre o Projeto](#sobre-o-projeto)
- [Estrutura do Projeto](#estrutura-do-projeto)
- [Instalação](#instalação)
- [Configuração](#configuração)
- [Como Usar](#como-usar)
- [Fluxo de Funcionamento](#fluxo-de-funcionamento)
- [Contato para Desenvolvedores](#contato-para-desenvolvedores)
- [Contribuidores](#contribuidores)

---

## Sobre o Projeto

Este projeto implementa um pipeline assíncrono para transcrição de áudios usando o modelo Whisper. Ele recebe arquivos de áudio, processa a transcrição e envia o resultado para uma API principal.

---

## Estrutura do Projeto

```
python/
  api.py           # API: recebe áudios (/transcrip) e fala textos (/speak, /voices)
  tts.py           # Síntese de voz local (Piper) + conversão para OGG/Opus
  worker.py        # Worker: fila + callback; transcreve chamando bin/whisper-cli (whisper.cpp)
bin/whisper-cli    # whisper.cpp (deploy/install-whisper-cpp.sh; build no workflow whisper-cpp-build)
var/models/        # modelo ggml (ggml-base.bin)
tests/             # python -m unittest discover -s tests
var/
  voices/{voz}.onnx(.json)  # Vozes Piper (deploy/download-voices.sh)
  audio/{domain}/{id}.ext   # Áudios recebidos
  transcripted/{id}.json    # Transcrições geradas
.env                # Variáveis de ambiente
requirements.txt    # Dependências Python
deploy/             # systemd + nginx (w.controleonline.com)
start.sh            # Script de inicialização
```

---

## Instalação

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt   # sem torch: a transcrição é whisper.cpp
sudo apt-get install -y ffmpeg
cp .env.sample .env && chmod 600 .env   # edite os segredos
deploy/download-voices.sh                # vozes pt-BR do Piper em var/voices
gh run download <run-id> -R ControleOnline/api-whisper -D /tmp/wcpp   # artefato do workflow "Build whisper.cpp"
deploy/install-whisper-cpp.sh /tmp/wcpp/whisper-cli-*-linux-x64       # bin/whisper-cli + var/models/ggml-base.bin
```

### Transcrição em C (whisper.cpp) — api-whisper#26

- O servidor de produção não tem compilador: o binário estático `whisper-cli` (só depende da glibc) é gerado pelo workflow `.github/workflows/whisper-cpp-build.yml` no Ubuntu 24.04, com a versão fixada em `deploy/whisper-cpp.version`.
- Para atualizar o whisper.cpp: mude `deploy/whisper-cpp.version`, deixe o workflow gerar o artefato e rode `deploy/install-whisper-cpp.sh` com ele.
- O worker converte o áudio para WAV 16 kHz mono (ffmpeg) e roda um `whisper-cli` por arquivo: o modelo só fica na memória durante a transcrição (~250 MB com `base`, contra ~700 MB do Python/torch).
- Sem binário ou modelo, o worker deixa os áudios na fila (não devolve texto vazio) e registra o erro no journal.

### Produção (w.controleonline.com)

- Usuário próprio `whisper` (home `/home/whisper`, `chmod 700`); código em `/home/whisper/api-whisper`, link em `/var/www/api-whisper`.
- `deploy/whisper-api.service` e `deploy/whisper-worker.service` → `/etc/systemd/system/` (rodam só como `whisper`, com limite de memória/CPU).
- `deploy/w.controleonline.com.conf` → nginx (proxy para `127.0.0.1:8090`) + `certbot --nginx -d w.controleonline.com`.

---

## Configuração

Veja `.env.sample`:

| Variável | Uso |
|---|---|
| `WHISPER_TOKEN` | segredo exigido no header `X-Whisper-Token` do `POST /transcrip` |
| `API_ENDPOINT` | endpoint que recebe `{id, domain, text}` quando o pedido não traz `callback_url` — padrão `{WEBHOOK_BASE_URL}/webhook/transcription` |
| `WEBHOOK_BASE_URL` | host dos webhooks, sempre aceito em `callback_url` — padrão `https://webhook.controleonline.com` |
| `API_TOKEN` | segredo enviado no header `X-Whisper-Token` do callback |
| `WHISPER_MODEL` | modelo (`tiny`, `base`, `small`…) — padrão `base`; arquivo `var/models/ggml-<modelo>.bin` |
| `WHISPER_THREADS` | threads do whisper.cpp — padrão `2` |
| `WHISPER_BEAM_SIZE` | `1` = greedy (padrão, igual ao openai-whisper); `5` = beam search (mais CPU) |
| `WHISPER_CPP_BIN` / `WHISPER_MODEL_PATH` | caminhos alternativos do binário e do modelo |
| `WHISPER_TIMEOUT` | limite em segundos por transcrição — padrão `900` |
| `MAX_UPLOAD_MB` | tamanho máximo do áudio |
| `TTS_VOICES_DIR` | pasta das vozes Piper — padrão `var/voices` |
| `TTS_DEFAULT_VOICE` | voz usada quando a pedida não existe — padrão `pt_BR-faber-medium` |
| `TTS_MAX_CHARS` | tamanho máximo do texto falado (corta na última palavra) |
| `TTS_IDLE_UNLOAD` | segundos ociosos até liberar a voz da memória |
| `TTS_ENGINES` | motores de voz permitidos, separados por vírgula — padrão `piper,edge,kokoro,gemini` |
| `GEMINI_API_KEY` | chave do Gemini (plano gratuito) para as vozes `gemini:*`; sem ela o motor não aparece |
| `GEMINI_TTS_MODEL` | modelo de TTS do Gemini — padrão `gemini-2.5-flash-preview-tts` |
| `CALLBACK_HOSTS` | hosts aceitos em `callback_url` (uma instância atende dev, staging e produção) |

---

## Como Usar

```bash
./start.sh   # desenvolvimento; em produção use os serviços systemd
```

**POST** `/transcrip` (multipart) — header `X-Whisper-Token` obrigatório.

- `domain`: domínio do app (letras, números, `.`, `:`, `-`)
- `id`: identificador (letras, números, `_`, `-`)
- `callback_url` (opcional): para onde enviar o texto; só hosts de `CALLBACK_HOSTS`, https
- `audio`: arquivo (`webm`, `ogg`, `opus`, `mp3`, `m4a`, `mp4`, `aac`, `wav`, `amr`, `3gp`)

**POST** `/speak` (JSON) — header `X-Whisper-Token` obrigatório. Devolve `audio/ogg` (Opus, mono: o WhatsApp toca como mensagem de voz) e o header `X-Voice` com a voz usada.

- `text`: texto a falar (markdown e links são limpos)
- `voice`: id da voz (de `/voices`); voz desconhecida usa a padrão
- `speed`: velocidade, de `0.5` a `2.0` (padrão `1.0`)
- `pause`: pausa entre frases em segundos, de `0` a `2` (padrão `0.3`)

**GET** `/voices` — header `X-Whisper-Token` obrigatório → `{voices: [{id, label, language, quality}], default, speed, pause}`.

Engine: [Piper](https://github.com/OHF-Voice/piper1-gpl) (open-source, roda local em CPU). Vozes pt-BR: faber, cadu, jeff e edresson. Outra voz Piper entra só copiando `{id}.onnx` + `{id}.onnx.json` para `var/voices` (ou `deploy/download-voices.sh <id>`). A personalidade e a cadência descritas no admin entram no texto da resposta (prompt da IA); aqui ficam a voz, a velocidade e as pausas.

**GET** `/health` → `{"status": "ok"}`

---

## Fluxo de Funcionamento

1. A API valida o token e grava o áudio em `var/audio/{domain}/{id}.{ext}` (gravação atômica).
2. O worker converte o áudio (ffmpeg) e transcreve com o whisper.cpp; o modelo só existe enquanto o `whisper-cli` roda.
3. O resultado vai para `var/transcripted/{id}.json`.
4. O JSON é enviado para `API_ENDPOINT` com `X-Whisper-Token` e `App-Domain`; se falhar, é reenviado depois.
5. Em caso de sucesso, o áudio e o JSON são removidos.

---

## Contato para Desenvolvedores

<a href="https://chat.whatsapp.com/EjMN2VQ8jnf2J02FYtzitq" target="_blank">
  <img src="https://static.whatsapp.net/rsrc.php/yZ/r/JvsnINJ2CZv.svg" width="32" /> Grupo WhatsApp
</a>

---

## Contribuidores

<a href="https://github.com/ControleOnline/api-whisper/graphs/contributors" target="_blank">
  <img src="https://contrib.rocks/image?repo=ControleOnline/api-whisper" />
</a>


## Motores de voz (TTS)

`GET /voices` lista as vozes de todos os motores disponíveis, com `engine`, `gender` e `language`. `POST /speak` aceita `voice` (id da lista) e, opcionalmente, `engine`. Se a voz não existir, usa a primeira voz desse motor. A saída é sempre OGG/Opus mono, como nota de voz do WhatsApp.

| Motor | Ids | Onde roda | Vozes pt-BR |
|---|---|---|---|
| Piper | nome do arquivo (`pt_BR-faber-medium`) | local, CPU | masculinas |
| Edge | `edge:pt-BR-FranciscaNeural` | online, sem chave | femininas e masculina |
| Kokoro | `kokoro:pf_dora` | local, CPU (~330 MB enquanto carregado; opcional, precisa de torch — fora do servidor de produção) | feminina e masculinas |
| Gemini | `gemini:Kore` | online, plano gratuito (`GEMINI_API_KEY`) | femininas e masculinas (multilíngues) |

Os motores locais só carregam no primeiro uso e saem da memória depois de `TTS_IDLE_UNLOAD` segundos ociosos. O XTTS-v2 ficou de fora: ele precisa de cerca de 2 GB de RAM, acima do que o servidor compartilhado comporta.
