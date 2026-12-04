"""The stranger's note as a party line: phrases of other notes join the lead."""
import random
import shutil
import tempfile
import unittest
from pathlib import Path

from s2l import config, process
from s2l.audio import wav_duration
from tests.util import write_wav

HAVE_SOX = shutil.which("sox") is not None


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class PartyTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = config.load(None)
        self.lead = write_wav(self.d / "lead.wav", [(0.3, None), (6.0, -20), (0.3, None)])
        self.others = [write_wav(self.d / f"o{i}.wav", [(0.2, None), (9.0, -22), (0.2, None)])
                       for i in range(2)]

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_excerpt_is_a_short_phrase(self):
        c = process._excerpt(self.others[0], self.d / "c.wav", random.Random(1), self.cfg)
        self.assertTrue(c and 2.0 <= wav_duration(c) <= 8.5)

    def test_party_mixes_others_in_and_reports_the_shape(self):
        from s2l import soundscape as sc
        v = self.d / "v.wav"
        sc.voice(self.lead, v, self.cfg, self.d, glue=False)
        cuts = [process._excerpt(o, self.d / f"c{i}.wav", random.Random(i), self.cfg)
                for i, o in enumerate(self.others)]
        self.cfg["party"].update(size_weights=[0, 0, 1], shape_weights=[0, 0, 1])  # relay of 3
        before = wav_duration(v)
        heard, shape = process._party(v, cuts, v, self.cfg, self.d, random.Random(2))
        self.assertEqual((heard, shape), (3, "relay"))
        self.assertGreater(wav_duration(v), before + 4)   # the others follow the lead

    def test_solo_round_leaves_the_lead_alone(self):
        from s2l import soundscape as sc
        v = self.d / "v.wav"
        sc.voice(self.lead, v, self.cfg, self.d, glue=False)
        before = v.read_bytes()
        cut = process._excerpt(self.others[0], self.d / "c.wav", random.Random(1), self.cfg)
        self.cfg["party"].update(size_weights=[1, 0, 0], interject=0.0)
        self.assertEqual(process._party(v, [cut], v, self.cfg, self.d, random.Random(3)),
                         (1, "solo"))
        self.assertEqual(v.read_bytes(), before)
