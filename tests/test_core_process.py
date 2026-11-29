"""Regression tests for [F-005] subprocess pipe deadlock, FD leak, and state races."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from verbatim import core


class TestProcessRecordingAndState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patchers = [
            mock.patch.object(core, "_VERBATIM_STATE", self.root / "state"),
            mock.patch.object(core, "STATE_FILE", self.root / "state" / "state.json"),
            mock.patch.object(core, "MEETINGS_DB", self.root / "meetings" / "index.db"),
            mock.patch.object(core, "NOTES_DIR", self.root / "notes"),
            mock.patch.object(core, "CACHE_DIR", self.root / "cache"),
            mock.patch.object(core, "ATTRIB_DIR", self.root / "attrib"),
            mock.patch.object(core, "CONFIG_FILE", self.root / "config.json"),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.tmp.cleanup()

    def _make_fake_python(self, script_body: str) -> Path:
        """Create an executable wrapper that mimics VENV_PYTHON -m verbatim.transcribe."""
        fake_py = self.root / "fake_python.py"
        fake_py.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
        fake_py.chmod(fake_py.stat().st_mode | stat.S_IEXEC)
        return fake_py

    def test_f005_process_recording_does_not_deadlock_on_large_stderr(self):
        """[F-005] >256 KB of stderr warnings from transcribe must never deadlock."""
        audio = self.root / "2026-11-29 1000 - Standup.opus"
        audio.write_bytes(b"OggS" + b"\x00" * 2048)

        fake_py = self._make_fake_python(
            "import json, sys\n"
            "out_path = sys.argv[-1]\n"
            "# Write >256 KB to stderr (4x Linux 64 KB pipe buffer) BEFORE stdout.\n"
            "for i in range(4000):\n"
            "    sys.stderr.write(f'ORT warning line {i:04d}: ' + 'w' * 60 + '\\n')\n"
            "sys.stderr.flush()\n"
            "print(json.dumps({'progress': 0.5, 'message': 'Halfway'}), flush=True)\n"
            "with open(out_path, 'w', encoding='utf-8') as f:\n"
            "    json.dump({'segments': [{'id': 0, 'start_ms': 0, 'end_ms': 1000, "
            "'text': 'Hello team', 'source': 'microphone', 'speaker_id': 'You', "
            "'confidence': 1.0, 'chunk_id': 0}], 'total_chunks': 1, "
            "'engine': 'verbatim-offline/test', 'duration_ms': 60000}, f)\n"
            "print(json.dumps({'progress': 1.0, 'message': 'Done'}), flush=True)\n"
        )
        with mock.patch.object(core, "VENV_PYTHON", fake_py):
            mid, note_path = core.process_recording(audio, title="Standup", engine="none")
        self.assertTrue(note_path.exists())
        self.assertIn("Hello team", note_path.read_text(encoding="utf-8"))
        self.assertEqual(core.get_meeting(mid).title, "Standup")

    def test_f005_process_recording_surfaces_stderr_on_failure(self):
        """[F-005] Non-zero exit from transcribe still reports stderr tail cleanly."""
        audio = self.root / "sample.opus"
        audio.write_bytes(b"OggS" + b"\x00" * 2048)

        fake_py = self._make_fake_python(
            "import sys\n"
            "sys.stderr.write('noise\\n' * 3000)\n"
            "sys.stderr.write('FATAL: missing ecapa_tdnn.onnx\\n')\n"
            "sys.exit(2)\n"
        )
        with mock.patch.object(core, "VENV_PYTHON", fake_py):
            with self.assertRaises(core.VerbatimError) as ctx:
                core.process_recording(audio, title="Broken", engine="none")
        self.assertIn("missing ecapa_tdnn.onnx", str(ctx.exception))

    def test_f005_write_state_concurrent_writers_never_collide_on_tmp(self):
        """[F-005] Concurrent write_state() calls must use unique temp paths."""
        errors = []

        def worker(idx: int):
            try:
                for step in range(40):
                    core.write_state("processing", message=f"t{idx}-{step}", pid=os.getpid())
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        data = json.loads(core.STATE_FILE.read_text(encoding="utf-8"))
        self.assertEqual(data["state"], "processing")
        leftovers = list(core.STATE_FILE.parent.glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_f005_spawn_processing_closes_log_fd_and_preserves_fast_child_error(self):
        """[F-005] spawn_processing must close process.log FD in the parent and
        must not overwrite an error state already written by a fast-failing child."""
        audio = self.root / "clip.opus"
        audio.write_bytes(b"OggS")

        class FakeProc:
            pid = 999999

            def poll(self):
                return 1

            returncode = 1

        def fake_popen(*args, **kwargs):
            # Simulate a child that fails immediately and writes state="error"
            # before spawn_processing reaches write_state().
            core.write_state("error", title="Clip", audio=str(audio),
                             message="transcriber venv missing")
            return FakeProc()

        before_fds = len(os.listdir("/proc/self/fd"))
        with mock.patch.object(core.subprocess, "Popen", side_effect=fake_popen):
            core.spawn_processing(audio, "Clip", int(time.time()))
        after_fds = len(os.listdir("/proc/self/fd"))

        self.assertEqual(before_fds, after_fds, "spawn_processing leaked a file descriptor")
        st = json.loads(core.STATE_FILE.read_text(encoding="utf-8"))
        self.assertEqual(st["state"], "error")
        self.assertIn("venv missing", st["message"])


if __name__ == "__main__":
    unittest.main()
