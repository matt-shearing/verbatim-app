"""Unit tests for persistent speaker voice-print gallery and /v1 + API-key local LLM support."""
from __future__ import annotations

import io
import json
import math
import os
import stat
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import numpy as np

from verbatim import cli, core, transcribe, voiceprints


def _basis(dim: int, idx: int) -> list[float]:
    v = [0.0] * dim
    v[idx] = 1.0
    return v


def _mix(dim: int, weights: dict[int, float]) -> list[float]:
    v = [0.0] * dim
    for i, w in weights.items():
        v[i] = w
    return voiceprints.l2_normalize(v)


def _start_mock_server(handler_cls):
    srv = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


class TestVoiceprintsModule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vp_path = self.root / "voiceprints.json"
        self.env_patch = mock.patch.dict(
            os.environ, {"VERBATIM_VOICEPRINTS_PATH": str(self.vp_path)}, clear=False
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_enroll_list_forget_permissions_and_cap(self):
        """Enroll stores L2-normalized prototypes with 0600 perms, caps at 8 per channel, and forgets cleanly."""
        dim = 16
        # Enroll 10 prototypes on loopback for Alice — only 8 most recent should remain.
        for k in range(10):
            v = [0.0] * dim
            v[0] = 3.0
            v[1] = 0.05 * k
            entry = voiceprints.enroll_speaker(
                "Alice", v, channel="loopback", duration_s=10.0 + k,
                meeting_id=f"meet-{k}", role="Engineer",
            )
        self.assertTrue(self.vp_path.exists())
        mode = stat.S_IMODE(self.vp_path.stat().st_mode)
        self.assertEqual(mode, 0o600, f"expected 0600 permissions, got {oct(mode)}")

        self.assertEqual(len(entry["prototypes"]), 8)
        self.assertEqual(entry["prototypes"][0]["meeting_id"], "meet-2")
        self.assertEqual(entry["prototypes"][-1]["meeting_id"], "meet-9")

        # Every stored prototype and centroid must be unit-length.
        for p in entry["prototypes"]:
            norm = math.sqrt(sum(x * x for x in p["vec"]))
            self.assertAlmostEqual(norm, 1.0, places=6)
        cnorm = math.sqrt(sum(x * x for x in entry["centroids"]["loopback"]))
        self.assertAlmostEqual(cnorm, 1.0, places=6)

        # Enrolling on mic keeps mic prototypes independently up to 8.
        entry2 = voiceprints.enroll_speaker(
            "Alice", _basis(dim, 2), channel="mic", duration_s=15.0, meeting_id="meet-mic"
        )
        self.assertEqual(len(entry2["prototypes"]), 9)
        self.assertIn("mic", entry2["centroids"])
        self.assertIn("loopback", entry2["centroids"])

        rows = voiceprints.list_speakers()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Alice")
        self.assertEqual(rows[0]["role"], "Engineer")
        self.assertEqual(rows[0]["prototype_count"], 9)
        self.assertEqual(rows[0]["channels"], ["loopback", "mic"])

        self.assertTrue(voiceprints.forget_speaker("alice"))
        self.assertFalse(voiceprints.forget_speaker("alice"))
        self.assertEqual(voiceprints.list_speakers(), [])

    def test_match_clusters_bands_margin_guard_and_unknown_rejection(self):
        """Verify auto (>=0.42 + margin>=0.08), margin-guarded suggest, mid-band suggest, and unknown (<0.30)."""
        dim = 16
        voiceprints.enroll_speaker("Alice", _basis(dim, 0), channel="loopback", meeting_id="m1")
        voiceprints.enroll_speaker("Bob", _basis(dim, 1), channel="loopback", meeting_id="m2")
        voiceprints.enroll_speaker("Carol", _basis(dim, 2), channel="loopback", meeting_id="m3")
        gallery = voiceprints.load_gallery()

        # SPEAKER_01: clear match to Alice (cos ~ 0.90, runner-up 0.0 -> AUTO)
        c1 = _mix(dim, {0: 0.90, 8: math.sqrt(1.0 - 0.81)})
        # SPEAKER_02: ambiguous between Bob (0.68) and Carol (0.64) -> margin 0.04 < 0.08 -> SUGGEST, NOT AUTO
        c2 = _mix(dim, {1: 0.68, 2: 0.64, 9: math.sqrt(1.0 - 0.68**2 - 0.64**2)})
        # SPEAKER_03: medium match to Carol (0.36, below 0.42, above 0.30) -> SUGGEST
        c3 = _mix(dim, {2: 0.36, 10: math.sqrt(1.0 - 0.36**2)})
        # SPEAKER_04: low similarity to Alice (0.25 < 0.30) -> UNKNOWN (never force-matched!)
        c4 = _mix(dim, {0: 0.25, 11: math.sqrt(1.0 - 0.25**2)})
        # SPEAKER_05: orthogonal stranger -> UNKNOWN
        c5 = _basis(dim, 12)

        res = voiceprints.match_clusters(
            {
                "SPEAKER_01": c1,
                "SPEAKER_02": c2,
                "SPEAKER_03": c3,
                "SPEAKER_04": c4,
                "SPEAKER_05": c5,
            },
            gallery,
        )
        self.assertEqual(res["auto_labels"], {"SPEAKER_01": "Alice"})
        self.assertNotIn("SPEAKER_02", res["auto_labels"])
        self.assertIn("SPEAKER_02", res["suggested_speakers"])
        self.assertEqual(res["suggested_speakers"]["SPEAKER_02"]["name"], "Bob")
        self.assertIn("SPEAKER_03", res["suggested_speakers"])
        self.assertEqual(res["suggested_speakers"]["SPEAKER_03"]["name"], "Carol")
        self.assertNotIn("SPEAKER_04", res["auto_labels"])
        self.assertNotIn("SPEAKER_04", res["suggested_speakers"])
        self.assertNotIn("SPEAKER_05", res["auto_labels"])
        self.assertNotIn("SPEAKER_05", res["suggested_speakers"])

    def test_match_clusters_one_to_one_hungarian(self):
        """Two clusters must never both be assigned the same speaker."""
        dim = 8
        voiceprints.enroll_speaker("Alice", _basis(dim, 0), channel="loopback", meeting_id="m1")
        gallery = voiceprints.load_gallery()

        res = voiceprints.match_clusters(
            {
                "SPEAKER_01": _mix(dim, {0: 0.85, 5: math.sqrt(1.0 - 0.85**2)}),
                "SPEAKER_02": _mix(dim, {0: 0.60, 6: math.sqrt(1.0 - 0.60**2)}),
            },
            gallery,
        )
        self.assertEqual(res["auto_labels"], {"SPEAKER_01": "Alice"})
        self.assertNotIn("SPEAKER_02", res["auto_labels"])
        self.assertNotIn("SPEAKER_02", res["suggested_speakers"])

    def test_transcribe_compute_cluster_centroids_duration_weighted_and_min_2s(self):
        """Centroids weight by segment duration and ignore segments shorter than 2.0 s."""
        sr = transcribe.SR
        e0 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        e1 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        e2 = np.array([0.0, 0.0, 1.0, 0.0], dtype=np.float32)

        entries = [
            # Short 1.5s segment on SPEAKER_01 should be ignored (< 2.0s).
            ("SPEAKER_01", "loopback", 0, int(1.5 * sr), e2),
            # 2.0s along e0 + 6.0s along e1 -> centroid should point 3x more along e1 than e0.
            ("SPEAKER_01", "loopback", 0, int(2.0 * sr), e0),
            ("SPEAKER_01", "loopback", int(2.0 * sr), int(8.0 * sr), e1),
            # SPEAKER_02 has only a 1.2s segment -> omitted from cluster_centroids.
            ("SPEAKER_02", "loopback", 0, int(1.2 * sr), e2),
            # Microphone speaker "You" with 4.0s segment.
            ("You", "microphone", 0, int(4.0 * sr), e2),
        ]
        centroids, info = transcribe.compute_cluster_centroids(entries, min_dur_s=2.0)
        self.assertIn("SPEAKER_01", centroids)
        self.assertNotIn("SPEAKER_02", centroids)
        self.assertIn("You", centroids)
        self.assertEqual(info["SPEAKER_01"]["channel"], "loopback")
        self.assertEqual(info["SPEAKER_01"]["duration_s"], 8.0)
        self.assertEqual(info["You"]["channel"], "mic")

        c1 = centroids["SPEAKER_01"]
        expected = np.array([2.0, 6.0, 0.0, 0.0]) / math.sqrt(4.0 + 36.0)
        for a, b in zip(c1, expected):
            self.assertAlmostEqual(a, float(b), places=5)


class TestVoiceprintsPipelineAndCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vp_path = self.root / "voiceprints.json"
        self.patchers = [
            mock.patch.object(core, "_VERBATIM_STATE", self.root / "state"),
            mock.patch.object(core, "STATE_FILE", self.root / "state" / "state.json"),
            mock.patch.object(core, "MEETINGS_DB", self.root / "meetings" / "index.db"),
            mock.patch.object(core, "NOTES_DIR", self.root / "notes"),
            mock.patch.object(core, "CACHE_DIR", self.root / "cache"),
            mock.patch.object(core, "ATTRIB_DIR", self.root / "attrib"),
            mock.patch.object(core, "CONFIG_FILE", self.root / "config.json"),
            mock.patch.dict(
                os.environ,
                {"VERBATIM_VOICEPRINTS_PATH": str(self.vp_path)},
                clear=False,
            ),
        ]
        for p in self.patchers:
            p.start()
        for k in ("VERBATIM_LOCAL_URL", "VERBATIM_LOCAL_MODEL",
                  "VERBATIM_LOCAL_API_KEY", "VERBATIM_LOCAL_CTX_MAX"):
            os.environ.pop(k, None)

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def _make_fake_python(self, transcript_payload: dict) -> Path:
        fake_py = self.root / "fake_python.py"
        payload_json = json.dumps(transcript_payload)
        fake_py.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "out_path = sys.argv[-1]\n"
            f"data = json.loads({payload_json!r})\n"
            "with open(out_path, 'w', encoding='utf-8') as f:\n"
            "    json.dump(data, f)\n"
            "print(json.dumps({'progress': 1.0, 'message': 'Done'}), flush=True)\n",
            encoding="utf-8",
        )
        fake_py.chmod(fake_py.stat().st_mode | stat.S_IEXEC)
        return fake_py

    def test_process_recording_auto_labels_db_preserves_transcript_and_saves_suggestions(self):
        """Auto-labels go into index.db, suggestions into metadata.json, SPEAKER_0N stays intact in transcript.json."""
        dim = 8
        voiceprints.enroll_speaker("Alice", _basis(dim, 0), channel="loopback", meeting_id="seed1")
        voiceprints.enroll_speaker("Bob", _basis(dim, 1), channel="loopback", meeting_id="seed2")

        c_alice = _mix(dim, {0: 0.92, 6: math.sqrt(1.0 - 0.92**2)})
        c_bob_sugg = _mix(dim, {1: 0.36, 7: math.sqrt(1.0 - 0.36**2)})
        c_stranger = _basis(dim, 5)

        transcript = {
            "segments": [
                {"id": 0, "start_ms": 0, "end_ms": 4000, "text": "Hi from Alice.",
                 "source": "loopback", "speaker_id": "SPEAKER_01", "confidence": 1.0, "chunk_id": 0},
                {"id": 1, "start_ms": 4000, "end_ms": 8000, "text": "Maybe Bob here.",
                 "source": "loopback", "speaker_id": "SPEAKER_02", "confidence": 1.0, "chunk_id": 0},
                {"id": 2, "start_ms": 8000, "end_ms": 12000, "text": "External guest.",
                 "source": "loopback", "speaker_id": "SPEAKER_03", "confidence": 1.0, "chunk_id": 0},
            ],
            "total_chunks": 1,
            "engine": "verbatim-offline/test",
            "duration_ms": 12000,
            "cluster_centroids": {
                "SPEAKER_01": c_alice,
                "SPEAKER_02": c_bob_sugg,
                "SPEAKER_03": c_stranger,
            },
            "cluster_info": {
                "SPEAKER_01": {"channel": "loopback", "duration_s": 4.0, "segments": 1},
                "SPEAKER_02": {"channel": "loopback", "duration_s": 4.0, "segments": 1},
                "SPEAKER_03": {"channel": "loopback", "duration_s": 4.0, "segments": 1},
            },
        }
        audio = self.root / "2026-12-01 1000 - Sync.opus"
        audio.write_bytes(b"OggS" + b"\x00" * 2048)
        fake_py = self._make_fake_python(transcript)

        with mock.patch.object(core, "VENV_PYTHON", fake_py):
            mid, _ = core.process_recording(audio, title="Sync", engine="none")

        # 1. Auto-label in index.db
        labels = core.speaker_labels(mid)
        self.assertEqual(labels, {1: "Alice"})

        # 2. transcript.json still preserves raw SPEAKER_0N labels
        raw_t = core._read_transcript_json(mid)
        self.assertEqual([s["speaker_id"] for s in raw_t["segments"]],
                         ["SPEAKER_01", "SPEAKER_02", "SPEAKER_03"])

        # 3. metadata.json stores suggested_speakers
        meta = core._read_metadata_json(mid)
        self.assertIn("SPEAKER_02", meta.get("suggested_speakers", {}))
        self.assertEqual(meta["suggested_speakers"]["SPEAKER_02"]["name"], "Bob")
        self.assertNotIn("SPEAKER_03", meta.get("suggested_speakers", {}))

        # 4. CLI voice subcommands: enroll stranger -> list -> test -> forget
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["voice", "enroll", mid, "SPEAKER_03", "Guest Speaker"])
        self.assertEqual(rc, 0)
        self.assertIn("Enrolled Guest Speaker", buf.getvalue())

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["voice", "list"])
        self.assertEqual(rc, 0)
        self.assertIn("Guest Speaker", buf.getvalue())

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["voice", "test", mid])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("SPEAKER_01", out)
        self.assertIn("AUTO", out)
        self.assertIn("Guest Speaker", out)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["voice", "forget", "Guest Speaker"])
        self.assertEqual(rc, 0)

    def test_v1_direct_mode_skips_api_chat_and_sends_bearer_token(self):
        """base_url ending in /v1 skips /api/chat 404 probe and attaches Bearer API key."""
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                seen.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(n))))
                body = json.dumps({
                    "choices": [{"message": {"content": "## TL;DR\nDirect OpenAI mode works."},
                                 "finish_reason": "stop"}]
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv, url = _start_mock_server(H)
        try:
            os.environ["VERBATIM_LOCAL_URL"] = f"{url}/v1"
            os.environ["VERBATIM_LOCAL_API_KEY"] = "secret-local-token"
            out = core._llm_local("hello")
            self.assertEqual(out, "## TL;DR\nDirect OpenAI mode works.")
            self.assertEqual([p for p, _, _ in seen], ["/v1/chat/completions"])
            self.assertEqual(seen[0][1], "Bearer secret-local-token")
            self.assertEqual(seen[0][2]["chat_template_kwargs"], {"enable_thinking": False})

            # Also works via config.json local_api_key when env var is unset.
            os.environ.pop("VERBATIM_LOCAL_API_KEY", None)
            core.write_config(local_api_key="cfg-token")
            core._llm_local("hello again")
            self.assertEqual(seen[1][1], "Bearer cfg-token")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_v1_mode_preserves_zero_cloud_fallback(self):
        """Failure on a /v1 local endpoint must still NEVER fall back to Claude CLI."""
        os.environ["VERBATIM_LOCAL_URL"] = "http://127.0.0.1:1/v1"
        os.environ["VERBATIM_LOCAL_API_KEY"] = "tok"
        with mock.patch.object(core, "_llm_claude") as claude_mock:
            with self.assertRaises(core.VerbatimError):
                core.run_llm("hello", engine="local", timeout=1)
            claude_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
