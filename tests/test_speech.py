"""The Silero speech check: a take of noise is not a message, even if it is loud."""
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from s2l import config, process, speech
from tests.util import write_wav



def _have():
    old = os.environ.pop("S2L_SPEECH", None)
    try:
        return shutil.which("sox") is not None and speech.available()
    finally:
        if old is not None:
            os.environ["S2L_SPEECH"] = old


HAVE = _have()


@unittest.skipUnless(HAVE, "sox or the speech model (onnxruntime) not available")
class SpeechTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = config.load(None)
        self.cfg["message"]["noise_reduction"] = 0
        self.env = os.environ.pop("S2L_SPEECH", None)   # the real model for these tests

    def tearDown(self):
        if self.env is not None:
            os.environ["S2L_SPEECH"] = self.env
        shutil.rmtree(self.d, ignore_errors=True)

    def noise(self):
        # 6 s of loud, fluctuating noise: the level check calls this voice
        return write_wav(self.d / "noise.wav", [(0.5, None), (2.0, -20), (0.5, None),
                                                (2.5, -18), (0.5, None)])

    def test_loud_noise_is_not_speech(self):
        n = self.noise()
        self.assertLess(speech.speech_s(n), 0.5)
        prep = process.prepare_take(n, self.cfg, self.d)
        self.assertGreater(prep["analysis"]["voiced_s"], 1.0)   # level check fooled...
        self.assertFalse(prep["valid"])                          # ...the speech check not

    def test_check_off_restores_level_only(self):
        self.cfg["message"]["speech_check"] = False
        prep = process.prepare_take(self.noise(), self.cfg, self.d)
        self.assertTrue(prep["valid"])
        self.assertIsNone(prep["analysis"]["speech_s"])


class FallbackTests(unittest.TestCase):
    def test_no_model_means_level_check_only(self):
        old, speech._sess, speech._failed = (speech._sess, speech._failed), None, True
        try:
            self.assertIsNone(speech.speech_s("missing.wav"))
            self.assertFalse(speech.available())
        finally:
            speech._sess, speech._failed = old
