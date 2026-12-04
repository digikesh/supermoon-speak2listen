import shutil
import tempfile
import unittest
from pathlib import Path

import math

from s2l import config, process, vad
from s2l.audio import wav_duration
from tests.util import write_wav


class CleanTakeTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = config.load(None)
        self.cfg["paths"]["data_dir"] = str(self.d / "data")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _take(self):
        # loud phrase, then a soft phrase 30 dB under it (the AHG regression), on a -55 floor
        return write_wav(self.d / "t.wav", [(0.6, None), (2.0, -14), (0.4, None), (1.5, -44),
                                            (0.6, None)], noise_db=-55)

    def _check(self, expect_denoised):
        raw = self._take()
        clean = self.d / "c.wav"
        self.assertEqual(process.clean_take(raw, clean, self.cfg), expect_denoised)
        p = process.prepare_take(raw, self.cfg, self.d)
        self.assertTrue(p["valid"])
        # the soft phrase ends at 4.5 s: the trim must keep it (edges only, nothing inside)
        self.assertGreater(p["analysis"]["last"], 4.2)
        self.assertGreater(wav_duration(p["processed"]), 4.3)

    def test_band_only_without_profile(self):
        self._check(expect_denoised=False)

    def test_light_denoise_keeps_soft_phrase(self):
        room = write_wav(self.d / "room.wav", [(4.0, None)], noise_db=-55, seed=7)
        self.assertTrue(process.make_noise_profile(room, self.cfg).exists())
        self._check(expect_denoised=True)

    def test_denoise_off(self):
        room = write_wav(self.d / "room.wav", [(4.0, None)], noise_db=-55, seed=7)
        process.make_noise_profile(room, self.cfg)
        self.cfg["message"]["noise_reduction"] = 0
        self._check(expect_denoised=False)


class LevelerTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = config.load(None)
        self.cfg["paths"]["data_dir"] = str(self.d / "data")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def _phrase_levels(self, path):
        s, r = vad.read_mono16(path)
        dbs = vad.frame_db(s, r)
        _f, _t, voiced, regions = vad.segment(dbs)
        out = []
        for a, b in regions:
            fr = [dbs[k] for k in range(a, b) if voiced[k]]
            out.append(10 * math.log10(sum(10 ** (x / 10) for x in fr) / len(fr)))
        return out

    def test_loud_and_whisper_come_out_equal(self):
        raw = write_wav(self.d / "t.wav", [(0.6, None), (2.5, -12), (1.0, None), (2.5, -42),
                                           (0.8, None)], noise_db=-62)
        p = process.prepare_take(raw, self.cfg, self.d)
        lv = self._phrase_levels(p["processed"])
        self.assertGreaterEqual(len(lv), 2)
        self.assertLess(abs(lv[0] - lv[-1]), 8.0, lv)            # was ~30 dB apart (24 dB lift cap, 20261201)
        self.assertLess(abs(lv[-1] - self.cfg["message"]["target_rms_db"]), 8.0, lv)
        self.assertLessEqual(vad.analyze(p["processed"])["peak_db"], -0.9)

    def test_takes_at_different_levels_match(self):
        out = []
        for i, lvl in enumerate((-10, -40)):
            raw = write_wav(self.d / f"t{i}.wav", [(0.5, None), (3.0, lvl), (0.5, None)],
                            noise_db=-65)
            sub = self.d / f"s{i}"; sub.mkdir()
            out.append(vad.analyze(process.prepare_take(raw, self.cfg, sub)["processed"])
                       ["voiced_rms_db"])
        self.assertLess(abs(out[0] - out[1]), 6.0, out)   # playback matches them anyway

    def test_whisper_only_take_valid_and_lifted(self):
        # a whisper under the old -55 dBFS cutoff, on a quiet line, with a room profile
        room = write_wav(self.d / "room.wav", [(4.0, None)], noise_db=-62, seed=7)
        process.make_noise_profile(room, self.cfg)
        raw = write_wav(self.d / "w.wav", [(0.6, None), (3.0, -52), (0.6, None)], noise_db=-62)
        self.assertLess(vad.analyze(raw)["voiced_s"], 1.0)   # old rule: "no message"
        p = process.prepare_take(raw, self.cfg, self.d)
        self.assertTrue(p["valid"])
        out = vad.analyze(p["processed"])["voiced_rms_db"]
        # lifted to normal-speech territory; a very soft whisper can stop short of the
        # target because the boost is capped (level_max_gain_db) to keep hiss down
        self.assertGreater(out, -33, out)   # lifted, but capped at +24 dB

    def test_silence_not_boosted_past_gap_floor(self):
        raw = write_wav(self.d / "s.wav", [(3.0, None)], noise_db=-70)
        p = process.prepare_take(raw, self.cfg, self.d)
        self.assertLess(vad.analyze(p["processed"])["floor_db"], -50)


class EarpieceEqTests(unittest.TestCase):
    def test_chain_is_valid_and_cuts_highs(self):
        from s2l.audio import earpiece_fx
        cfg = config.load(None)
        cfg["audio"]["out_lowpass_hz"] = 3000   # the high cut (off by default since Kesh's tuning)
        fx = earpiece_fx(cfg)
        self.assertIn("sinc", fx)
        d = Path(tempfile.mkdtemp())
        try:
            hi = d / "hi.wav"
            process.sox("-n", "-r", "24000", "-c", "1", "-b", "16", hi, "synth", "1",
                        "sine", "6000", "gain", "-n", "-6")
            out = d / "o.wav"
            process.sox(hi, out, *fx)   # same chain as playback, to a file
            # middle of the tone (its abrupt start is a click with energy below 3 kHz)
            self.assertLess(vad.analyze(out, 0.2, 0.8)["peak_db"], -50)   # 6 kHz gone
            cfg["audio"].update(out_highpass_hz=0, out_lowpass_hz=0, out_dip_db=0,
                                out_body_db=0)
            self.assertEqual(earpiece_fx(cfg), [])
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
