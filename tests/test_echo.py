"""The echo: exact delay, band-pass, speech gate, and that it cannot run away."""
import unittest

import numpy as np

from s2l import echo

RATE = 24000
BLOCK = 256


def cfg(coupling_db=-30.0, **kw):
    e = {"coupling_db": coupling_db, "void": False}   # the plain copy; Void tests below
    e.update(kw)
    return {"echo": e, "hook": {"close_db": -38.0}}


def db(x):
    p = float(np.mean(np.square(x, dtype=np.float64))) if len(x) else 0.0
    return 10 * np.log10(p) if p > 1e-14 else -140.0


def noise(seconds, level_db, seed=1):
    x = np.random.default_rng(seed).standard_normal(int(seconds * RATE))
    return (x * 10 ** (level_db / 20)).astype(np.float32)


def run(e, mic, speaking=None):
    out = [e.process(mic[i:i + BLOCK], speaking) for i in range(0, len(mic), BLOCK)]
    return np.concatenate(out)


def loop(e, seconds, coupling_db, burst):
    """Earpiece -> mic through the air at coupling_db (one block of acoustic delay),
    plus a burst of 'speech' at the start. Returns the echo output."""
    k = 10 ** (coupling_db / 20)
    last = np.zeros(BLOCK, np.float32)
    outs = []
    for b in range(int(seconds * RATE) // BLOCK):
        mic = last * k
        a = b * BLOCK
        if a < len(burst):
            seg = burst[a:a + BLOCK]
            mic[:len(seg)] += seg
        last = e.process(mic)
        outs.append(last)
    return np.concatenate(outs)


class EchoTests(unittest.TestCase):
    def test_off_until_coupling_measured_and_loop_safe(self):
        self.assertFalse(echo.Echo(cfg(-99.0), RATE).enabled())
        self.assertTrue(echo.Echo(cfg(-30.0), RATE).enabled())
        self.assertTrue(echo.Echo(cfg(8.0), RATE).enabled())      # loop -14 + 8 = -6
        self.assertFalse(echo.Echo(cfg(10.0), RATE).enabled())    # loop -4: refused
        self.assertFalse(echo.Echo(cfg(-30.0, enabled=False), RATE).enabled())
        off = echo.Echo(cfg(-99.0), RATE)
        off.set_gain(0.0)
        self.assertEqual(np.abs(run(off, noise(1, -20))).max(), 0.0)

    def test_delay_is_exact(self):
        e = echo.Echo(cfg(), RATE)
        e.set_gain(0.0)
        mic = noise(2.0, -20)
        out = run(e, mic)
        want = round((0.400 - 0.120) * RATE)
        lags = np.arange(want - 400, want + 400)
        xc = [np.dot(out[lag:], mic[:len(mic) - lag]) for lag in lags]
        self.assertEqual(int(lags[int(np.argmax(xc))]), want)

    def test_bandpass_cuts_100hz_and_6khz(self):
        h = echo.bandpass(RATE, 300, 3000)
        t = np.arange(RATE) / RATE

        def gain(f):
            y = np.convolve(np.sin(2 * np.pi * f * t), h, mode="valid")
            return db(y[1000:])

        ref = gain(1000)
        self.assertLess(gain(100), ref - 40)
        self.assertLess(gain(6000), ref - 40)
        self.assertGreater(ref, db(np.sin(2 * np.pi * 1000 * t)) - 1)

    def test_ordinary_speech_comes_back_at_level(self):
        e = echo.Echo(cfg(), RATE)
        e.set_gain(0.0)
        t = np.arange(3 * RATE) / RATE
        tone = (np.sin(2 * np.pi * 1000 * t) * np.sqrt(2) * 0.1).astype(np.float32)  # -20
        out = run(e, tone)
        self.assertAlmostEqual(db(out[RATE:]), -34.0, delta=0.5)   # level_db

    def test_gate_passes_nothing_without_speech(self):
        e = echo.Echo(cfg(), RATE)
        e.set_gain(0.0)
        self.assertEqual(np.abs(run(e, noise(2.0, -55))).max(), 0.0)   # room noise
        e2 = echo.Echo(cfg(), RATE)
        e2.set_gain(0.0)
        self.assertEqual(np.abs(run(e2, noise(2.0, -20), speaking=False)).max(), 0.0)

    def test_fade_in_and_mute(self):
        e = echo.Echo(cfg(), RATE)
        e.set_gain(0.0, ramp_s=2.0)
        out = run(e, noise(3.0, -20))
        self.assertLess(db(out[int(0.3 * RATE):int(0.6 * RATE)]),
                        db(out[int(2.5 * RATE):]) - 6)
        e.mute(0.05)
        out = run(e, noise(0.5, -20, seed=2))
        self.assertEqual(np.abs(out[int(0.1 * RATE):]).max(), 0.0)

    def test_loop_at_configured_margin_decays(self):
        e = echo.Echo(cfg(8.0), RATE)          # loop gain exactly -6 dB
        self.assertTrue(e.enabled())
        e.set_gain(0.0)
        out = loop(e, 6.0, 8.0, noise(0.3, -20))
        early = db(out[int(0.25 * RATE):int(0.65 * RATE)])
        self.assertLess(db(out[int(4 * RATE):]), early - 40)
        self.assertFalse(e.tripped)

    def test_runaway_loop_trips_watchdog_and_mutes(self):
        e = echo.Echo(cfg(-30.0), RATE)        # configured as safe...
        e.set_gain(0.0)
        out = loop(e, 6.0, 20.0, noise(0.3, -20))   # ...but held so the loop is +6 dB
        self.assertGreaterEqual(e.trips, 1)
        self.assertTrue(e.tripped)
        self.assertLessEqual(db(out[:int(4 * RATE)]), -28.0 + 0.5)   # ceiling held
        self.assertEqual(np.abs(out[-BLOCK * 10:]).max(), 0.0)       # muted now



class VoidTests(unittest.TestCase):
    """The void: repeats and a tail, by partitioned FFT convolution."""

    def test_convolver_matches_plain_convolution(self):
        rng = np.random.default_rng(3)
        ir = rng.standard_normal(5000).astype(np.float32)
        x = rng.standard_normal(9000).astype(np.float32)
        c = echo.Convolver(ir, block=256)
        sizes = [100, 480, 7, 1024, 256, 3000]
        out, i = [], 0
        for n in sizes * 3:
            out.append(c.process(x[i:i + n]))
            i += n
            if i >= len(x):
                break
        y = np.concatenate(out)
        want = np.convolve(x[:len(y)], ir)[:len(y)]
        want = np.concatenate([np.zeros(256, np.float32), want])[:len(y)]   # its latency
        self.assertLess(np.max(np.abs(y - want)), 1e-3)

    def test_ir_is_normalised_and_falls_away(self):
        h = echo.void_ir(RATE, echo.DEFAULTS)
        self.assertAlmostEqual(float(np.sum(h.astype(np.float64) ** 2)), 1.0, places=4)
        q = len(h) // 4
        e = [db(h[i * q:(i + 1) * q]) for i in range(4)]
        self.assertEqual(e, sorted(e, reverse=True))          # each quarter quieter

    def test_first_echo_still_lands_on_the_delay(self):
        e = echo.Echo(cfg(void=True), RATE)
        e.set_gain(0.0)
        click = np.zeros(int(1.5 * RATE), np.float32)
        click[:240] = noise(0.01, -10)
        out = run(e, click, speaking=True)
        onset = int(np.argmax(np.abs(out) > np.abs(out).max() * 0.1)) / RATE
        d = (e.c["delay_ms"] - e.c["path_latency_ms"]) / 1000
        self.assertAlmostEqual(onset, d, delta=0.03)

    def test_void_rings_on_after_the_word(self):
        e = echo.Echo(cfg(void=True), RATE)
        e.set_gain(0.0)
        word = np.concatenate([noise(0.5, -20), np.zeros(int(4 * RATE), np.float32)])
        out = run(e, word, speaking=None)
        late = out[int(2.0 * RATE):int(3.0 * RATE)]       # well after the plain copy
        self.assertGreater(db(late), -80)
        self.assertEqual(e.trips, 0)                         # a tail is not feedback

    def test_void_loop_at_margin_still_decays(self):
        e = echo.Echo(cfg(8.0, void=True), RATE)
        e.set_gain(0.0)
        out = loop(e, 12.0, 8.0, noise(0.5, -20))
        self.assertLess(db(out[-RATE:]), db(out[RATE:2 * RATE]) - 10)


if __name__ == "__main__":
    unittest.main()
