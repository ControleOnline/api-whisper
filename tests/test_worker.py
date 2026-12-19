"""python -m unittest discover -s tests — worker.py with whisper.cpp mocked (api-whisper#26)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))

import worker  # noqa: E402


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        base = self.dir.name
        self.bin = os.path.join(base, "whisper-cli")
        with open(self.bin, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(self.bin, stat.S_IRWXU)
        self.model = os.path.join(base, "ggml-base.bin")
        open(self.model, "wb").close()
        self.patches = [
            mock.patch.object(worker, "WHISPER_CPP_BIN", self.bin),
            mock.patch.object(worker, "WHISPER_MODEL_PATH", self.model),
            mock.patch.object(worker, "AUDIO_IN", os.path.join(base, "audio")),
            mock.patch.object(worker, "TRANSCRIPTED", os.path.join(base, "transcripted")),
            mock.patch.object(worker, "META", os.path.join(base, "meta")),
        ]
        for p in self.patches:
            p.start()
        for d in (worker.TRANSCRIPTED, worker.META, os.path.join(worker.AUDIO_IN, "app.example.com")):
            os.makedirs(d)
        self.audio = os.path.join(worker.AUDIO_IN, "app.example.com", "abc.ogg")
        open(self.audio, "wb").close()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def result(self):
        with open(os.path.join(worker.TRANSCRIPTED, "abc.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_runs_ffmpeg_then_whisper_cli_and_joins_segments(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            out = " Bom dia.\n Tudo bem?\n\n" if cmd[0] == self.bin else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        with mock.patch.object(worker.subprocess, "run", side_effect=fake_run):
            worker.transcribe(self.audio)

        self.assertEqual(calls[0][0], "ffmpeg")
        self.assertIn("16000", calls[0])
        self.assertEqual(calls[1][0], self.bin)
        self.assertIn("-nt", calls[1])
        self.assertEqual(calls[1][calls[1].index("-l") + 1], worker.LANGUAGE)
        self.assertEqual(calls[1][calls[1].index("-m") + 1], self.model)
        self.assertEqual(self.result(), {"id": "abc", "domain": "app.example.com", "text": "Bom dia. Tudo bem?", "callback": ""})

    def test_unreadable_audio_reports_empty_text(self):
        error = subprocess.CalledProcessError(1, ["ffmpeg"], stderr=b"Invalid data")
        with mock.patch.object(worker.subprocess, "run", side_effect=error):
            worker.transcribe(self.audio)
        self.assertEqual(self.result()["text"], "")

    def test_missing_engine_keeps_audio_queued(self):
        os.remove(self.model)
        with mock.patch.object(worker.subprocess, "run") as run:
            with self.assertRaises(worker.EngineMissing):
                worker.transcribe(self.audio)
            run.assert_not_called()
        self.assertFalse(os.path.exists(os.path.join(worker.TRANSCRIPTED, "abc.json")))
        self.assertTrue(os.path.exists(self.audio))


if __name__ == "__main__":
    unittest.main()
