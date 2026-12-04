import json
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from s2l import config, synth
from s2l import soundscape as sc
from s2l.audio import wav_duration
from tests.util import write_wav


class SoundscapeTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = config.load(None)
        self.cfg["mix"].setdefault("listener_db", -24.0)
        self.tmp = self.d / "tmp"
        self.tmp.mkdir()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def heard(self, p):
        return sc.loudness_db(p, self.cfg, self.tmp)

    def test_match_evens_loud_and_quiet(self):
        loud = write_wav(self.d / "loud.wav", [(0.3, None), (2.0, -6), (0.3, None)], rate=24000)
        # very spiky: a -40 dB tone with full-scale clicks (crest factor ~40 dB)
        spiky = write_wav(self.d / "spiky.wav", [(0.3, None), (2.0, -40), (0.3, None)], rate=24000)
        import wave, array
        with wave.open(str(spiky)) as w:
            prm, fr = w.getparams(), array.array("h", w.readframes(w.getnframes()))
        for i in range(8000, len(fr) - 8000, 4000):
            fr[i] = 32000
        with wave.open(str(spiky), "wb") as w:
            w.setparams(prm)
            w.writeframes(fr.tobytes())
        quiet = write_wav(self.d / "quiet.wav", [(0.3, None), (2.0, -40), (0.3, None)], rate=24000)
        for src in (loud, quiet, spiky):
            out = sc.match(src, self.d / f"m_{src.name}", -21.0, self.cfg, self.tmp)
            self.assertAlmostEqual(self.heard(out), -21.0, delta=1.0)
            self.assertLessEqual(sc.peak_db(out), self.cfg["mix"]["peak_db"] + 0.5)

    def test_trim_cuts_head_and_tail_silence_only(self):
        # like the raw recordings: ~1.5 s of room noise either side of a quiet take
        p = write_wav(self.d / "raw.wav", [(1.5, None), (0.4, -30), (0.3, None), (0.4, -30),
                                           (1.5, None)], noise_db=-62, rate=24000)
        sc.trim(p)
        self.assertAlmostEqual(wav_duration(p), 1.1 + 0.21, delta=0.12)  # gap inside kept

    def test_take_names(self):
        self.assertEqual(sc.parse_take("mmhmm_1"), ("mmhmm", "1"))
        self.assertEqual(sc.parse_take("mm_go_on_1"), ("mm_go_on", "1"))
        self.assertEqual(sc.parse_take("mmhmm_soft_2"), ("mmhmm", "soft_2"))
        self.assertIsNone(sc.parse_take("intro"))
        self.assertEqual(sc.take_class("soft_2"), "soft")
        self.assertEqual(sc.take_class("full_1"), "full")
        self.assertEqual(sc.take_class("3"), "normal")

    def _prompts(self):
        pr = self.d / "prompts"
        (pr / "listener").mkdir(parents=True)
        take = [(1.2, None), (0.7, -28), (1.2, None)]
        for name in ("mmhmm_1", "mmhmm_soft_1", "go_on_1"):
            write_wav(pr / "listener" / f"{name}.wav", take, noise_db=-62)
        for name in ("consent", "intro"):
            write_wav(pr / f"{name}.wav", [(1.0, None), (2.0, -25), (1.0, None)], noise_db=-62)
        return pr

    def test_build_voices_levels_and_cache(self):
        pr = self._prompts()
        cfg = self.cfg
        cfg.setdefault("listener", {})["voices"] = ["low", "mid", "high", "small"]
        cfg.setdefault("sound", {}).update(ambience=False, paddles=False)
        assets = self.d / "assets"
        mix = sc.build(assets, cfg, prompts_dir=pr)
        self.assertEqual(sc.listener_lines(assets), {"go_on": ["1"], "mmhmm": ["1", "soft_1"]})
        lv, vd = cfg["mix"]["listener_db"], cfg["mix"]["voice_db"]
        centre = {}
        for v in ("low", "mid", "high", "small"):
            p = sc.listener_path(assets, v, "mmhmm", "1")
            self.assertAlmostEqual(self.heard(p), lv, delta=1.0)
            # a 0.7 s take, trimmed, plus the ethereal reverb's ~1.6 s tail
            self.assertGreater(wav_duration(p), 1.6)
            self.assertLess(wav_duration(p), 3.8)
            soft = sc.listener_path(assets, v, "mmhmm", "soft_1")
            self.assertAlmostEqual(self.heard(soft), lv - 4.0, delta=1.0)
            x = sc._read(p)
            s = np.abs(np.fft.rfft(x)) ** 2
            f = np.fft.rfftfreq(len(x), 1 / 24000)
            band = (f > 150) & (f < 1500)
            # the ghost layers sit whole octaves from the voice, so the strongest partial
            # may be any octave of the shifted 360 Hz partial: fold it to one octave
            peak = f[band][np.argmax(s[band])]
            centre[v] = (1200 * np.log2(peak / 360)) % 1200
            self.assertLess(s[f > 4800].sum(), 0.001 * s.sum())             # the band
            self.assertAlmostEqual(self.heard(sc.prompt_path(assets, v, "intro")), vd, delta=1.0)
            self.assertAlmostEqual(self.heard(sc.prompt_path(assets, v, "consent")), vd, delta=1.0)
            self.assertFalse(sc.prompt_path(assets, v, "repeat").exists())   # no source
        for v, got in centre.items():                                    # each preset's shift
            want = sc.PRESETS[v][0] % 1200
            off = (got - want + 600) % 1200 - 600
            self.assertLess(abs(off), 40, (v, got, want))
        # the prompts are Kesh's own plain voice: the same file in every voice folder
        for name in ("intro", "consent"):
            for v in ("mid", "high", "small"):
                self.assertEqual(sc.prompt_path(assets, "low", name).read_bytes(),
                                 sc.prompt_path(assets, v, name).read_bytes())
        t0 = sc.listener_path(assets, "low", "go_on", "1").stat().st_mtime_ns
        sc.build(assets, cfg, prompts_dir=pr)                            # unchanged: no rebuild
        self.assertEqual(sc.listener_path(assets, "low", "go_on", "1").stat().st_mtime_ns, t0)
        self.assertFalse((mix / "_build").exists())

    def test_scape_bank_without_the_sound_design(self):
        old = sc.SOUNDDESIGN
        sc.SOUNDDESIGN = self.d / "none"
        try:
            mix = self.d / "mix"
            mix.mkdir()
            man = json.loads(sc.build_scape_bank(mix, self.cfg, self.tmp).read_text())
        finally:
            sc.SOUNDDESIGN = old
        self.assertEqual(len(man["bed"]), 3)                              # synthetic line hiss
        self.assertNotIn("murmur", man)                                  # crosstalk guest off
        self.assertIn("relay", man)
        bed = sc._read(mix / "scape" / man["bed"][0])
        self.assertLess(abs(bed[0] - bed[-1]), 5 * np.std(np.diff(bed)))  # seamless
        self.assertAlmostEqual(self.heard(mix / "scape" / man["bed"][0]),
                               self.cfg["scape"]["bed_db"] - 4.8, delta=1.0)


class CapTests(unittest.TestCase):
    def test_never_louder_than_the_cap(self):
        cfg = config.load(None)
        d = Path(tempfile.mkdtemp())
        try:
            t = np.arange(synth.RATE * 6) / synth.RATE
            x = np.sin(2 * np.pi * 700 * t) * 0.02
            x[synth.RATE * 2:synth.RATE * 4] *= 20          # a 2 s shout in the middle
            p = synth.write(d / "v.wav", x)
            took = sc.cap_loudness(p, -26.0, cfg, d)
            self.assertLess(took, -5)                        # the shout was pulled down
            y = sc._read(p)
            for a in range(0, 6 * synth.RATE - synth.RATE // 2, synth.RATE // 4):
                seg = synth.write(d / "s.wav", y[a:a + synth.RATE // 2])
                self.assertLess(sc.loudness_db(seg, cfg, d), -24.5)   # cap holds (0.5 s frames)
            quiet = synth.write(d / "q.wav", y[:synth.RATE])
            self.assertAlmostEqual(sc.loudness_db(quiet, cfg, d),
                                   sc.loudness_db(synth.write(d / "q0.wav", x[:synth.RATE]), cfg, d),
                                   delta=0.5)                          # quiet part untouched
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
