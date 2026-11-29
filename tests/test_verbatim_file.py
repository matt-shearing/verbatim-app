"""Regression tests for [F-003] and [F-004] in bin/verbatim-file."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from verbatim import core

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "bin" / "verbatim-file"


def _load_verbatim_file():
    loader = importlib.machinery.SourceFileLoader("verbatim_file_mod", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _start_mock_server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


class TestVerbatimFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vf = _load_verbatim_file()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_f003_log_line_preserves_speech_and_strips_real_logs(self):
        """[F-003] Transcript utterances beginning with 'Processing...' etc. must
        never be stripped, while actual VoxType status lines are stripped."""
        real_speech = [
            "Processing the Q4 numbers took us three weeks longer than expected.",
            "Processing payments across regions is our biggest bottleneck.",
            "Audio format was slightly off on the demo slide.",
            "Loading audio from the server takes forever for remote users.",
            "Processing with the engineering team yesterday was productive.",
        ]
        for line in real_speech:
            self.assertIsNone(
                self.vf.LOG_LINE.match(line),
                f"LOG_LINE falsely matched speech: {line!r}",
            )

        real_logs = [
            "Loading audio: /tmp/chunk-0000.wav",
            "Loading audio from /tmp/chunk-0000.wav",
            "Audio format: 16000 Hz, 1 channel",
            "Processing...",
            "Processing: chunk-0000.wav",
            "Processing 120.0s of audio...",
            "Processing with parakeet...",
            "VAD: disabled",
            "2026-11-29T12:00:00.123Z INFO voxtype: done",
        ]
        for line in real_logs:
            self.assertIsNotNone(
                self.vf.LOG_LINE.match(line),
                f"LOG_LINE missed real log line: {line!r}",
            )

    def test_f003_cache_dir_key_distinguishes_files_and_modifications(self):
        """[F-003] Resume cache must include extension, size, mtime, and content hash."""
        wav = self.root / "meeting.wav"
        opus = self.root / "meeting.opus"
        wav.write_bytes(b"RIFF" + b"a" * 100)
        opus.write_bytes(b"OggS" + b"b" * 100)

        c_wav1 = self.vf.cache_dir_for(wav)
        c_wav2 = self.vf.cache_dir_for(wav)
        c_opus = self.vf.cache_dir_for(opus)
        self.assertEqual(c_wav1, c_wav2, "identical file must resume same cache dir")
        self.assertNotEqual(c_wav1, c_opus, "different extensions must not collide")

        # Overwriting meeting.wav with new audio must invalidate the cache key.
        wav.write_bytes(b"RIFF" + b"c" * 200)
        c_wav_new = self.vf.cache_dir_for(wav)
        self.assertNotEqual(c_wav1, c_wav_new)

    def test_f003_atomic_write_and_safe_title(self):
        """[F-003] Atomic writes leave no .tmp file and safe_title removes slashes."""
        target = self.root / "chunk-0000.txt"
        self.vf._atomic_write_text(target, "Hello world")
        self.assertEqual(target.read_text(encoding="utf-8"), "Hello world")
        self.assertEqual(list(self.root.glob("*.tmp")), [])

        sanitized = self.vf.safe_title('Q3/Q4: Board "Review"?')
        self.assertNotIn("/", sanitized)
        self.assertNotIn(":", sanitized)
        self.assertNotIn('"', sanitized)
        self.assertNotIn("?", sanitized)
        self.assertEqual(self.vf.safe_title(".."), "In-person meeting")

    def test_f003_transcribe_chunk_no_sleep_after_final_attempt(self):
        """[F-003] Failed retry loop must not sleep after the final attempt."""
        wav = self.root / "chunk-0000.wav"
        wav.write_bytes(b"RIFF")
        fake_res = mock.Mock(returncode=1, stdout="", stderr="gpu reset")
        with mock.patch.object(self.vf.subprocess, "run", return_value=fake_res), \
             mock.patch.object(self.vf.time, "sleep") as sleep_mock:
            with self.assertRaises(RuntimeError):
                self.vf.transcribe_chunk(wav, attempts=3)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_f004_summarise_injects_glossary_recorder_and_rejects_unclosed_think(self):
        """[F-004] summarise() must inject glossary/recorder via core.meeting_context_notes(),
        work with Ollama /api/chat (with model + think=False), and reject unclosed <think>."""
        captured = []
        mode = {"reply": "## TL;DR\nSummary text."}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                captured.append((self.path, json.loads(self.rfile.read(n))))
                body = json.dumps({
                    "message": {"content": mode["reply"]},
                    "done_reason": "stop",
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cfg = self.root / "config.json"
        glossary = self.root / "glossary.md"
        cfg.write_text(json.dumps({"recorder": "Jordan"}), encoding="utf-8")
        glossary.write_text("- Hyperion\n", encoding="utf-8")

        srv, url = _start_mock_server(H)
        try:
            with mock.patch.object(core, "CONFIG_FILE", cfg), \
                 mock.patch.object(core, "GLOSSARY_FILE", glossary), \
                 mock.patch.dict(os.environ, {
                     "VERBATIM_LOCAL_URL": url,
                     "VERBATIM_LOCAL_MODEL": "qwen3.6:27b",
                 }), \
                 mock.patch.object(self.vf, "LLM_URL", ""):
                os.environ.pop("VERBATIM_FILE_LLM_URL", None)
                out = self.vf.summarise("[00:00:00] Discussed Hyperion.", "Title: Sync")
                self.assertEqual(out, "## TL;DR\nSummary text.")
                self.assertEqual(captured[0][0], "/api/chat")
                self.assertEqual(captured[0][1]["model"], "qwen3.6:27b")
                self.assertIs(captured[0][1]["think"], False)
                self.assertEqual(captured[0][1]["messages"][0]["role"], "system")
                self.assertIn("Jordan", captured[0][1]["messages"][0]["content"])
                self.assertIn("Hyperion", captured[0][1]["messages"][0]["content"])

                # Unclosed <think> must raise instead of leaking reasoning.
                mode["reply"] = "<think>infinite musing"
                with self.assertRaises(core.VerbatimError):
                    self.vf.summarise("[00:00:00] Discussed Hyperion.", "Title: Sync")

                # Empty summary after stripping <think> must raise, never silently write empty.
                mode["reply"] = "<think>only thought</think>   "
                with self.assertRaises(core.VerbatimError):
                    self.vf.summarise("[00:00:00] Discussed Hyperion.", "Title: Sync")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
