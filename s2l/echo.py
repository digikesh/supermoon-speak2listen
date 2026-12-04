"""The visitor's own voice, coming back faint and late (brief section 6.1, 6.2).

numpy only, no I/O: the mixer feeds mic blocks in and plays what comes out.

    mic -> band-pass (FIR) -> speech gate -> echo suppressor -> delay line
        -> the void (convolution) -> gain (with ramps) -> ceiling -> out

The void: each word comes back as a handful of diffuse repeats, each softer, darker and
more smeared than the last, over a long reverb tail, so it sounds like the voice falling
away into a large dark space instead of one plain copy. It is one fixed impulse response,
applied by uniformly partitioned FFT convolution (cheap enough for a Pi 4), and still
feed-forward: no feedback inside it.

Feed-forward only: the delay line has no internal feedback, one word in, one copy out.
A loop can only form through the air (earpiece -> mic), and enabled() refuses to run
unless the configured gain plus the measured worst-case coupling stays at or under
-loop_margin_db. The watchdog is the last guard if the handset is held some new way.

The mic block must already be at `rate` (the mixer's rate), float, mono, -1..1.
"""
import logging
import math

import numpy as np

log = logging.getLogger("s2l.echo")

DEFAULTS = {"enabled": True, "delay_ms": 400, "path_latency_ms": 120,
            "band_hz": [300, 3000], "level_db": -34.0, "max_db": -28.0,
            "fade_in_s": 30.0, "coupling_db": -99.0, "loop_margin_db": 6.0,
            # mic level of ordinary speech (band-passed): sets the path gain, so that
            # ordinary speech comes back at level_db. -20 gives the brief's ~-14 dB path
            "speech_ref_db": -20.0,
            # mic level that counts as the visitor speaking at the handset ([hook] close_db)
            "gate_db": None,
            # the void (see the module notes). void = false: one plain copy, as before
            "void": True,
            "void_taps_s": [0.0, 0.62, 1.38, 2.3, 3.4],     # repeats, after delay_ms
            "void_taps_db": [-3.0, -8.0, -13.0, -19.0, -26.0],
            "void_dry_db": -14.0,      # how much of the plain voice stays in the first repeat
            "void_tail_db": -9.0,      # the long diffuse tail under the repeats
            "void_rt60_s": 3.6,        # how long that tail takes to die away (-60 dB)
            "void_seed": 7}

VOID_BLOCK = 1024     # convolution partition (samples): 43 ms at 24 kHz, taken off the delay

GATE_OPEN_S = 0.02
GATE_CLOSE_S = 0.15
SUPPRESS_DB = -12.0
GUARD_DB = -40.0      # watchdog: output above this ...
GUARD_S = 3.0         # ... this long while nobody is speaking
GUARD_MUTE_S = 5.0
GUARD_FADE_S = 5.0
GUARD_MAX_TRIPS = 3   # then off for the rest of the session


def _db(x):
    """RMS level of a block in dBFS (-120 for silence)."""
    if len(x) == 0:
        return -120.0
    p = float(np.mean(np.square(x, dtype=np.float64)))
    return 10 * math.log10(p) if p > 1e-12 else -120.0


def bandpass(rate, lo, hi, taps=None):
    """Linear-phase FIR band-pass (windowed sinc, Blackman). Odd length."""
    n = taps or (int(rate * 0.021) | 1)   # ~21 ms: 100 Hz is well into the stopband
    m = np.arange(n) - (n - 1) / 2

    def lowpass(fc):
        return 2 * fc / rate * np.sinc(2 * fc / rate * m)

    h = (lowpass(hi) - lowpass(lo)) * np.blackman(n)
    return h.astype(np.float32)


def _onepole_lp(x, fc, rate):
    """One-pole low-pass (forward only). Used to build the impulse response, not live."""
    a = math.exp(-2 * math.pi * fc / rate)
    y = np.empty_like(x)
    acc = 0.0
    for i, v in enumerate(x):
        acc = (1 - a) * v + a * acc
        y[i] = acc
    return y


