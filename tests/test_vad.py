import shutil
import tempfile
import unittest
from pathlib import Path

from s2l import vad
from tests.util import write_wav


class VadTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_silence_is_invalid(self):
        p = write_wav(self.d / "s.wav", [(3.0, None)])
        self.assertLess(vad.analyze(p)["voiced_s"], 0.2)

    def test_quiet_trailing_phrase_survives(self):
        # AHG regression: a soft phrase 30 dB under a loud one must stay voiced
        p = write_wav(self.d / "q.wav", [(0.5, None), (2.0, -12), (0.4, None), (1.5, -42),
                                         (0.5, None)])
        a = vad.analyze(p)
        self.assertGreater(a["last"], 4.2)
        self.assertGreater(a["voiced_s"], 3.0)

    def test_continuous_soft_talker_is_valid(self):
        # all speech, no lead silence, quiet handset level
        p = write_wav(self.d / "c.wav", [(4.0, -40)], noise_db=-62)
        a = vad.analyze(p)
        self.assertGreater(a["voiced_s"], 1.5)     # comfortably valid (min is 1.0)
        self.assertLess(a["first"], 0.5)           # and the edges aren't trimmed in
        self.assertGreater(a["last"], 3.5)
        self.assertLessEqual(a["threshold_db"], -48)

    def test_is_talking(self):
        # syllables: short voiced bursts with gaps, as speech has
        speech = write_wav(self.d / "sp.wav", [(0.15, -30), (0.1, None)] * 4, noise_db=-70)
        hum = write_wav(self.d / "hum.wav", [(1.0, -40)], noise_db=-70)    # steady tone
        quiet = write_wav(self.d / "qt.wav", [(1.0, None)], noise_db=-60)
        self.assertTrue(vad.is_talking(speech))
        self.assertFalse(vad.is_talking(hum))
        self.assertFalse(vad.is_talking(quiet))

    def test_short_hello_is_under_one_second(self):
        p = write_wav(self.d / "h.wav", [(1.0, None), (0.5, -20), (1.5, None)])
        self.assertLess(vad.analyze(p)["voiced_s"], 1.0)

    def test_loud_level(self):
        p = write_wav(self.d / "l.wav", [(1.0, None), (1.0, -30)])
        # the synthetic "speech" generator measures ~3-4 dB under its nominal level
        self.assertTrue(-37 < vad.loud_level_db(p) < -28)

    def test_window(self):
        p = write_wav(self.d / "w.wav", [(1.0, -20), (2.0, None), (1.0, -20)])
        a = vad.analyze(p, start_s=1.5)
        self.assertGreater(a["first"], 2.9)


if __name__ == "__main__":
    unittest.main()
