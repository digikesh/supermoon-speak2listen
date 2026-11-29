import os
import random
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from s2l import config
from s2l.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = config.load(None)
        self.cfg["paths"]["data_dir"] = str(self.d)
        self.cfg["storage"]["min_free_mb"] = 1
        self.s = Store(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _msg(self, name, age_s=3600, kind="messages"):
        p = getattr(self.s, kind) / f"{name}.wav"
        p.write_bytes(b"RIFF")
        t = time.time() - age_s
        os.utime(p, (t, t))
        return p

    def test_clean_tmp(self):
        (self.s.tmp / "half.wav").write_bytes(b"x")
        self.s.clean_tmp()
        self.assertEqual(list(self.s.tmp.iterdir()), [])

    def test_add_is_atomic_move(self):
        proc = self.s.tmp / "a.proc.wav"
        raw = self.s.tmp / "a.wav"
        proc.write_bytes(b"p")
        raw.write_bytes(b"r")
        mid = self.s.add(proc, raw=raw)
        self.assertEqual(mid, "a")
        self.assertTrue((self.s.messages / "a.wav").exists())
        self.assertTrue((self.s.raw / "a.wav").exists())
        self.assertFalse(proc.exists())

    def test_choose_excludes_own_fresh_and_recent(self):
        for i in range(5):
            self._msg(f"old{i}", age_s=3600 + i)
        self._msg("fresh", age_s=60)
        rng = random.Random(0)
        picks = {self.s.choose(rng, exclude_ids=["old0"])["id"] for _ in range(200)}
        self.assertNotIn("fresh", picks)   # under 15 min
        self.assertNotIn("old0", picks)    # own/heard this call
        # the 3 newest visitor messages are held back: fresh, old0, old1
        self.assertNotIn("old1", picks)
        self.assertTrue(picks <= {"old2", "old3", "old4"})

    def test_choose_empty_returns_none(self):
        self._msg("fresh", age_s=10)
        self.assertIsNone(self.s.choose(random.Random(0)))

    def test_seeds_always_eligible(self):
        self._msg("seed1", age_s=0, kind="seeds")
        self.assertEqual(self.s.choose(random.Random(0))["id"], "seed1")

    def test_weighting_prefers_unplayed(self):
        for n in ("a", "b", "c", "d", "e"):
            self._msg(n, age_s=7200)
        for _ in range(20):
            self.s.mark_played("e")
        rng = random.Random(1)
        picks = [self.s.choose(rng, recent_exclude=0)["id"] for _ in range(600)]
        self.assertLess(picks.count("e"), 40)

    def test_remove_moves_raw_too(self):
        self._msg("x")
        (self.s.raw / "x.wav").write_bytes(b"r")
        self.assertTrue(self.s.remove("x"))
        self.assertFalse((self.s.raw / "x.wav").exists())
        self.assertTrue((self.s.removed / "x.raw.wav").exists())


if __name__ == "__main__":
    unittest.main()