def void_ir(rate, c):
    """The void's impulse response, energy-normalised (sum of squares = 1), so the echo's
    overall level is still set by level_db. Each repeat is a decaying noise smear that
    gets wider and darker the later it comes; under them runs a long dark tail."""
    rng = np.random.default_rng(int(c.get("void_seed", 7)))
    taps_s, taps_db = list(c["void_taps_s"]), list(c["void_taps_db"])
    rt60 = float(c["void_rt60_s"])
    n = int((max(taps_s) + rt60 * 0.75) * rate) + 1
    h = np.zeros(n, dtype=np.float64)
    k = len(taps_s)
    for i, (t0, g_db) in enumerate(zip(taps_s, taps_db)):
        f = i / max(1, k - 1)                          # 0 first repeat .. 1 last
        width = 0.05 + 0.35 * f                        # smear: 50 ms -> 400 ms
        m = int(width * 3 * rate)
        env = np.exp(-np.arange(m) / (width * rate))
        burst = rng.standard_normal(m) * env
        burst = _onepole_lp(burst, 2600 - 1900 * f, rate)   # darker as it falls away
        burst /= math.sqrt(np.sum(burst ** 2)) or 1.0
        a = int(t0 * rate)
        h[a:a + m] += burst[:n - a] * 10 ** (g_db / 20)
    t = np.arange(n) / rate                            # the tail: -60 dB at rt60
    tail = rng.standard_normal(n) * np.exp(-6.9 * t / rt60)
    tail *= np.minimum(1.0, t / 0.08)                  # swells in, no click at the start
    tail = _onepole_lp(tail, 1400, rate)
    tail /= math.sqrt(np.sum(tail ** 2)) or 1.0
    h += tail * 10 ** (float(c["void_tail_db"]) / 20)
    h /= math.sqrt(np.sum(h ** 2))
    h[0] += 10 ** (float(c["void_dry_db"]) / 20)       # a trace of the plain voice
    h /= math.sqrt(np.sum(h ** 2))
    return h.astype(np.float32)


