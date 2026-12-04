"""Prosody: YIN pitch, final pitch movement, filler measure, per-visitor statistics."""
import unittest

import numpy as np

from s2l.prosody import Prosody, yin

RATE = 16000
CHUNK = 512


def tone(freqs, amp=0.2, harmonics=(1,)):
    """A tone following the per-sample frequency track `freqs` (Hz), made of the given
    harmonic numbers with falling amplitude."""
    phase = 2 * np.pi * np.cumsum(freqs) / RATE
    x = sum(np.sin(h * phase) / h for h in harmonics)
    return (amp * x / np.max(np.abs(x))).astype(np.float32)


def steady(f, secs, **kw):
    return tone(np.full(int(secs * RATE), float(f)), **kw)


def glide(f0, semitones, secs, **kw):
    n = int(secs * RATE)
    return tone(f0 * 2 ** (np.linspace(0, semitones, n) / 12), **kw)


def feed(p, x, t0=0.0, speaking=True):
    """Feed x in 32 ms chunks; returns the time at the end."""
    t = t0
    for i in range(0, len(x) - CHUNK + 1, CHUNK):
        t += CHUNK / RATE
        p.update(t, x[i:i + CHUNK], speaking)
    return t


def frames_of(x, win=640, hop=160):
    return np.stack([x[i:i + win] for i in range(0, len(x) - win, hop)])


VOICE = (1, 2, 3, 4, 5, 6)           # a buzzy, voice-like harmonic tone
PHONE = (3, 4, 5, 6, 7, 8, 9, 10)    # the same with the fundamental (and 2nd) filtered out


class Yin(unittest.TestCase):
    def test_sine_tones(self):
        for f in (80, 120, 180, 250, 350):
            hz = np.nanmedian(yin(frames_of(steady(f, 0.3)), RATE))
            self.assertAlmostEqual(hz, f, delta=f * 0.02, msg=f)

    def test_missing_fundamental(self):
        # telephone band: nothing below 300 Hz, yet the period is still 1/f0
        for f in (100, 120, 150):
            x = steady(f, 0.3, harmonics=PHONE)
            hz = yin(frames_of(x), RATE)
            self.assertGreater(np.mean(~np.isnan(hz)), 0.9)
            self.assertAlmostEqual(np.nanmedian(hz), f, delta=f * 0.02, msg=f)

    def test_noise_is_unvoiced(self):
        x = np.random.default_rng(1).normal(0, 0.1, RATE // 2)
        hz = yin(frames_of(x), RATE)
        self.assertLess(np.mean(~np.isnan(hz)), 0.2)


class Cues(unittest.TestCase):
    def test_rising_glide_is_a_move(self):
        p = Prosody()
        x = np.concatenate([steady(130, 1.0, harmonics=VOICE),
                            glide(130, 3, 0.3, harmonics=VOICE)])
        feed(p, x)
        self.assertGreaterEqual(p.phrase_end_cues()["pitch_move_st"], 2.0)

    def test_falling_glide_is_a_move(self):
        p = Prosody()
        x = np.concatenate([steady(150, 1.0, harmonics=PHONE),
                            glide(150, -3, 0.3, harmonics=PHONE)])
        feed(p, x)
        self.assertLessEqual(p.phrase_end_cues()["pitch_move_st"], -2.0)

    def test_flat_tone_no_move(self):
        p = Prosody()
        feed(p, steady(130, 1.3, harmonics=VOICE))
        self.assertLess(abs(p.phrase_end_cues()["pitch_move_st"]), 0.5)

    def test_steady_vowel_is_filler(self):
        p = Prosody()
        t = feed(p, glide(160, -2, 0.8, harmonics=VOICE))
        feed(p, steady(160 * 2 ** (-2 / 12), 0.5, harmonics=VOICE), t)   # "...uhhh"
        self.assertTrue(p.phrase_end_cues()["filler"])

    def test_falling_end_is_not_filler(self):
        p = Prosody()
        x = np.concatenate([steady(160, 0.8, harmonics=VOICE),
                            glide(160, -4, 0.35, harmonics=VOICE)])
        feed(p, x)
        self.assertFalse(p.phrase_end_cues()["filler"])

    def test_cues_ignore_trailing_silence(self):
        p = Prosody()
        x = np.concatenate([steady(130, 1.0, harmonics=VOICE),
                            glide(130, 3, 0.3, harmonics=VOICE)])
        t = feed(p, x)
        feed(p, np.zeros(int(0.25 * RATE), np.float32), t, speaking=False)
        self.assertGreaterEqual(p.phrase_end_cues()["pitch_move_st"], 2.0)

    def test_low_pitch_stretch(self):
        p = Prosody()
        t = 0.0
        for f in (150, 170, 140, 160, 180, 150, 165):        # 3.5 s of ordinary voice
            t = feed(p, steady(f, 0.5, harmonics=VOICE), t)
        feed(p, steady(110, 0.25, harmonics=VOICE), t)       # a low dip at the end
        self.assertGreaterEqual(p.phrase_end_cues()["low_pitch_ms"], 110)

    def test_loudness_relative_to_visitor(self):
        p = Prosody()
        t = feed(p, steady(150, 3.0, amp=0.05, harmonics=VOICE))
        feed(p, steady(150, 0.6, amp=0.3, harmonics=VOICE), t)
        c = p.phrase_end_cues()
        self.assertGreater(c["loud_z"], 1.0)
        self.assertGreater(c["rel_db"], 6.0)
        q = Prosody()
        t = feed(q, steady(150, 3.0, amp=0.2, harmonics=VOICE))
        feed(q, steady(150, 0.6, amp=0.03, harmonics=VOICE), t)
        self.assertLess(q.phrase_end_cues()["rel_db"], -6.0)


class Stats(unittest.TestCase):
    def test_stats_are_per_session(self):
        p = Prosody()
        feed(p, steady(200, 1.0, harmonics=VOICE))
        self.assertAlmostEqual(p.stats()["median_pitch_hz"], 200, delta=4)
        p.reset()
        self.assertIsNone(p.stats()["median_pitch_hz"])
        feed(p, steady(100, 1.0, harmonics=VOICE))
        self.assertAlmostEqual(p.stats()["median_pitch_hz"], 100, delta=2)
        other = Prosody()
        self.assertIsNone(other.stats()["median_pitch_hz"])

    def test_not_speaking_stays_out_of_stats(self):
        p = Prosody()
        feed(p, steady(200, 1.0, amp=0.5, harmonics=VOICE), speaking=False)
        s = p.stats()
        self.assertIsNone(s["median_pitch_hz"])
        self.assertIsNone(s["median_db"])
        self.assertIsNone(p.phrase_end_cues()["level_db"])


if __name__ == "__main__":
    unittest.main()
