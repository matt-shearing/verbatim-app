"""Regression tests for [F-006] _start_job() lock race in verbatim/gui.py."""
from __future__ import annotations

import threading
import unittest

from verbatim import gui


class TestGuiJobStateRace(unittest.TestCase):
    def setUp(self):
        with gui._jobs_lock:
            gui._jobs.clear()

    def tearDown(self):
        with gui._jobs_lock:
            gui._jobs.clear()

    def test_f006_start_job_marks_running_before_thread_starts(self):
        """[F-006] Immediate _job_status() after _start_job() must ALWAYS observe
        running=True (never stale running=False)."""
        for i in range(100):
            gate = threading.Event()
            done = threading.Event()

            def work(_mid, g=gate, d=done):
                g.wait(timeout=2.0)
                d.set()

            mid = f"meeting-{i}"
            started = gui._start_job(mid, "analysis", work)
            status = gui._job_status(mid, "analysis")
            gate.set()
            done.wait(timeout=2.0)

            self.assertTrue(started)
            self.assertTrue(status["running"], f"observed running=False on trial {i}")
            self.assertIsNone(status["error"])

    def test_f006_concurrent_start_job_runs_only_one_worker(self):
        """[F-006] Rapid double-clicks / concurrent POSTs must not spawn
        duplicate concurrent jobs against single-slot Ollama."""
        gate = threading.Event()
        calls = 0
        calls_lock = threading.Lock()

        def slow_job(_mid):
            nonlocal calls
            with calls_lock:
                calls += 1
            gate.wait(timeout=2.0)

        barrier = threading.Barrier(8)
        results = []
        res_lock = threading.Lock()

        def click():
            barrier.wait()
            ok = gui._start_job("same-meeting", "analysis", slow_job)
            with res_lock:
                results.append(ok)

        threads = [threading.Thread(target=click) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        gate.set()
        # Wait briefly for worker completion.
        for _ in range(100):
            if not gui._job_status("same-meeting", "analysis")["running"]:
                break
            threading.Event().wait(0.01)

        self.assertEqual(sum(1 for r in results if r), 1)
        self.assertEqual(calls, 1)

    def test_f006_job_error_is_recorded_when_worker_raises(self):
        """[F-006] Worker exceptions must surface via _job_status().error."""
        done = threading.Event()

        def failing(_mid):
            try:
                raise RuntimeError("local AI server unreachable")
            finally:
                done.set()

        gui._start_job("err-meeting", "identify", failing)
        done.wait(timeout=2.0)
        for _ in range(100):
            st = gui._job_status("err-meeting", "identify")
            if not st["running"]:
                break
            threading.Event().wait(0.01)
        st = gui._job_status("err-meeting", "identify")
        self.assertFalse(st["running"])
        self.assertIn("unreachable", st["error"])


if __name__ == "__main__":
    unittest.main()
