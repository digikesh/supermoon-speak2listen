import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from s2l import mixer, synth
from s2l.mixer import BLOCK, RATE


def centroid(x):
    s = np.abs(np.fft.rfft(x))
    f = np.fft.rfftfreq(len(x), 1 / RATE)
    band = f > 180          # what the earpiece reproduces at all
    return float((s[band] * f[band]).sum() / s[band].sum())


class SynthTests(unittest.TestCase):
    def test_tones_are_deep(self):
        for name, fn in synth.TONES.items():
            x = fn()
            self.assertLess(centroid(x), 750, name)      # old beeps: 880-1568 Hz sines
            self.assertGreater(len(x) / RATE, 1.2, name)  # droney, not a blip

    def test_thocks_are_low_and_immediate(self):
        for down in (True, False):
            x = synth.thock(down, seed=3)
            self.assertLess(centroid(x), 900)
            e = np.cumsum(x ** 2) / np.sum(x ** 2)
            self.assertGreater(e[int(0.03 * RATE)], 0.6)   # most energy in the first 30 ms
            self.assertGreater(np.max(np.abs(x[:int(0.004 * RATE)])), 0.3)  # hits at once

    def test_ambience_never_drops_out_and_loops(self):
        rng = np.random.default_rng(0)
        tex = [synth.bandnoise(RATE * 7, 300, 3000, rng) * 0.1]
        x = synth.ambience(40, tex)
        self.assertAlmostEqual(len(x) / RATE, 40, delta=0.01)
        fr = np.sqrt(np.mean(x[:len(x) // 1200 * 1200].reshape(-1, 1200) ** 2, axis=1))
        med = np.median(fr)
        self.assertGreater(fr.min(), med * 10 ** (-12 / 20))  # never dips >12 dB: no silence
        jump = abs(x[-1] - x[0])
        self.assertLess(jump, 6 * np.std(np.diff(x)))       # loop seam like any sample step


class MixerTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def wav(self, name, x):
        return synth.write(self.d / name, x)

    def rms(self, b):
        a = np.frombuffer(b, dtype="<i2").astype(float) / 32768
        return np.sqrt(np.mean(a ** 2))

    def test_layers(self):
        rng = np.random.default_rng(1)
        amb = self.wav("amb.wav", synth.bandnoise(RATE, 300, 3000, rng) * 0.05)
        voice = self.wav("v.wav", np.sin(np.arange(RATE // 5) * 0.1) * 0.3)
        m = mixer.Mixer("null", duck_db=-10)
        m.set_ambience(amb, 0, fade_s=0.05)
        for _ in range(20):
            m.mix_block()
        base = self.rms(m.mix_block())
        self.assertGreater(base, 0.02)                        # the line is open
        h = mixer.Voice(mixer.load(voice), duck=True)
        m.voices.append(h)
        for _ in range(int(0.2 * RATE / BLOCK) + 2):
            m.mix_block()
        self.assertEqual(h.poll(), 0)                         # played to the end
        m.voices.append(mixer.Voice(np.zeros(RATE, dtype=np.float32), duck=True))
        for _ in range(30):
            m.mix_block()
        self.assertLess(self.rms(m.mix_block()), base * 0.5)  # ducked under a voice
        m.voices.clear()
        for _ in range(100):
            m.mix_block()
        self.assertGreater(self.rms(m.mix_block()), base * 0.8)  # back up after
        m.set_ambience_level(-12, fade_s=0.05)
        for _ in range(10):
            m.mix_block()
        self.assertLess(self.rms(m.mix_block()), base * 0.4)  # lowered while recording
        th = self.wav("t.wav", synth.thock(True))
        m.trigger(th)
        self.assertGreater(self.rms(m.mix_block()), base)     # the thock is in the NEXT block

    def test_rest_fades_out_pauses_the_scape_and_wakes(self):
        rng = np.random.default_rng(3)
        amb = self.wav("amb.wav", synth.bandnoise(RATE, 300, 3000, rng) * 0.05)
        m = mixer.Mixer("null")
        m.set_ambience(amb, 0, fade_s=0.05)
        for _ in range(20):
            m.mix_block()
        base = self.rms(m.mix_block())
        m.set_rest(True, fade_s=0.1)
        for _ in range(12):
            m.mix_block()
        self.assertTrue(m.resting())
        pos = m.loops[0].pos
        silent = m.mix_block()
        self.assertEqual(self.rms(silent), 0.0)                  # the line is quiet
        self.assertEqual(m.loops[0].pos, pos)                    # and not rendering
        m.trigger(self.wav("t.wav", synth.thock(True)))
        self.assertGreater(self.rms(m.mix_block()), 0.01)        # a thock still plays
        m.set_rest(False, fade_s=0.1)
        for _ in range(15):
            m.mix_block()
        self.assertFalse(m.resting())
        self.assertGreater(self.rms(m.mix_block()), base * 0.8)  # awake again

    def test_kill_fades_and_finishes(self):
        m = mixer.Mixer("null")
        h = mixer.Voice(np.ones(RATE, dtype=np.float32) * 0.2)
        m.voices.append(h)
        m.mix_block()
        h.kill()
        for _ in range(3):
            m.mix_block()
        self.assertEqual(h.poll(), 0)


if __name__ == "__main__":
    unittest.main()


class ScapeTests(unittest.TestCase):
    def bank(self):
        rng = np.random.default_rng(2)
        b = {"bed": [synth.seamless(synth.bandnoise(RATE * 9, 300, 3000, rng) * 0.05)]}
        for root, freqs in synth.DRONE_ROOTS.items():
            b[f"drone_{root}"] = [synth.drone_loop(f, 3.0 + i, seed=i) * 0.02
                                  for i, f in enumerate(freqs)]
        for kind in ("note", "twig", "crow", "growl", "murmur", "relay", "crackle"):
            b[kind] = [np.ones(RATE // 2, dtype=np.float32) * 0.05 for _ in range(3)]
        return {k: [np.asarray(x, dtype=np.float32) for x in v] for k, v in b.items()}

    def test_live_scape_is_never_silent_and_keeps_changing(self):
        from s2l.scape import Scape
        s = Scape(self.bank(), seed=4, hold=(20, 30), gap=(5, 8), move=(60, 90))
        x = np.concatenate([s.render(BLOCK) for _ in range(int(400 * RATE / BLOCK))])
        fr = np.sqrt(np.mean(x[:len(x) // 1200 * 1200].reshape(-1, 1200) ** 2, axis=1))
        self.assertGreater(fr.min(), np.median(fr) * 10 ** (-12 / 20))   # never drops out
        guests = [w[1:] for _, w in s.log if w.startswith("+")]
        self.assertGreaterEqual(len(set(guests)), 3)                     # sections rotate
        self.assertTrue(all(a != b for a, b in zip(guests, guests[1:])))  # never twice running
        self.assertTrue(any(w.startswith("root") for _, w in s.log))      # the root moves
        fired = [w for _, w in s.log if not w[0] in "+-r"]
        self.assertGreater(len(fired), 20)
        self.assertIn("crackle", fired)

    def test_loops_are_seamless(self):
        for x in (synth.drone_loop(synth.D3, 5.0, seed=1),
                  synth.seamless(synth.bandnoise(RATE * 8, 300, 3000, np.random.default_rng(1)))):
            step = np.std(np.diff(x))
            self.assertLess(abs(x[0] - x[-1]), 5 * step)

    def test_creatures_stay_out_of_the_harsh_highs(self):
        for name, fn, top in (("growl", synth.growl, 700), ("crow", synth.crow, 1400),
                              ("twig", synth.twig, 2200)):
            for seed in range(3):
                self.assertLess(centroid(fn(seed)), top, f"{name} {seed}")
