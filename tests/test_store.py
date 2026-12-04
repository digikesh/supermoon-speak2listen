"""Paths, the free-space rule, and filing a session recording (brief section 10)."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from s2l import config
from s2l.store import Store
from tests.util import write_wav

HAVE_SOX = shutil.which("sox") is not None


class _Rec:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = config.load(None)
        self.cfg["paths"]["data_dir"] = str(self.d)
        self.cfg["recording"].update(min_free_mb=1, format="wav")
        self.s = Store(self.cfg)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_folders(self):
        for name in ("sessions", "tmp", "state", "assets"):
            self.assertTrue((self.d / name).is_dir())
            self.assertEqual(getattr(self.s, name), self.d / name)

    def test_clean_tmp(self):
        (self.s.tmp / "half.wav").write_bytes(b"x")
        self.s.clean_tmp()
        self.assertEqual(list(self.s.tmp.iterdir()), [])

    def test_can_record(self):
        self.assertTrue(self.s.can_record())
        with mock.patch.object(Store, "free_mb", return_value=0.5):
            self.assertFalse(self.s.can_record())   # disk nearly full
        self.cfg["recording"]["enabled"] = False
        self.assertFalse(self.s.can_record())

    def test_session_stem_matches_the_sid(self):
        stem = self.s.session_stem("abc123", when=1765000000)
        self.assertRegex(stem, r"^\d{8}_\d{6}_abc123$")

    def test_not_kept_is_deleted(self):
        wav = write_wav(self.s.tmp / "x.wav", [(1.0, -20)])
        rec = _Rec()
        self.assertIsNone(self.s.finish_recording(rec, wav, "20261204_120000_x", keep=False))
        self.assertTrue(rec.stopped)
        self.assertFalse(wav.exists())
        self.assertEqual(list(self.s.sessions.rglob("*.wav")), [])

    @unittest.skipUnless(HAVE_SOX, "sox not installed")
    def test_filed_trimmed_into_its_day_folder(self):
        wav = write_wav(self.s.tmp / "x.wav", [(1.0, None), (2.0, -20), (3.0, None)])
        seen = []
        dst = self.s.finish_recording(_Rec(), wav, "20261204_120000_x", start_s=1.0,
                                      end_s=3.5, before_filing=seen.append)
        self.assertEqual(dst, self.s.sessions / "20261204" / "20261204_120000_x.wav")
        from s2l.audio import wav_duration
        self.assertAlmostEqual(wav_duration(dst), 2.5, delta=0.05)
        self.assertEqual(len(seen), 1)               # the murmur ingest saw the cut WAV
        self.assertEqual(list(self.s.tmp.iterdir()), [])

    def test_size_cap_drops_the_oldest(self):
        import os
        day = self.s.sessions / "20261204"
        day.mkdir()
        for i in range(4):
            p = day / f"20261204_12000{i}_s{i}.opus"
            p.write_bytes(b"x" * 400_000)
            os.utime(p, (1000 + i, 1000 + i))
        self.cfg["recording"]["sessions_max_mb"] = 1
        self.s.trim()
        self.assertEqual(sorted(p.name[-7:] for p in day.iterdir()), ["s2.opus", "s3.opus"])


if __name__ == "__main__":
    unittest.main()
