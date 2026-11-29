"""Regression tests for [F-001], [F-008], and Bucket 3 LLM invariants."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from verbatim import core


def _start_mock_server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


class TestLocalLlmErrorsAndFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patchers = [
            mock.patch.object(core, "CONFIG_FILE", self.root / "config.json"),
            mock.patch.object(core, "GLOSSARY_FILE", self.root / "glossary.md"),
            mock.patch.object(core, "NOTES_DIR", self.root / "notes"),
            mock.patch.object(core, "CACHE_DIR", self.root / "cache"),
            mock.patch.object(core, "ATTRIB_DIR", self.root / "attrib"),
            mock.patch.object(core, "MEETINGS_DB", self.root / "meetings" / "index.db"),
            mock.patch.object(core, "_VERBATIM_STATE", self.root / "state"),
            mock.patch.dict(os.environ, {}, clear=False),
        ]
        for p in self.patchers:
            p.start()
        for k in ("VERBATIM_LOCAL_URL", "VERBATIM_LOCAL_MODEL",
                  "VERBATIM_LOCAL_CTX_MAX", "OLLAMA_CONTEXT_LENGTH"):
            os.environ.pop(k, None)

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def _seed_meeting(self, mid: str = "aaaaaaaa-1111-2222-3333-444444444444"):
        store = core.MEETINGS_DB.parent / "2026-11-29-1000-standup"
        store.mkdir(parents=True, exist_ok=True)
        transcript = {
            "segments": [
                {"id": 0, "start_ms": 1000, "end_ms": 5000,
                 "text": "Let us review the Q4 roadmap.",
                 "source": "microphone", "speaker_id": "You",
                 "confidence": 1.0, "chunk_id": 0},
            ],
            "total_chunks": 1,
            "engine": "verbatim-offline/parakeet-tdt-0.6b-v3",
            "duration_ms": 60000,
        }
        (store / "transcript.json").write_text(json.dumps(transcript), encoding="utf-8")
        con = core._db_rw()
        try:
            con.execute(
                "insert into meetings(id,title,started_at,ended_at,duration_secs,"
                "status,chunk_count,storage_path,audio_retained,model) "
                "values(?,?,?,?,?,?,?,?,?,?)",
                (mid, "Weekly Standup", 1795860000, 1795860060, 60,
                 "completed", 1, str(store), 1, "verbatim-offline/parakeet"),
            )
            con.commit()
        finally:
            con.close()
        return mid

    def test_f001_ollama_404_missing_model_wraps_as_verbatim_error_and_build_note_saves_transcript(self):
        """[F-001] Missing Ollama model (404) must raise VerbatimError, not raw HTTPError,
        so build_note() still writes the transcript note with an unavailability notice."""
        paths_hit = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                paths_hit.append(self.path)
                body = json.dumps({"error": "model 'missing:latest' not found"}).encode()
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, url = _start_mock_server(H)
        try:
            os.environ["VERBATIM_LOCAL_URL"] = url
            os.environ["VERBATIM_LOCAL_MODEL"] = "missing:latest"
            with self.assertRaises(core.VerbatimError) as ctx:
                core._llm_local("hello")
            self.assertIn("missing:latest", str(ctx.exception))
            self.assertIn("ollama pull", str(ctx.exception))
            # Model-not-found on /api/chat should not wastefully retry /v1/chat/completions.
            self.assertEqual(paths_hit, ["/api/chat"])

            mid = self._seed_meeting()
            note_path, text = core.build_note(mid, engine="local")
            self.assertTrue(note_path.exists())
            self.assertIn("_AI analysis unavailable:", text)
            self.assertIn("missing:latest", text)
            self.assertIn("Let us review the Q4 roadmap.", text)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_f001_ollama_500_string_error_preserved(self):
        """[F-001] Native Ollama {"error": "..."} string payloads (e.g. VRAM OOM)
        must be surfaced verbatim in VerbatimError."""
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.dumps({
                    "error": "model requires more system memory (19.2 GiB) than is available"
                }).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, url = _start_mock_server(H)
        try:
            os.environ["VERBATIM_LOCAL_URL"] = url
            with self.assertRaises(core.VerbatimError) as ctx:
                core._llm_local("hello")
            self.assertIn("19.2 GiB", str(ctx.exception))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_f001_openai_fallback_sends_thinking_off_and_rejects_unclosed_think(self):
        """[F-001] When /api/chat returns 404 (endpoint absent), fallback to
        /v1/chat/completions must send enable_thinking=False and reject unclosed <think>."""
        captured = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                payload = json.loads(self.rfile.read(n))
                captured.append((self.path, payload))
                if self.path == "/api/chat":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"404 page not found")
                    return
                body = json.dumps({
                    "choices": [{
                        "message": {"content": "<think>still reasoning forever..."},
                        "finish_reason": "length",
                    }]
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, url = _start_mock_server(H)
        try:
            os.environ["VERBATIM_LOCAL_URL"] = url
            with self.assertRaises(core.VerbatimError) as ctx:
                core._llm_local("hello")
            self.assertIn("<think>", str(ctx.exception))
            self.assertEqual([p for p, _ in captured], ["/api/chat", "/v1/chat/completions"])
            # Bucket 3 [F-023]: /api/chat keeps think=False
            self.assertIs(captured[0][1]["think"], False)
            # Fallback preserves thinking-off intent
            self.assertEqual(
                captured[1][1].get("chat_template_kwargs"),
                {"enable_thinking": False},
            )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_f001_openai_fallback_404_never_leaks_raw_http_error(self):
        """[F-001] Even if both /api/chat and /v1/chat/completions return 404,
        _llm_local must raise VerbatimError rather than raw urllib.error.HTTPError."""
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"not found")

        srv, url = _start_mock_server(H)
        try:
            os.environ["VERBATIM_LOCAL_URL"] = url
            with self.assertRaises(core.VerbatimError):
                core._llm_local("hello")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_f008_num_ctx_respects_ollama_context_length_and_config_and_warns(self):
        """[F-008] _num_ctx must respect config.json local_ctx_max and
        OLLAMA_CONTEXT_LENGTH (e.g. 24576 on 12 GB GPU node), warn when
        approaching the ceiling, and pin glossary/recorder in the system role."""
        captured = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                captured.append(json.loads(self.rfile.read(n)))
                body = json.dumps({
                    "message": {"content": "## TL;DR\nAll good."},
                    "done_reason": "stop",
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        # Verify OLLAMA_CONTEXT_LENGTH is respected when VERBATIM_LOCAL_CTX_MAX unset.
        os.environ["OLLAMA_CONTEXT_LENGTH"] = "24576"
        self.assertEqual(core._local_ctx_max(), 24576)
        self.assertEqual(core._num_ctx("x" * 200_000), 24576)

        # Verify config.json local_ctx_max overrides OLLAMA_CONTEXT_LENGTH.
        core.write_config(local_ctx_max=32768, recorder="Alex")
        self.assertEqual(core._local_ctx_max(), 32768)

        # Verify VERBATIM_LOCAL_CTX_MAX overrides config.json.
        os.environ["VERBATIM_LOCAL_CTX_MAX"] = "24576"
        self.assertEqual(core._local_ctx_max(), 24576)

        core.GLOSSARY_FILE.write_text("- AcmeCorp\n", encoding="utf-8")
        srv, url = _start_mock_server(H)
        try:
            os.environ["VERBATIM_LOCAL_URL"] = url
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                out = core._llm_local("word " * 15000, system=core.meeting_context_notes())
            self.assertEqual(out, "## TL;DR\nAll good.")
            self.assertIn("approaches or exceeds", stderr.getvalue())
            self.assertEqual(captured[0]["options"]["num_ctx"], 24576)
            self.assertEqual(captured[0]["messages"][0]["role"], "system")
            self.assertIn("AcmeCorp", captured[0]["messages"][0]["content"])
            self.assertIn("Alex", captured[0]["messages"][0]["content"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_f022_no_silent_fallback_to_claude(self):
        """[F-022] Local engine failure must never silently fall back to Claude CLI."""
        os.environ["VERBATIM_LOCAL_URL"] = "http://127.0.0.1:1"
        with mock.patch.object(core, "_llm_claude") as claude_mock:
            with self.assertRaises(core.VerbatimError):
                core.run_llm("hello", engine="local", timeout=1)
            claude_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
