"""Long pauses between words are shortened (Silero gaps), with a fade on the voice."""
import shutil
import tempfile
import unittest
from pathlib import Path

from s2l import process, speech
from s2l.audio import wav_duration
from tests.util import write_wav


class PauseTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_pauses_finds_only_long_gaps(self):
        c = speech.CHUNK_S
        probs = [0.9] * 20 + [0.1] * int(5 / c) + [0.9] * 20 + [0.1] * int(2 / c) + [0.9] * 20
        p = speech.pauses(probs, 0.5, 3.0)
        self.assertEqual(len(p), 1)
        self.assertAlmostEqual(p[0][1] - p[0][0], 5.0, delta=0.1)

    def test_shorten_cuts_the_middle_of_the_pause(self):
        f = write_wav(self.d / "t.wav", [(2.0, -20), (8.0, None), (2.0, -20)])
        cut = process.shorten_pauses(f, [(2.0, 10.0)], keep_s=0.75)
        self.assertAlmostEqual(cut, 6.5, delta=0.05)
        self.assertAlmostEqual(wav_duration(f), 12.0 - 6.5, delta=0.05)

    def test_short_pause_untouched(self):
        f = write_wav(self.d / "t.wav", [(2.0, -20), (1.5, None), (2.0, -20)])
        self.assertEqual(process.shorten_pauses(f, [(2.0, 3.5)], keep_s=0.75), 0.0)
