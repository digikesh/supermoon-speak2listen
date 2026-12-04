import os
import shutil
import subprocess
import sys
import tempfile
import time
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
    def test_thocks_are_low_and_immediate(self):
        for down in (True, False):
            x = synth.thock(down, seed=3)
            self.assertLess(centroid(x), 900)
            e = np.cumsum(x ** 2) / np.sum(x ** 2)
            self.assertGreater(e[int(0.03 * RATE)], 0.6)   # most energy in the first 30 ms
            self.assertGreater(np.max(np.abs(x[:int(0.004 * RATE)])), 0.3)  # hits at once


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

    def test_play_gain_times_and_kill_fade(self):
        m = mixer.Mixer("null")
        p = self.wav("one.wav", np.ones(RATE) * 0.5)
        m.voices.append(mixer.Voice(mixer.load(p), mixer.db(-6.0)))
        a = np.frombuffer(m.mix_block(), dtype="<i2") / 32768
        self.assertAlmostEqual(float(a.mean()), 0.25, delta=0.01)      # the gain offset
        h = mixer.Voice(np.ones(RATE, dtype=np.float32) * 0.2)
        self.assertIsNone(h.started)
        t0 = time.monotonic()
        m.voices = [h]
        m.mix_block()
        self.assertGreaterEqual(h.started, t0)                           # reported start
        h.kill(fade_s=0.05)                                              # a slower fade
        blocks = 0
        while h.poll() is None:
            m.mix_block()
            blocks += 1
        self.assertEqual(blocks, 5)                                      # 50 ms of fade
        self.assertGreaterEqual(h.ended, h.started)

    def test_murmur_layer_loops_crossfades_and_stops(self):
        t = np.arange(RATE * 4) / RATE
        a = self.wav("a.wav", np.sin(2 * np.pi * 300 * t) * 0.3)
        b = self.wav("b.wav", np.sin(2 * np.pi * 700 * t) * 0.3)

        def level(x, hz):
            x = np.frombuffer(x, dtype="<i2") / 32768
            return abs(np.dot(x, np.exp(-2j * np.pi * hz * np.arange(len(x)) / RATE))) / len(x)

        m = mixer.Mixer("null")
        m.murmur_bed([a, b], start_s=0.5, xfade_s=0.5)
        self.assertLess(self.rms(m.mix_block()), 1e-4)                   # silent until a gain
        m.murmur_gain(-6.0, ramp_s=0.1)
        for _ in range(20):
            m.mix_block()
        blk = b"".join(m.mix_block() for _ in range(10))
        self.assertAlmostEqual(self.rms(blk), 0.3 / np.sqrt(2) * 0.5, delta=0.01)
        self.assertGreater(level(blk, 300), 10 * level(blk, 700))
        for _ in range(350):                                             # past the end of a
            m.mix_block()
        blk = b"".join(m.mix_block() for _ in range(10))
        self.assertGreater(level(blk, 700), 10 * level(blk, 300))        # now on bed b
        self.assertGreater(self.rms(blk), 0.08)                          # no gap at the seam
        m.murmur_stop(fade_s=0.1)
        for _ in range(12):
            m.mix_block()
        self.assertEqual(self.rms(m.mix_block()), 0.0)
        self.assertEqual(m.beds, [])

    def test_echo_layer_reads_the_mic_pipe(self):
        class Half:                      # stands in for s2l.echo.Echo
            trips = 0

            def process(self, x, speaking=None):
                return x * 0.5

        m = mixer.Mixer("null")
        r, w = os.pipe()
        m.live(r, 48000)
        m.echo = Half()
        t = np.arange(48000 // 2) / 48000
        tone = np.sin(2 * np.pi * 1000 * t) * 0.4 + np.sin(2 * np.pi * 15000 * t) * 0.4
        out = []
        for i in range(0, len(tone), 960):                               # 20 ms bursts
            os.write(w, (tone[i:i + 960] * 32767).astype("<i2").tobytes())
            out += [m.mix_block(), m.mix_block()]
        x = np.frombuffer(b"".join(out[10:]), dtype="<i2") / 32768
        s = np.abs(np.fft.rfft(x))
        f = np.fft.rfftfreq(len(x), 1 / RATE)
        k1 = s[np.argmin(abs(f - 1000))]
        self.assertAlmostEqual(k1 / len(x) * 2, 0.2, delta=0.03)        # 1 kHz, halved
        self.assertLess(s[np.argmin(abs(f - 9000))], k1 / 100)           # 15 kHz not aliased
        os.close(w)
        for _ in range(5):
            m.mix_block()
        self.assertIsNone(m.mic_fd)                                      # EOF closes it

    def test_echo_gain_before_the_mic_pipe_is_kept(self):
        """The engine fades the echo in, then the first mic audio arrives. That gain must
        not be lost (it was, on the first ending after every restart)."""
        from s2l import config
        cfg = config.load(None)
        cfg["echo"].update(coupling_db=-30.0, gate_db=-60.0, speech_ref_db=-30.0,
                           level_db=-24.0, max_db=-12.0)
        m = mixer.Mixer("null", cfg=cfg)
        m.echo_reset()
        m.echo_gain(0.0, 0.05)               # before live(), as the engine does it
        r, w = os.pipe()
        m.live(r, 48000)
        self.assertIsNotNone(m.echo)
        t = np.arange(48000) / 48000
        tone = np.sin(2 * np.pi * 800 * t) * 0.05
        out = []
        for i in range(0, len(tone), 960):
            os.write(w, (tone[i:i + 960] * 32767).astype("<i2").tobytes())
            out += [m.mix_block(), m.mix_block()]
        self.assertGreater(self.rms(b"".join(out[40:])), 0.0)
        os.close(w)

    def test_echo_off_or_missing_is_silent(self):
        from s2l import config
        m = mixer.Mixer("null", cfg=config.load(None))   # echo not measured: refuses to run
        r, w = os.pipe()
        m.live(r, 24000)
        self.assertIsNone(m.echo)
        os.write(w, (np.ones(4800) * 9000).astype("<i2").tobytes())
        self.assertEqual(self.rms(b"".join(m.mix_block() for _ in range(30))), 0.0)
        os.close(w)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("python3"), "linux")
    def test_client_passes_the_mic_pipe_to_the_mixer_process(self):
        from s2l import config, echo
        cfg = config.load(None)
        cfg.setdefault("echo", {}).update(enabled=True, coupling_db=-40.0)
        if not echo.Echo(cfg, RATE).enabled():
            self.skipTest("echo refuses this config")
        out = self.d / "out.raw"
        pace = ("import sys,time\nf=open(sys.argv[1],'wb')\nt=time.monotonic()\n"
                "while True:\n d=sys.stdin.buffer.read(480)\n if not d: break\n"
                " f.write(d); f.flush(); t+=0.01; time.sleep(max(0,t-time.monotonic()))\n")
        c = mixer.MixerClient(device="null", sink_cmd=["python3", "-c", pace, str(out)],
                              cfg=cfg, lead_ms=20)
        try:
            r, w = os.pipe()
            self.assertTrue(c.live(r, 24000))
            os.close(r)
            c.echo_speaking(True)
            c.echo_gain(0.0, 0.0)
            time.sleep(0.3)
            n0 = out.stat().st_size if out.exists() else 0
            t = np.arange(RATE // 50) / RATE
            blk = (np.sin(2 * np.pi * 800 * t) * 0.3 * 32767).astype("<i2").tobytes()
            for _ in range(60):                                          # 1.2 s of speech
                os.write(w, blk)
                time.sleep(0.02)
            time.sleep(0.5)
            x = np.frombuffer(out.read_bytes()[n0 // 2 * 2:], dtype="<i2") / 32768
            self.assertGreater(np.sqrt(np.mean(x ** 2)), 0.003)         # the echo came back
            os.close(w)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()


class ScapeTests(unittest.TestCase):
    def bank(self):
        rng = np.random.default_rng(2)
        b = {"bed": [synth.seamless(synth.bandnoise(RATE * 9, 300, 3000, rng) * 0.05)]}
        for root, freqs in synth.DRONE_ROOTS.items():
            b[f"drone_{root}"] = [synth.drone_loop(f, 3.0 + i, seed=i) * 0.02
                                  for i, f in enumerate(freqs)]
        for kind in ("note", "twig", "crow", "growl", "relay", "crackle"):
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
        self.assertNotIn("murmur", fired)                                 # crosstalk guest is off
        self.assertFalse(any(k == "murmur" for f in __import__("s2l.scape").scape.FAMILIES.values()
                             for k, *_ in f))
        self.assertNotIn("murmur", synth.BANK)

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
