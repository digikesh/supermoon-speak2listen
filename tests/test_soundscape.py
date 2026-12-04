import random

import numpy as np
import shutil
import tempfile
import unittest
from pathlib import Path

from s2l import config, process
from s2l import soundscape as sc
from s2l.audio import wav_duration
from tests.util import write_wav


class SoundscapeTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = config.load(None)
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

    def test_voice_layer_adds_a_tail_and_hits_voice_level(self):
        src = write_wav(self.d / "v.wav", [(0.2, None), (1.5, -18), (0.2, None)], rate=24000)
        out = sc.voice(src, self.d / "vo.wav", self.cfg, self.tmp)
        self.assertGreater(wav_duration(out), wav_duration(src) + 0.8)   # reverb tail
        self.assertAlmostEqual(self.heard(out), self.cfg["mix"]["voice_db"], delta=1.0)

    def test_echo_decay_falls_off_steeply(self):
        from s2l.mixer import load
        src = write_wav(self.d / "steady.wav", [(6.0, -20)], rate=24000)
        sc.decay(src, -30.0)
        x = load(src)
        rms = lambda a: np.sqrt(np.mean(a ** 2))
        head, mid, tail = rms(x[:12000]), rms(x[len(x) // 2 - 6000:len(x) // 2 + 6000]), rms(x[-12000:])
        self.assertAlmostEqual(20 * np.log10(mid / head), -13.6, delta=2.5)   # already well down
        self.assertLess(20 * np.log10(tail / head), -27)                      # nearly gone

    def _kit(self):
        """A fake sound-design folder + dry prompts."""
        kit = self.d / "kit"
        (kit / "alt").mkdir(parents=True)
        for cid, _ in sc.CUES.values():
            write_wav(kit / f"{cid}.wav", [(0.6, -12)], rate=24000)
        write_wav(kit / "alt" / "success_B.wav", [(0.8, -30)], rate=24000)
        assets = self.d / "assets"
        assets.mkdir()
        write_wav(assets / "intro.wav", [(0.2, None), (2.0, -14), (0.2, None)], rate=24000)
        write_wav(assets / "outro.wav", [(0.2, None), (1.0, -30), (0.2, None)], rate=24000)
        return kit, assets

    def test_build_levels_every_role_and_skips_unchanged(self):
        kit, assets = self._kit()
        old = sc.SOUNDDESIGN
        sc.SOUNDDESIGN = kit
        try:
            mix = sc.build(assets, self.cfg)
            mx = self.cfg["mix"]
            self.assertAlmostEqual(self.heard(mix / "tone_ready.wav"), mx["cue_db"], delta=1.0)
            self.assertAlmostEqual(self.heard(mix / "success.wav"), mx["cue_db"], delta=1.0)  # B take
            self.assertAlmostEqual(self.heard(mix / "void_wait.wav"), mx["bed_db"], delta=1.0)
            self.assertAlmostEqual(self.heard(mix / "parked.wav"), mx["park_db"], delta=1.0)
            # outro = received cue + the voice; intro has its bed under it
            self.assertGreater(wav_duration(mix / "outro.wav"), wav_duration(assets / "outro.wav") + 0.5)
            self.assertAlmostEqual(self.heard(mix / "intro.wav"), mx["voice_db"], delta=1.5)
            t0 = (mix / "intro.wav").stat().st_mtime_ns
            sc.build(assets, self.cfg)                       # nothing changed: no rebuild
            self.assertEqual((mix / "intro.wav").stat().st_mtime_ns, t0)
            self.cfg["sound"]["enabled"] = False             # off: back to plain assets
            self.assertIsNone(sc.build(assets, self.cfg))
            self.assertFalse(mix.exists())
        finally:
            sc.SOUNDDESIGN = old

    def test_messages_at_any_level_play_at_one_loudness(self):
        kit, assets = self._kit()
        old = sc.SOUNDDESIGN
        sc.SOUNDDESIGN = kit
        try:
            sc.build(assets, self.cfg)
            rng = random.Random(1)
            replies, echoes = [], []
            for i, db in enumerate((-12, -34)):   # a loud and a legacy quiet message
                msg = write_wav(self.d / f"msg{i}.wav", [(0.3, None), (6.0, db), (0.3, None)],
                                rate=24000)
                out = self.tmp / f"r{i}.wav"
                process.render_reply(msg, out, self.cfg, assets, rng)
                replies.append(self.heard(out))
                out = self.tmp / f"e{i}.wav"
                process.render_echo(msg, out, self.cfg, assets, rng)
                echoes.append(self.heard(out))
            self.assertLess(max(replies) - min(replies), 2.0, replies)
            self.assertLess(max(echoes) - min(echoes), 2.0, echoes)
            self.assertLess(max(echoes), min(replies) + 1.0)     # echoes (unused now) no louder
            for f in self.tmp.glob("[re]?.wav"):   # bed + cue mixed in: still under the ceiling
                self.assertLessEqual(sc.peak_db(f), self.cfg["mix"]["peak_db"] + 0.3, f.name)
        finally:
            sc.SOUNDDESIGN = old


if __name__ == "__main__":
    unittest.main()


class CapTests(unittest.TestCase):
    def test_never_louder_than_the_cap(self):
        import shutil as _sh
        if not _sh.which("sox"):
            self.skipTest("sox")
        from s2l import config, soundscape as sc, synth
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
            _sh.rmtree(d, ignore_errors=True)
