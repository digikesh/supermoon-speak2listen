"""Speech detection: the live Stream (per chunk), the voice-band level, the mic tail."""
import os
import shutil
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from s2l import speech
from tests.util import write_wav


def _have():
    old = os.environ.pop("S2L_SPEECH", None)
    try:
        return shutil.which("sox") is not None and speech.available()
    finally:
        if old is not None:
            os.environ["S2L_SPEECH"] = old


HAVE = _have()


def pcm(path):
    with wave.open(str(path), "rb") as w:
        return w.readframes(w.getnframes())


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_one_chunk_per_32_ms_at_16k_whatever_the_feed(self):
        st = speech.Stream(48000)
        data = pcm(write_wav(self.d / "a.wav", [(1.0, -20)]))
        chunks = []
        for i in range(0, len(data), 1922):   # odd-sized pieces, as arecord delivers
            chunks += st.feed(data[i:i + 1922])
        self.assertEqual(len(chunks), int(48000 / 3 / speech.CHUNK))
        self.assertEqual(len(chunks[0].x), speech.CHUNK)
        self.assertAlmostEqual(chunks[-1].t, len(chunks) * speech.CHUNK_S)
        self.assertTrue(all(c.prob is None for c in chunks))   # model off in the tests
        self.assertFalse(st.speaking)

    def test_band_level(self):
        t = np.arange(512) / 16000
        self.assertAlmostEqual(speech.band_db(0.1 * np.sin(2 * np.pi * 1000 * t)),
                               20 * np.log10(0.1 / np.sqrt(2)), delta=0.5)
        self.assertLess(speech.band_db(0.1 * np.sin(2 * np.pi * 100 * t)), -60)  # hum
        self.assertLess(speech.band_db(np.zeros(512)), -100)

    def test_tail_reads_only_new_audio(self):
        p = write_wav(self.d / "rec.wav", [(0.5, -20)])
        tail = speech.Tail(p)
        first = tail.read()
        self.assertEqual(len(first), 48000)       # 0.5 s of 16-bit mono at 48 kHz
        self.assertEqual(tail.read(), b"")
        with open(p, "ab") as f:
            f.write(b"\1\0" * 100 + b"\1")       # half a sample at the end is held back
        self.assertEqual(len(tail.read()), 200)


@unittest.skipUnless(HAVE, "sox or the speech model (onnxruntime) not available")
class ModelTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.env = os.environ.pop("S2L_SPEECH", None)   # the real model for these tests

    def tearDown(self):
        if self.env is not None:
            os.environ["S2L_SPEECH"] = self.env
        shutil.rmtree(self.d, ignore_errors=True)

    def test_loud_noise_is_not_speech(self):
        n = write_wav(self.d / "noise.wav", [(0.5, None), (2.0, -20), (0.5, None)])
        self.assertLess(speech.speech_s(n), 0.5)
        st = speech.Stream(48000)
        chunks = st.feed(pcm(n))
        self.assertTrue(all(c.prob is not None for c in chunks))
        self.assertLess(st.speech_s, 0.5)


class FallbackTests(unittest.TestCase):
    def test_no_model_means_level_check_only(self):
        old, speech._sess, speech._failed = (speech._sess, speech._failed), None, True
        try:
            self.assertIsNone(speech.speech_s("missing.wav"))
            self.assertFalse(speech.available())
            self.assertFalse(speech.Stream(16000).ok)
        finally:
            speech._sess, speech._failed = old


if __name__ == "__main__":
    unittest.main()
