"""python -m unittest discover -s tests  (needs the requirements + httpx for TestClient)."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
os.environ["WHISPER_TOKEN"] = "test-token"

import tts  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402


def install_voice(folder, voice_id, language="pt_BR"):
    open(os.path.join(folder, voice_id + ".onnx"), "wb").close()
    with open(os.path.join(folder, voice_id + ".onnx.json"), "w", encoding="utf-8") as f:
        json.dump({"language": {"code": language}, "audio": {"quality": "medium"}}, f)


class TtsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        os.environ["TTS_VOICES_DIR"] = self.dir.name
        os.environ["TTS_ENGINES"] = "piper"
        install_voice(self.dir.name, "pt_BR-faber-medium")
        install_voice(self.dir.name, "pt_BR-cadu-medium")
        api.WHISPER_TOKEN = "test-token"
        self.client = TestClient(api.app)
        self.headers = {"X-Whisper-Token": "test-token"}

    def tearDown(self):
        self.dir.cleanup()
        os.environ.pop("TTS_VOICES_DIR", None)
        os.environ.pop("TTS_ENGINES", None)

    def test_lists_installed_voices_only(self):
        open(os.path.join(self.dir.name, "broken.onnx"), "wb").close()  # no config: ignored
        res = self.client.get("/voices", headers=self.headers)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual([v["id"] for v in body["voices"]], ["pt_BR-cadu-medium", "pt_BR-faber-medium"])
        self.assertEqual(body["default"], "pt_BR-faber-medium")
        self.assertEqual(body["voices"][1]["label"], "Faber (masculina, pt-BR)")

    def test_token_required(self):
        self.assertEqual(self.client.get("/voices").status_code, 401)
        self.assertEqual(self.client.post("/speak", json={"text": "oi"}).status_code, 401)

    def test_speak_returns_ogg_with_clamped_settings(self):
        with mock.patch.object(tts.VOICES, "synthesize", return_value=(b"\0\0", 22050)) as synth, \
                mock.patch.object(tts, "to_ogg_opus", return_value=b"OggS-audio"):
            res = self.client.post("/speak", headers=self.headers, json={
                "text": "**Olá!** Veja [o pedido](https://x.com/p/1).", "voice": "pt_BR-cadu-medium", "speed": 9, "pause": -1,
            })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["content-type"], "audio/ogg")
        self.assertEqual(res.headers["x-voice"], "pt_BR-cadu-medium")
        self.assertEqual(res.content, b"OggS-audio")
        synth.assert_called_once_with("pt_BR-cadu-medium", "Olá! Veja o pedido.", tts.SPEED_MAX, tts.PAUSE_MIN)

    def test_unknown_voice_falls_back_to_default(self):
        self.assertEqual(tts.resolve_voice("../../etc/passwd"), "pt_BR-faber-medium")
        self.assertEqual(tts.resolve_voice(""), "pt_BR-faber-medium")

    def test_empty_text_is_rejected(self):
        res = self.client.post("/speak", headers=self.headers, json={"text": "  ** "})
        self.assertEqual(res.status_code, 400)

    def test_no_voice_installed(self):
        for name in os.listdir(self.dir.name):
            os.remove(os.path.join(self.dir.name, name))
        res = self.client.post("/speak", headers=self.headers, json={"text": "oi"})
        self.assertEqual(res.status_code, 503)

    def test_long_text_is_cut_on_a_word(self):
        with mock.patch.dict(os.environ, {"TTS_MAX_CHARS": "12"}):
            self.assertEqual(tts.clean_text("palavra outra terceira"), "palavra")


class PauseTest(unittest.TestCase):
    def test_silence_between_sentences(self):
        class Chunk:
            sample_rate = 10
            audio_int16_bytes = b"\1\1"

        class Voice:
            def synthesize(self, text, syn_config=None):
                return [Chunk(), Chunk()]

        voices = tts._Voices()
        voices._loaded["v"] = Voice()
        pcm, rate = voices.synthesize("v", "Uma. Duas.", 1.0, 0.5)
        self.assertEqual(rate, 10)
        self.assertEqual(pcm, b"\1\1" + b"\0\0" * 5 + b"\1\1")


class RealSynthesisTest(unittest.TestCase):
    """Runs only when a real voice and ffmpeg are available (TTS_TEST_VOICES_DIR)."""

    @unittest.skipUnless(os.getenv("TTS_TEST_VOICES_DIR"), "no real voice")
    def test_real_voice(self):
        with mock.patch.dict(os.environ, {"TTS_VOICES_DIR": os.environ["TTS_TEST_VOICES_DIR"]}):
            audio, voice = tts.speak("Olá, tudo bem?", "", 1.1, 0.2)
        self.assertTrue(audio.startswith(b"OggS"))
        self.assertTrue(voice)


if __name__ == "__main__":
    unittest.main()


class MultiEngineTest(unittest.TestCase):
    """api-whisper#22: more engines, female pt-BR voices, engine chosen by voice id."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        os.environ["TTS_VOICES_DIR"] = self.dir.name
        os.environ["TTS_ENGINES"] = "piper,edge,kokoro,gemini"
        install_voice(self.dir.name, "pt_BR-faber-medium")
        api.WHISPER_TOKEN = "test-token"
        self.client = TestClient(api.app)
        self.headers = {"X-Whisper-Token": "test-token"}
        # Pretend every optional engine is installed/configured.
        self.patch = mock.patch.object(tts, "_module_available", return_value=True)
        self.patch.start()
        self.env = mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k"})
        self.env.start()

    def tearDown(self):
        self.patch.stop()
        self.env.stop()
        self.dir.cleanup()
        os.environ.pop("TTS_VOICES_DIR", None)
        os.environ.pop("TTS_ENGINES", None)

    def test_voices_list_every_engine_with_gender_and_language(self):
        body = self.client.get("/voices", headers=self.headers).json()
        self.assertEqual(body["engines"], ["edge", "gemini", "kokoro", "piper"])
        by_id = {v["id"]: v for v in body["voices"]}
        self.assertEqual(by_id["pt_BR-faber-medium"]["engine"], "piper")
        self.assertEqual(by_id["pt_BR-faber-medium"]["gender"], "male")
        for engine in ("edge", "kokoro", "gemini"):
            female = [v for v in body["voices"] if v["engine"] == engine and v["gender"] == "female"]
            self.assertTrue(female, engine + " must offer a female voice")
            self.assertTrue(all(v["language"] == "pt-BR" for v in female))
        self.assertEqual(body["default"], "pt_BR-faber-medium")

    def test_unavailable_engines_are_hidden(self):
        with mock.patch.dict(os.environ, {"TTS_ENGINES": "piper,edge", "GEMINI_API_KEY": ""}):
            engines = {v["engine"] for v in tts.list_voices()}
        self.assertEqual(engines, {"piper", "edge"})
        with mock.patch.object(tts, "_module_available", return_value=False), \
                mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            self.assertEqual({v["engine"] for v in tts.list_voices()}, {"piper"})

    def test_edge_voice_encodes_mp3_to_ogg(self):
        with mock.patch.object(tts, "_edge_synthesize", return_value=b"ID3-mp3") as synth, \
                mock.patch.object(tts, "encode_ogg_opus", return_value=b"OggS-edge") as enc:
            res = self.client.post("/speak", headers=self.headers, json={
                "text": "Olá", "voice": "edge:pt-BR-FranciscaNeural", "speed": 1.5,
            })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, b"OggS-edge")
        self.assertEqual(res.headers["x-voice"], "edge:pt-BR-FranciscaNeural")
        self.assertEqual(res.headers["x-engine"], "edge")
        synth.assert_called_once_with("pt-BR-FranciscaNeural", "Olá", 1.5)
        enc.assert_called_once_with(b"ID3-mp3", ["-f", "mp3"])

    def test_gemini_voice_uses_pcm_and_atempo_for_speed(self):
        with mock.patch.object(tts, "_gemini_synthesize", return_value=(b"\0\0", 24000)), \
                mock.patch.object(tts, "encode_ogg_opus", return_value=b"OggS") as enc:
            audio, voice = tts.speak("Oi", "gemini:Kore", speed=1.25)
        self.assertEqual((audio, voice), (b"OggS", "gemini:Kore"))
        enc.assert_called_once_with(b"\0\0", ["-f", "s16le", "-ar", "24000", "-ac", "1"], ["-filter:a", "atempo=1.250"])

    def test_kokoro_voice(self):
        with mock.patch.object(tts.KOKORO, "synthesize", return_value=(b"\0\0", 24000)) as synth, \
                mock.patch.object(tts, "to_ogg_opus", return_value=b"OggS") as enc:
            audio, voice = tts.speak("Oi", "kokoro:pf_dora", speed=1.0, pause=0.5)
        self.assertEqual(voice, "kokoro:pf_dora")
        synth.assert_called_once_with("pf_dora", "Oi", 1.0, 0.5)
        enc.assert_called_once_with(b"\0\0", 24000)

    def test_engine_hint_picks_its_first_voice(self):
        self.assertEqual(tts.resolve_voice("", "kokoro"), "kokoro:pf_dora")
        self.assertEqual(tts.resolve_voice("edge:nope", "edge"), "edge:pt-BR-FranciscaNeural")
        self.assertEqual(tts.resolve_voice("gemini:../x"), "pt_BR-faber-medium")

    def test_piper_still_works(self):
        with mock.patch.object(tts.VOICES, "synthesize", return_value=(b"\0\0", 22050)) as synth, \
                mock.patch.object(tts, "to_ogg_opus", return_value=b"OggS"):
            audio, voice = tts.speak("Oi", "pt_BR-faber-medium")
        self.assertEqual(voice, "pt_BR-faber-medium")
        synth.assert_called_once()

    def test_engine_failure_is_a_gateway_error(self):
        def boom(*_):
            raise tts.TtsError("edge synthesis failed: offline", status=502)

        with mock.patch.object(tts, "_edge_synthesize", side_effect=boom):
            res = self.client.post("/speak", headers=self.headers, json={"text": "oi", "voice": "edge:pt-BR-AntonioNeural"})
        self.assertEqual(res.status_code, 502)

    def test_atempo_filter(self):
        self.assertEqual(tts.atempo_filter(1.0), [])
        self.assertEqual(tts.atempo_filter(0.5), ["-filter:a", "atempo=0.500"])
