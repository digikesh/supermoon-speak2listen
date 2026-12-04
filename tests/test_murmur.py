"""The murmur: session ingest, the pool and its hold-back, bed renders, the word check."""
import json
import os
import random
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

os.environ["S2L_SPEECH"] = "off"   # tone "voices": the level check finds the phrases

from s2l import murmur  # noqa: E402
from tests.util import write_wav  # noqa: E402

HAVE_SOX = shutil.which("sox") is not None
T0 = 1_000_000.0
LATER = T0 + 10_000        # everything past the 15 min hold-back


def session(path, phrases=10, seed=1):
    """Phrases of 2.5 s with 0.6 s gaps: 25 s of 'speech' for 10 phrases."""
    segs = [(0.5, None)]
    for _ in range(phrases):
        segs += [(2.5, -20), (0.6, None)]
    return write_wav(path, segs, rate=24000, seed=seed)


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class MurmurTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = Path(tempfile.mkdtemp())
        cls.long = session(cls.src / "long.wav")
        cls.short = session(cls.src / "short.wav", phrases=4)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.src, ignore_errors=True)

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = {"murmur": {"check": "off", "bed_s": 30, "beds": 2}}

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def fill(self, n, **kw):
        for i in range(n):
            murmur.ingest(self.long, f"s{i}", self.cfg, self.d, now=T0 + i * 100, **kw)

    def pool(self):
        return json.loads((self.d / "murmur" / "pool" / "pool.json").read_text())

    def test_fragments_are_2_to_6_s_and_do_not_overlap(self):
        self.assertEqual(murmur.ingest(self.long, "a", self.cfg, self.d, now=T0), 4)
        fr = sorted(self.pool()["fragments"], key=lambda f: f["start"])
        for f in fr:
            x = murmur.read(self.d / "murmur" / "pool" / f["file"])
            self.assertTrue(2.0 <= len(x) / murmur.RATE <= 6.2, f)
        for a, b in zip(fr, fr[1:]):
            self.assertLessEqual(a["start"] + a["len"], b["start"])

    def test_short_session_is_skipped(self):
        self.assertEqual(murmur.ingest(self.short, "a", self.cfg, self.d), 0)
        self.assertEqual(murmur.status(self.d)["fragments"], 0)
        self.assertEqual(murmur.ingest(self.d / "missing.wav", "b", self.cfg, self.d), 0)

    def test_under_three_sessions_no_bed(self):
        self.fill(5)     # the newest 3 are held back: 2 usable sessions
        self.assertEqual(murmur.build_beds(self.cfg, self.d, now=LATER), [])
        self.assertEqual(murmur.beds(self.d), [])
        st = murmur.status(self.cfg, self.d, now=LATER)
        self.assertEqual((st["sessions"], st["usable_sessions"], st["beds"]), (5, 2, 0))

    def test_held_back_sessions_never_in_a_bed(self):
        self.fill(6)
        # s3..s5 are the newest (held back); s2 is under 15 min old: 2 usable
        made = murmur.build_beds(self.cfg, self.d, count=1, now=T0 + 1050, seed=1)
        self.assertEqual(made, [])
        made = murmur.build_beds(self.cfg, self.d, count=1, now=LATER, seed=1)
        self.assertEqual(len(made), 1)
        self.assertEqual(set(self.pool()["last_build"]["sids"]), {"s0", "s1", "s2"})

    def test_pool_cap_drops_the_oldest(self):
        self.cfg["murmur"]["pool_max"] = 6
        self.fill(3)
        sids = [f["sid"] for f in self.pool()["fragments"]]
        self.assertEqual(len(sids), 6)
        self.assertNotIn("s0", sids)
        self.assertFalse(list((self.d / "murmur" / "pool").glob("s0_*.wav")))
        self.assertEqual(sorted(self.pool()["sessions"]), ["s1", "s2"])

    def test_bed_seats_overlap_dark_and_seamless(self):
        self.fill(6)
        frags = murmur.eligible(self.pool(), murmur._cfg(self.cfg), LATER)
        out = self.d / "bed.wav"
        info = murmur.render(frags, self.d / "murmur" / "pool", out, self.cfg,
                             random.Random(3), self.d)
        self.assertEqual(len(info["layout"]), 4)
        # at least 2 voices at once for most of the bed
        step = 0.05
        t = np.arange(0, 30, step)
        active = np.zeros(len(t))
        for row in info["layout"]:
            on = np.zeros(len(t), bool)
            for f, at in row:
                on |= (t >= at) & (t < at + f["len"])
            active += on
        self.assertGreater(np.mean(active >= 2), 0.5)
        x = murmur.read(out)
        self.assertAlmostEqual(len(x) / murmur.RATE, 30, delta=0.5)
        # energy above 1.2 kHz at least 40 dB under the band below the cutoff
        spec = np.abs(np.fft.rfft(x)) ** 2
        f = np.fft.rfftfreq(len(x), 1 / murmur.RATE)
        low = spec[(f >= 200) & (f <= 850)].sum()
        high = spec[f >= 1200].sum()
        self.assertLess(10 * np.log10(high / low), -40)
        # the loop point: the end runs into the start with no click
        step_at_loop = abs(x[0] - x[-1])
        self.assertLessEqual(step_at_loop, np.percentile(np.abs(np.diff(x)), 99.9) + 1e-3)

    def test_failed_check_darkens_then_gives_up(self):
        self.cfg["murmur"].update(check="whisper", check_tries=2)
        calls = []

        def readable(path):        # every bed "says" a fragment's words
            calls.append(Path(path).name)
            return "hello there you"
        self.fill(6, transcriber=readable)
        made = murmur.build_beds(self.cfg, self.d, transcriber=readable, count=1,
                                 now=LATER, seed=2)
        self.assertEqual(made, [])
        lb = self.pool()["last_build"]
        self.assertEqual((lb["check"], lb["tries"], lb["bed"]), ("fail", 3, None))
        self.assertEqual(lb["lowpass_hz"], 750)

    def test_check_passes_after_one_darkening(self):
        self.cfg["murmur"].update(check="whisper")
        said = iter(["hello there", "mm"])

        def stub(path):
            if Path(path).name == "bed.wav":
                return next(said)
            return "hello there friend"
        self.fill(6, transcriber=stub)
        made = murmur.build_beds(self.cfg, self.d, transcriber=stub, count=1, now=LATER)
        self.assertEqual(len(made), 1)
        lb = self.pool()["last_build"]
        self.assertEqual((lb["check"], lb["tries"], lb["lowpass_hz"]), ("pass", 2, 750))

    def test_beds_kept_to_the_configured_number(self):
        self.fill(6)
        murmur.build_beds(self.cfg, self.d, now=LATER, seed=4)
        murmur.build_beds(self.cfg, self.d, count=1, now=LATER, seed=5)
        self.assertEqual(len(murmur.beds(self.d)), 2)
        self.assertEqual(murmur.status(self.d)["beds"], 2)


if __name__ == "__main__":
    unittest.main()
