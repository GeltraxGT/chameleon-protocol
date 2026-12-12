import os
import unittest

from chameleon.forms import Form
from chameleon.observer import MorphPolicy, TrafficObserver, TrafficStats


def stats(messages=10, mean=20.0, rate=5.0, ratio=0.9, idle=0.0):
    return TrafficStats(messages=messages, total_bytes=int(messages * mean),
                        mean_size=mean, rate_per_s=rate,
                        compressible_ratio=ratio, idle_s=idle)


class ObserverTest(unittest.TestCase):
    def test_stats(self):
        obs = TrafficObserver()
        for i in range(5):
            obs.record(b"x" * 100, now=float(i))
        s = obs.stats(now=4.0)
        self.assertEqual(s.messages, 5)
        self.assertEqual(s.total_bytes, 500)
        self.assertEqual(s.mean_size, 100.0)
        self.assertAlmostEqual(s.rate_per_s, 1.0)
        self.assertLess(s.compressible_ratio, 0.2)
        self.assertEqual(s.idle_s, 0.0)
        self.assertEqual(obs.stats(now=9.0).idle_s, 5.0)

    def test_incompressible_ratio_near_one(self):
        obs = TrafficObserver()
        obs.record(os.urandom(2048), now=0.0)
        self.assertGreater(obs.stats(0.0).compressible_ratio, 0.9)

    def test_window_evicts(self):
        obs = TrafficObserver(window=3)
        for i in range(10):
            obs.record(b"ab", now=float(i))
        self.assertEqual(obs.stats(9.0).messages, 3)

    def test_empty_stats(self):
        s = TrafficObserver().stats(now=10.0)
        self.assertEqual((s.messages, s.total_bytes, s.rate_per_s), (0, 0, 0.0))


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.policy = MorphPolicy()
        self.old = float("-inf")  # last morph long ago

    def test_small_chatty_recommends_binary(self):
        self.assertIs(self.policy.recommend(Form.TEXT, stats(), 100.0, self.old),
                      Form.BINARY)

    def test_many_small_rapid_recommends_batched(self):
        self.assertIs(
            self.policy.recommend(Form.TEXT, stats(rate=50.0), 100.0, self.old),
            Form.BATCHED)

    def test_bulk_compressible_recommends_compressed(self):
        s = stats(mean=4096.0, ratio=0.1)
        self.assertIs(self.policy.recommend(Form.TEXT, s, 100.0, self.old),
                      Form.COMPRESSED)
        self.assertIs(self.policy.recommend(Form.BINARY, s, 100.0, self.old),
                      Form.COMPRESSED)

    def test_bulk_incompressible_recommends_binary(self):
        s = stats(mean=4096.0, ratio=0.99)
        self.assertIs(self.policy.recommend(Form.TEXT, s, 100.0, self.old),
                      Form.BINARY)

    def test_idle_recommends_text(self):
        s = stats(idle=10.0)
        self.assertIs(self.policy.recommend(Form.BINARY, s, 100.0, self.old),
                      Form.TEXT)
        self.assertIsNone(self.policy.recommend(Form.TEXT, s, 100.0, self.old))

    def test_insufficient_evidence_stays(self):
        self.assertIsNone(self.policy.recommend(
            Form.TEXT, stats(messages=2), 100.0, self.old))

    def test_stay_when_already_best(self):
        self.assertIsNone(self.policy.recommend(
            Form.BINARY, stats(), 100.0, self.old))

    def test_dwell_blocks_morph(self):
        # Morphed 0.5s ago, min dwell 2s: stay even though BINARY fits.
        self.assertIsNone(self.policy.recommend(Form.TEXT, stats(), 100.0, 99.5))
        self.assertIs(self.policy.recommend(Form.TEXT, stats(), 102.0, 99.5),
                      Form.BINARY)

    def test_cooldown_blocks_but_idle_exempt(self):
        policy = MorphPolicy(min_dwell_s=0.0, cooldown_s=5.0)
        policy.note_morph(100.0)
        self.assertIsNone(policy.recommend(Form.TEXT, stats(), 102.0, 0.0))
        # Idle downgrade is exempt from cooldown.
        self.assertIs(policy.recommend(Form.BINARY, stats(idle=10.0), 102.0, 0.0),
                      Form.TEXT)

    def test_no_flapping_under_oscillating_load(self):
        policy = MorphPolicy(min_dwell_s=2.0, cooldown_s=1.0)
        current, last_morph, morphs = Form.TEXT, float("-inf"), 0
        for step in range(200):  # 0.1s steps, load flips every step
            now = step * 0.1
            s = stats(rate=50.0) if step % 2 else stats(rate=2.0)
            desired = policy.recommend(current, s, now, last_morph)
            if desired is not None:
                current, last_morph, morphs = desired, now, morphs + 1
                policy.note_morph(now)
        # 20 seconds with 2s dwell: at most ~10 morphs, not ~200.
        self.assertLessEqual(morphs, 11)
        self.assertGreaterEqual(morphs, 1)


if __name__ == "__main__":
    unittest.main()
