"""Slice B tests: workloads (always) + benchmark (needs Slice A core).

Core-dependent tests skip while chameleon.forms/session are absent so
this slice's PR CI passes standalone; they run for real once Slice A
merges.  Workload and CLI-usage tests always run.
"""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
import zlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from chameleon.workloads import bulk_workload, chatty_workload, mixed_workload

CORE_AVAILABLE = (
    importlib.util.find_spec("chameleon.forms") is not None
    and importlib.util.find_spec("chameleon.session") is not None
)


def gaps(workload):
    return [round(b[0] - a[0], 6) for a, b in zip(workload, workload[1:])]


class TestWorkloads(unittest.TestCase):
    def test_chatty_shape(self):
        wl = chatty_workload()
        self.assertEqual(len(wl), 200)
        self.assertTrue(all(20 <= len(p) <= 80 for _, p in wl))
        self.assertTrue(all(g == 0.2 for g in gaps(wl)))
        self.assertEqual(wl[0][0], 0.0)

    def test_bulk_shape_and_compressible(self):
        wl = bulk_workload()
        self.assertEqual(len(wl), 50)
        self.assertTrue(all(2048 <= len(p) <= 8192 for _, p in wl))
        self.assertTrue(all(g == 0.5 for g in gaps(wl)))
        for _, p in wl:
            self.assertLess(len(zlib.compress(p)) / len(p), 0.2)

    def test_mixed_phases(self):
        wl = mixed_workload()
        self.assertEqual(len(wl), 290)
        times = [t for t, _ in wl]
        self.assertEqual(times, sorted(times))
        self.assertEqual(len(set(times)), len(times))  # strictly increasing
        # Idle gap: exactly one 8 s gap, late in the workload.
        self.assertEqual(gaps(wl).count(8.0), 1)
        idle_at = gaps(wl).index(8.0)
        self.assertGreater(idle_at, len(wl) // 2)
        # Phase signatures: small chatty first, bulk payloads present,
        # a long run of 0.01 s rapid gaps, small chatty after the idle.
        self.assertTrue(all(20 <= len(p) <= 80 for _, p in wl[:60]))
        self.assertTrue(any(len(p) >= 2048 for _, p in wl))
        self.assertGreaterEqual(gaps(wl).count(0.01), 100)
        self.assertTrue(all(20 <= len(p) <= 80 for _, p in wl[idle_at + 1:]))

    def test_deterministic_per_seed(self):
        self.assertEqual(mixed_workload(seed=7), mixed_workload(seed=7))
        self.assertEqual(chatty_workload(seed=7), chatty_workload(seed=7))
        self.assertNotEqual(mixed_workload(seed=7), mixed_workload(seed=8))

    def test_counts_and_validation(self):
        self.assertEqual(len(chatty_workload(n=5)), 5)
        self.assertEqual(len(bulk_workload(n=3)), 3)
        self.assertEqual(chatty_workload(n=0), [])
        with self.assertRaises(ValueError):
            chatty_workload(n=-1)
        with self.assertRaises(ValueError):
            bulk_workload(n=-1)


@unittest.skipUnless(CORE_AVAILABLE, "chameleon core (Slice A) not present yet")
class TestBenchmark(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from bench.benchmark import run_benchmark
        cls.report = run_benchmark(seed=42)

    def test_structure(self):
        self.assertEqual(self.report["seed"], 42)
        self.assertIn("fixed-binary", self.report["note"])
        for workload in ("mixed", "chatty", "bulk"):
            self.assertIn(workload, self.report["results"])
            for strategy in ("fixed-text", "fixed-binary", "chameleon"):
                r = self.report["results"][workload][strategy]
                self.assertGreater(r["wire_bytes"], 0)
                self.assertGreater(r["messages"], 0)
                self.assertAlmostEqual(
                    r["mean_bytes_per_msg"],
                    r["wire_bytes"] / r["messages"])
                self.assertGreaterEqual(r["encode_decode_s"], 0.0)
                self.assertEqual(r["overhead_bytes"],
                                 r["wire_bytes"] - r["payload_bytes"])

    def test_fixed_binary_beats_fixed_text_on_chatty(self):
        chatty = self.report["results"]["chatty"]
        self.assertLess(chatty["fixed-binary"]["wire_bytes"],
                        chatty["fixed-text"]["wire_bytes"])
        self.assertEqual(chatty["fixed-binary"]["morphs"], 0)

    def test_chameleon_morphs_and_round_trips_mixed(self):
        # run_benchmark asserts exact in-order round-trip internally;
        # reaching here means every payload arrived exactly once.
        mixed = self.report["results"]["mixed"]["chameleon"]
        self.assertGreaterEqual(mixed["morphs"], 1)
        self.assertEqual(mixed["received"], mixed["messages"])
        self.assertTrue(mixed["morph_log"])
        self.assertTrue(mixed["bytes_by_form"])
        # Morphing should beat staying in TEXT on the mixed workload.
        self.assertLess(
            mixed["wire_bytes"],
            self.report["results"]["mixed"]["fixed-text"]["wire_bytes"])

    def test_chameleon_wins_bulk_via_compression(self):
        bulk = self.report["results"]["bulk"]
        self.assertLess(bulk["chameleon"]["wire_bytes"],
                        bulk["fixed-binary"]["wire_bytes"])

    def test_cli_writes_results_json(self):
        from bench.benchmark import main
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "results.json")
            self.assertEqual(main(["--seed", "42", "--out", out]), 0)
            with open(out, encoding="utf-8") as fh:
                written = json.load(fh)
            self.assertEqual(written["seed"], 42)
            self.assertIn("results", written)


class TestBenchmarkCliUsage(unittest.TestCase):
    """Usage handling must work even without the core."""

    def test_help_and_usage_errors(self):
        from bench.benchmark import main
        self.assertEqual(main(["--help"]), 0)
        self.assertEqual(main(["--seed", "xyz"]), 2)
        self.assertEqual(main(["--bogus"]), 2)
        self.assertEqual(main(["--seed"]), 2)


if __name__ == "__main__":
    unittest.main()