class Convolver:
    """Uniformly partitioned overlap-save FFT convolution with a fixed impulse response.
    process() takes and returns any number of samples (same length); latency VOID_BLOCK."""

    def __init__(self, ir, block=VOID_BLOCK):
        self.B = B = block
        p = -(-len(ir) // B)
        parts = np.zeros((p, 2 * B), dtype=np.float32)
        for i in range(p):
            seg = ir[i * B:(i + 1) * B]
            parts[i, :len(seg)] = seg
        self.H = np.fft.rfft(parts, axis=1).astype(np.complex64)
        self.reset()

    def reset(self):
        B = self.B
        self.fdl = np.zeros_like(self.H)
        self.prev = np.zeros(B, dtype=np.float32)
        self.inq = np.zeros(0, dtype=np.float32)
        self.outq = np.zeros(B, dtype=np.float32)   # the latency, as leading zeros

    def process(self, x):
        B = self.B
        self.inq = np.concatenate([self.inq, x.astype(np.float32)])
        outs = [self.outq]
        while len(self.inq) >= B:
            blk, self.inq = self.inq[:B], self.inq[B:]
            X = np.fft.rfft(np.concatenate([self.prev, blk]))
            self.prev = blk
            self.fdl = np.roll(self.fdl, 1, axis=0)
            self.fdl[0] = X
            y = np.fft.irfft(np.einsum("pk,pk->k", self.fdl, self.H), 2 * B)[B:]
            outs.append(y.astype(np.float32))
        q = np.concatenate(outs)
        out, self.outq = q[:len(x)], q[len(x):]
        return out


class Echo:
    def __init__(self, cfg, rate):
        e = dict(DEFAULTS)
        e.update(cfg.get("echo", {}))
        self.c = e
        self.rate = rate
        self.close_db = float(e["gate_db"] if e["gate_db"] is not None
                              else cfg.get("hook", {}).get("close_db", -38.0))
        self.h = bandpass(rate, *e["band_hz"])
        lag = (len(self.h) - 1) // 2   # the FIR's own delay comes off the delay line
        d = (float(e["delay_ms"]) - float(e["path_latency_ms"])) / 1000.0
        self.delay = max(1, int(round(d * rate)) - lag)
        if 0.15 <= d <= 0.25:
            log.warning("echo delay %.0f ms is in the 150-250 ms stutter range", d * 1000)
        self.path_db = float(e["level_db"]) - float(e["speech_ref_db"])
        self.coupling_db = float(e["coupling_db"])
        self._on = self._check()
        self.void = Convolver(void_ir(rate, e)) if (e["void"] and self._on) else None
        if self.void is not None:   # the convolver's own latency comes off the delay line
            self.delay = max(1, self.delay - self.void.B)
        self.reset()

    def reset(self):
        """New session: empty delay line, muted, watchdog cleared."""
        self.fir_tail = np.zeros(len(self.h) - 1, dtype=np.float32)
        self.line = np.zeros(self.delay, dtype=np.float32)
        self.gate = 0.0                   # 0..1, the speech gate's current opening
        self.g = 0.0                      # set_gain level (linear), 0 = muted
        self.g_target, self.g_step = 0.0, 1.0
        self.trips = 0                    # watchdog trips this session (echo_guard count)
        self.loud_s = 0.0                 # how long the output has been above GUARD_DB
        self.wd = 1.0                     # watchdog multiplier
        self.wd_mute_left = 0.0
        self.out_db = -120.0              # level of the last block sent out
        self.dry_db = -120.0              # the plain delayed copy (watchdog: the tail
        #                                   rings on after speech, feedback shows here)
        if getattr(self, "void", None) is not None:
            self.void.reset()

    # ---------- control ----------

    def _check(self):
        """On only when switched on, the coupling has been measured, and the loop
        round the air stays at or under -loop_margin_db (brief 6.2)."""
        if not self.c["enabled"] or self.coupling_db <= -99.0:
            return False
        loop = self.path_db + self.coupling_db
        if loop > -float(self.c["loop_margin_db"]):
            log.warning("echo refused: loop gain %.1f dB > -%.1f dB", loop,
                        self.c["loop_margin_db"])
            return False
        return True

    def enabled(self):
        return self._on

    def set_gain(self, db, ramp_s=0.0):
        """Echo level relative to full (0 dB = ordinary speech at level_db), ramped."""
        target = 0.0 if db <= -100 else 10 ** (db / 20)
        self.g_target = min(1.0, target)
        n = max(1.0, ramp_s * self.rate)
        self.g_step = max(abs(self.g_target - self.g) / n, 1e-9)

    def mute(self, ramp_s=0.05):
        self.set_gain(-120.0, ramp_s)

    @property
    def tripped(self):
        """The watchdog has it muted (for 5 s, or for the session after 3 trips)."""
        return self.wd < 1.0

    # ---------- audio ----------

    def _ramp(self, cur, target, step, n):
        """Per-sample linear ramp from cur towards target; returns (curve, end value)."""
        if cur == target:
            return np.full(n, cur, dtype=np.float32), cur
        k = np.arange(1, n + 1, dtype=np.float64) * step
        curve = cur + k if target > cur else cur - k
        curve = np.minimum(curve, target) if target > cur else np.maximum(curve, target)
        return curve.astype(np.float32), float(curve[-1])

    def process(self, mic, speaking=None):
        """One mic block in, one echo block out (same length). `speaking`: the speech
        model's flag for this block if the caller has one; None = level gate only."""
        mic = np.asarray(mic, dtype=np.float32)
        n = len(mic)
        if n == 0:
            return mic
        if not self._on:
            return np.zeros(n, dtype=np.float32)
        # 1. band-pass (FIR with the tail of the previous block)
        x = np.concatenate([self.fir_tail, mic])
        bp = np.convolve(x, self.h, mode="valid").astype(np.float32)
        self.fir_tail = x[len(x) - (len(self.h) - 1):]
        mic_db = _db(bp)
        # 2. speech gate: opens in 20 ms, closes over 150 ms
        want = 1.0 if (speaking is not False and mic_db > self.close_db) else 0.0
        step = 1.0 / ((GATE_OPEN_S if want > self.gate else GATE_CLOSE_S) * self.rate)
        gate, self.gate = self._ramp(self.gate, want, step, n)
        # 3. echo suppressor: while our copy is sounding, the input is turned down 12 dB
        # unless the mic is clearly louder than the leak we expect from the earpiece
        sup = 1.0
        if self.out_db > -60 and mic_db < self.out_db + self.coupling_db + 6.0:
            sup = 10 ** (SUPPRESS_DB / 20)
        # 4. through the delay line: out = what went in `delay` samples ago (exact)
        line_in = bp * gate * (sup * 10 ** (self.path_db / 20))
        buf = np.concatenate([self.line, line_in])
        out, self.line = buf[:n].copy(), buf[n:]
        # 5. gain ramp and the watchdog's multiplier (before the void: a mute lets the
        # tail ring out instead of cutting it)
        g, self.g = self._ramp(self.g, self.g_target, self.g_step, n)
        out *= g * self.wd
        self.dry_db = _db(out)
        if self.void is not None:
            out = self.void.process(out)
        # 6. hard ceiling on the block's level, then on samples
        lvl = _db(out)
        if lvl > self.c["max_db"]:
            out *= 10 ** ((self.c["max_db"] - lvl) / 20)
        np.clip(out, -1.0, 1.0, out=out)
        self.out_db = _db(out)
        self._watchdog(n, speaking)
        return out

    def _watchdog(self, n, speaking):
        """Output loud for 3 s while nobody speaks = feeding back: mute 5 s, fade in 5 s.
        Without a speech flag the output alone decides (the safe side)."""
        dt = n / self.rate
        if self.trips >= GUARD_MAX_TRIPS:
            self.wd = 0.0
            return
        if self.wd_mute_left > 0:
            self.wd_mute_left -= dt
            return
        if self.wd < 1.0:
            self.wd = min(1.0, self.wd + dt / GUARD_FADE_S)
        if self.dry_db > GUARD_DB and speaking is not True:
            self.loud_s += dt
        else:
            self.loud_s = 0.0
        if self.loud_s > GUARD_S:
            self.trips += 1
            self.loud_s = 0.0
            self.wd, self.wd_mute_left = 0.0, GUARD_MUTE_S
            log.warning("echo_guard: runaway, echo muted (trip %d)", self.trips)
            if self.trips >= GUARD_MAX_TRIPS:
                log.warning("echo_guard: 3 trips, echo off for this session")
