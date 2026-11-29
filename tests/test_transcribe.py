"""Regression tests for [F-002] VAD, [F-007] ECAPA clustering, and [F-021] ORT cap."""
from __future__ import annotations

import unittest
import numpy as np

from verbatim import transcribe


def _sine_db(duration_s: float, db: float, freq_hz: float = 300.0) -> np.ndarray:
    t = np.arange(int(duration_s * transcribe.SR), dtype=np.float32) / transcribe.SR
    rms = 10.0 ** (db / 20.0)
    # Peak of a sine wave is sqrt(2) * RMS.
    return (np.sqrt(2.0) * rms * np.sin(2.0 * np.pi * freq_hz * t)).astype(np.float32)


def _noise_db(duration_s: float, db: float, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    rms = 10.0 ** (db / 20.0)
    return (rng.standard_normal(int(duration_s * transcribe.SR)) * rms).astype(np.float32)


class TestTranscribeVadAndClustering(unittest.TestCase):
    def test_f002_sparse_speaker_in_60_minute_call_not_erased(self):
        """[F-002] 30 s of clear speech (+45 dB SNR) in a 60-minute call (<1% duty
        cycle) must be detected rather than erased by a p99 gate."""
        x = _noise_db(3600.0, -60.0, seed=1)
        start_s, dur_s = 600.0, 30.0
        s0 = int(start_s * transcribe.SR)
        speech = _sine_db(dur_s, -15.0)
        x[s0:s0 + len(speech)] += speech

        regions = transcribe.speech_regions(x)
        self.assertTrue(regions, "sparse speaker was completely erased")
        total_s = sum((e - s) for s, e in regions) / transcribe.SR
        self.assertGreaterEqual(total_s, 29.0)
        self.assertLessEqual(regions[0][0] / transcribe.SR, start_s + 0.2)
        self.assertGreaterEqual(regions[-1][1] / transcribe.SR, start_s + dur_s - 0.2)

    def test_f002_agc_continuous_speech_85_percent_not_erased(self):
        """[F-002] 60 s clip with 85% AGC-compressed speech (-20 dB +/- 2 dB)
        must not push the noise floor into active speech."""
        rng = np.random.default_rng(2)
        x = _noise_db(60.0, -55.0, seed=3)
        # 51 seconds of AGC speech (85% of clip) with small +/- 2 dB variation.
        speech = _sine_db(51.0, -20.0, freq_hz=250.0)
        env = 10.0 ** (rng.uniform(-2.0, 2.0, size=len(speech)) / 20.0)
        x[int(4.5 * transcribe.SR):int(4.5 * transcribe.SR) + len(speech)] += (
            speech * env.astype(np.float32)
        )

        regions = transcribe.speech_regions(x)
        self.assertTrue(regions, "AGC continuous speech was erased")
        total_s = sum((e - s) for s, e in regions) / transcribe.SR
        self.assertGreaterEqual(total_s, 50.0)

    def test_f002_100_percent_continuous_speech_not_erased(self):
        """[F-002] Even 100% continuous AGC speech with zero silence pauses
        must still be kept."""
        x = _sine_db(30.0, -20.0, freq_hz=220.0)
        regions = transcribe.speech_regions(x)
        self.assertTrue(regions)
        total_s = sum((e - s) for s, e in regions) / transcribe.SR
        self.assertGreaterEqual(total_s, 29.5)

    def test_f002_pure_silence_and_stationary_noise_gated(self):
        """[F-002] Genuinely silent or stationary-noise-only channels must return []."""
        self.assertEqual(transcribe.speech_regions(np.zeros(10 * transcribe.SR, dtype=np.float32)), [])
        for noise_level in (-60.0, -45.0, -35.0):
            x = _noise_db(30.0, noise_level, seed=42)
            self.assertEqual(
                transcribe.speech_regions(x), [],
                f"stationary noise at {noise_level} dB should be gated",
            )

    def test_f007_ecapa_cluster_assigns_by_exact_cosine_similarity(self):
        """[F-007] Tiny clusters must be reassigned by normalized centroid cosine
        similarity so high-variance dominant speakers don't lose segments to
        smaller, tighter clusters."""
        dim = 64
        # Dominant Speaker A: 20 varied unit vectors centered along e0,
        # each with pairwise cosine > SAME_SPEAKER (0.27) so UPGMA merges them,
        # while the unnormalized mean has small norm (~0.60).
        a_dir = np.zeros(dim)
        a_dir[0] = 1.0
        sp_a = []
        for k in range(20):
            v = np.zeros(dim)
            v[0] = 0.60
            v[2 + k] = np.sqrt(1.0 - 0.60 ** 2)
            sp_a.append(v / np.linalg.norm(v))

        # Tight Speaker B: 4 nearly identical unit vectors along e1 (||mean|| ~ 0.99).
        sp_b = []
        for k in range(4):
            v = np.zeros(dim)
            v[1] = 0.99
            v[30 + k] = np.sqrt(1.0 - 0.99 ** 2)
            sp_b.append(v / np.linalg.norm(v))

        # Query q: tiny 1-segment cluster with cos(q, A) ~= 0.38 > cos(q, B) ~= 0.25,
        # but unnormalized dot(q, mean_A) ~= 0.23 < dot(q, mean_B) ~= 0.25.
        q = np.zeros(dim)
        q[0] = 0.383
        q[1] = 0.249
        q[60] = np.sqrt(1.0 - 0.383 ** 2 - 0.249 ** 2)
        q = q / np.linalg.norm(q)

        # Sanity-check our construction reproduces the exact unnormalized failure mode.
        mean_a = np.mean(sp_a, axis=0)
        mean_b = np.mean(sp_b, axis=0)
        self.assertLess(float(q @ mean_a), float(q @ mean_b))
        self.assertGreater(
            float(q @ (mean_a / np.linalg.norm(mean_a))),
            float(q @ (mean_b / np.linalg.norm(mean_b))),
        )

        labels = transcribe.cluster(sp_a + sp_b + [q])
        self.assertEqual(labels[-1], labels[0], "query must match Speaker A by cosine similarity")
        self.assertNotEqual(labels[0], labels[20])

    def test_f021_preserved_4_thread_cpu_ort_cap(self):
        """[F-021] Preserve benchmarked 4-thread CPU ORT session cap."""
        self.assertEqual(transcribe.THREADS, 4)
        try:
            import onnxruntime  # noqa: F401
        except ImportError:
            self.skipTest("onnxruntime not installed in this interpreter")
        so = transcribe._session_options()
        self.assertEqual(so.intra_op_num_threads, 4)
        self.assertEqual(so.inter_op_num_threads, 1)


if __name__ == "__main__":
    unittest.main()
