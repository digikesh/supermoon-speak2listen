"""Synthesised booth sounds (numpy): the living ambience, deep drone tones, paddle thocks.

Tuning: D Dorian, open fifths and seconds, never a third; low register (D3 = 146.8 Hz).
The earpiece cuts below ~180 Hz, so "deep" comes from low fundamentals whose harmonics
(300-900 Hz) carry the pitch: the ear fills in the missing fundamental.
"""
import math
import wave

import numpy as np

RATE = 24000

D2, A2, BB2, D3, E3, F3, A3, B3, C4, D4, E4 = (73.42, 110.0, 116.54, 146.83, 164.81, 174.61,
                                                 220.0, 246.94, 261.63, 293.66, 329.63)
DORIAN = [A3, B3, C4, D4, E4, 349.23, 392.0, 440.0]


def write(path, x):
    x = np.clip(np.asarray(x, dtype=np.float64), -1, 32767 / 32768)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes((x * 32768).astype("<i2").tobytes())
    return path


def _t(seconds):
    return np.arange(int(seconds * RATE)) / RATE


def bandnoise(n, lo, hi, rng, brown=False):
    """White (or brown-tilted) noise band-limited to lo..hi Hz (FFT filter), unit RMS."""
    spec = np.fft.rfft(rng.standard_normal(n))
    f = np.fft.rfftfreq(n, 1 / RATE)
    spec[(f < lo) | (f > hi)] = 0
    if brown:
        spec[1:] /= np.maximum(f[1:], lo) / lo
    x = np.fft.irfft(spec, n)
    return x / (np.sqrt(np.mean(x ** 2)) + 1e-12)


def envelope(n, attack, release, curve=2.0):
    """Swell in (sine-shaped), hold, exponential-ish release to 0."""
    e = np.ones(n)
    a, r = int(attack * RATE), int(release * RATE)
    if a:
        e[:a] = np.sin(np.linspace(0, np.pi / 2, a)) ** curve
    if r:
        e[-r:] *= np.linspace(1, 0, r) ** curve
    return e


def drone(freqs, seconds, attack, release, harmonics=10, rolloff=1.4, detune=0.004,
          glide=0.0, glide_s=None, top_hz=1400, wobble=0.12, seed=1):
    """Additive drone: each pitch as two detuned copies (slow beating), rich low harmonics
    rolled off above ~1-2 kHz, a slow amplitude wobble, optional pitch glide (fraction,
    e.g. -0.03 = sinks 3 % over glide_s)."""
    rng = np.random.default_rng(seed)
    t = _t(seconds)
    n = len(t)
    gs = glide_s or seconds
    bend = 1 + glide * np.clip(t / gs, 0, 1) if glide else np.ones(n)
    x = np.zeros(n)
    for f in freqs:
        for d in (1 - detune, 1 + detune):
            ph0 = rng.uniform(0, 2 * np.pi)
            inst = 2 * np.pi * np.cumsum(f * d * bend) / RATE
            for k in range(1, harmonics + 1):
                if f * k > top_hz:
                    break
                x += np.sin(k * inst + ph0 * k) / k ** rolloff
    x *= 1 + wobble * np.sin(2 * np.pi * 0.45 * t + rng.uniform(0, 6))
    x *= envelope(n, attack, release)
    return x / (np.max(np.abs(x)) + 1e-12)


def pad(x, before=0.0, after=0.0):
    return np.concatenate([np.zeros(int(before * RATE)), x, np.zeros(int(after * RATE))])


def place(dst, x, at):
    i = int(at * RATE)
    m = min(len(x), len(dst) - i)
    if m > 0:
        dst[i:i + m] += x[:m]
    return dst


# ---------- the tones (deep, droney; nothing rises to celebrate) ----------

def tone_speak_now(seed=1):
    """'After the tone': a low open fifth (D3 + A3) swelling up out of the line."""
    rng = np.random.default_rng(seed)
    x = drone([D3, A3], 1.7, 0.28, 1.0, glide=0.012, glide_s=0.3, seed=seed)  # settles down
    x = x * np.linspace(1, 1, len(x))
    br = bandnoise(len(x), 220, 1000, rng) * envelope(len(x), 0.2, 1.2) * 0.04
    return pad(x + br, 0.02, 0.1)


def tone_sent(seed=2):
    """Sent: two low pulses that sink away (A3+D3, then D3+A2), the hiss carries it off."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(2.1 * RATE))
    place(out, drone([D3, A3], 0.42, 0.04, 0.3, seed=seed) * 0.9, 0.0)
    place(out, drone([A2, D3], 1.4, 0.05, 1.15, glide=-0.02, seed=seed + 1), 0.45)
    hiss = bandnoise(len(out), 250, 1300, rng) * envelope(len(out), 0.6, 1.3) * 0.035
    return out + hiss


def tone_success(seed=3):
    """Received: E3+B3 hangs for a breath, then settles into D3+A3 over a low D (a nod)."""
    out = np.zeros(int(3.0 * RATE))
    place(out, drone([E3, B3], 0.9, 0.3, 0.55, seed=seed) * 0.75, 0.0)
    place(out, drone([D2, D3, A3], 2.4, 0.45, 1.6, rolloff=1.35, seed=seed + 1), 0.55)
    return out


def tone_error(seed=4):
    """Lost: A2 against B-flat2 (a dark beating second), sinking, then the line thins."""
    rng = np.random.default_rng(seed)
    x = drone([A2, BB2], 2.5, 0.12, 1.5, rolloff=1.55, glide=-0.045, glide_s=2.5,
              wobble=0.2, seed=seed)
    gap = np.ones(len(x))
    gap[int(1.6 * RATE):] = np.linspace(1, 0.2, len(x) - int(1.6 * RATE))
    hiss = bandnoise(len(x), 220, 1100, rng) * 0.03 * gap
    return pad(x + hiss, 0.02, 0.15)


def tone_reply_arrives(seed=5):
    """A stranger: a far line clicks in (crackle) and a distant E3+B3 drone swells up."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(2.8 * RATE))
    cr = crackle(int(0.5 * RATE), rng, rate=40, burst=False, lo=300, hi=1500) * 0.25
    place(out, cr, 0.0)
    place(out, drone([E3, B3], 2.4, 0.9, 1.2, harmonics=6, top_hz=900, seed=seed) * 0.8, 0.3)
    return out


def tone_echo(seed=6):
    """Only your echo: one low D3 that comes back three times, darker and further each time."""
    out = np.zeros(int(2.0 * RATE))
    for i in range(4):
        x = drone([D3], 0.5, 0.03, 0.42, harmonics=8 - 2 * i, rolloff=1.2 + 0.25 * i, seed=seed)
        place(out, x * (0.8 ** i) * (1 if i == 0 else 0.7), 0.36 * i)
    return out


TONES = {"tone_ready": tone_speak_now, "tone_sent": tone_sent, "success": tone_success,
         "error": tone_error, "reply_arrives": tone_reply_arrives, "echo_cue": tone_echo}


# ---------- paddle thocks ----------

def thock(down=True, seed=0):
    """A low, woody, responsive thock: a fast pitch-dropping body, a knock resonance and a
    soft (low-passed) contact click. Energy arrives within the first millisecond."""
    rng = np.random.default_rng(seed)
    v = 1 + rng.uniform(-0.04, 0.04)
    if down:
        f0, f1, tau, res, dur, click = 310 * v, 150 * v, 0.040, 470 * v, 0.18, 0.45
    else:
        f0, f1, tau, res, dur, click = 360 * v, 200 * v, 0.020, 600 * v, 0.10, 0.3
    t = _t(dur)
    f = f1 + (f0 - f1) * np.exp(-t / 0.010)
    ph = 2 * np.pi * np.cumsum(f) / RATE
    body = np.sin(ph) * np.exp(-t / tau) + 0.4 * np.sin(2.02 * ph) * np.exp(-t / (tau * 0.45))
    knock = 0.35 * np.sin(2 * np.pi * res * t) * np.exp(-t / 0.009)
    clk = bandnoise(len(t), 200, 1800, rng) * np.exp(-t / 0.002) * click
    x = body + knock + clk
    x[:24] *= np.linspace(0, 1, 24)   # 1 ms: no digital click
    x /= np.max(np.abs(x)) + 1e-12
    return x * (1.0 if down else 0.7)


# ---------- the living ambience ----------

def crackle(n, rng, rate=1.2, burst=True, lo=700, hi=3800):
    """Line crackle: sparse soft clicks, now and then a short burst."""
    imp = np.zeros(n)
    k = rng.poisson(rate * n / RATE)
    imp[rng.integers(0, n, k)] = rng.uniform(-1, 1, k) ** 3
    if burst:
        for _ in range(int(n / RATE / 18)):
            at = rng.integers(0, max(1, n - RATE))
            m = rng.integers(6, 25)
            imp[at + rng.integers(0, int(0.35 * RATE), m)] += rng.uniform(-1, 1, m)
    spec = np.fft.rfft(imp)
    f = np.fft.rfftfreq(n, 1 / RATE)
    spec[(f < lo) | (f > hi)] = 0
    x = np.fft.irfft(spec, n)
    return x / (np.max(np.abs(x)) + 1e-12)


def murmur(seconds, rng):
    """Crosstalk: a far-off voice-like murmur (band noise moved at syllable rate)."""
    n = int(seconds * RATE)
    t = _t(seconds)
    am = np.zeros(n)
    for _ in range(4):
        am += np.sin(2 * np.pi * rng.uniform(2.5, 6.0) * t + rng.uniform(0, 6))
    am = np.clip(am / 2.5, 0, None) ** 1.5
    x = bandnoise(n, 300, 2400, rng) * am * envelope(n, 0.8, 1.2)
    return x


def ambience(seconds, textures, seed=7, space=None):
    """The open line, never silent: the keeper's textures, a slow breathing drone, far
    notes now and then, crackle and distant crosstalk. Seamless loop of `seconds`.
    space(x) -> x: optional reverb for the far notes and crosstalk (sox, in soundscape)."""
    rng = np.random.default_rng(seed)
    xf = 4.0
    n = int((seconds + xf) * RATE)
    t = np.arange(n) / RATE

    def rms(x):
        return np.sqrt(np.mean(x ** 2)) + 1e-12

    # 1. textures (hiss / hum beds), tiled at different lengths so they never line up
    tex = np.zeros(n)
    for i, x in enumerate(textures):
        if len(x):
            rep = np.tile(x, n // len(x) + 2)
            off = rng.integers(0, len(x))
            tex += rep[off:off + n]
    tex = tex / rms(tex) if np.any(tex) else bandnoise(n, 300, 3000, rng, brown=True)
    # 2. the drone: D3, A3, D4, each breathing on its own slow cycle
    dr = np.zeros(n)
    for f, per in ((D3, 23.0), (A3, 31.0), (D4, 41.0), (E4, 53.0)):
        part = drone([f], seconds + xf, 0, 0, harmonics=5, rolloff=1.6, top_hz=1200,
                     wobble=0.0, seed=int(f))
        dr += part * (0.55 + 0.45 * np.sin(2 * np.pi * t / per + rng.uniform(0, 6))) ** 2
    dr /= rms(dr)
    # 3. far notes: a soft Dorian note every 12-25 s, swelling in and out
    tunes = np.zeros(n)
    at = rng.uniform(2, 8)
    while at < seconds:
        f = DORIAN[rng.integers(0, len(DORIAN))]
        d = rng.uniform(5.5, 9.0)
        note = drone([f], d, d * 0.4, d * 0.5, harmonics=4, rolloff=1.8, top_hz=1300,
                     seed=int(at * 100))
        place(tunes, note * rng.uniform(0.6, 1.0), at)
        at += rng.uniform(12, 25)
    tunes /= np.max(np.abs(tunes)) + 1e-12
    # 4. crackle and 5. crosstalk
    cr = crackle(n, rng)
    # (sparse layers are peak-normalised: matched by RMS they would poke out)
    xt = np.zeros(n)
    at = rng.uniform(10, 30)
    while at < seconds:
        place(xt, murmur(rng.uniform(2.5, 5.0), rng), at)
        at += rng.uniform(35, 70)
    xt /= np.max(np.abs(xt)) + 1e-12
    far = tunes * 0.9 + xt * 0.45
    if space is not None:
        far = space(far)
    mix = tex + dr * 10 ** (-7 / 20) + far + cr * 1.1
    # seamless loop: the extra tail crossfades into the head
    k = int(xf * RATE)
    L = n - k
    ramp = np.linspace(0, 1, k)
    mix[:k] = mix[:k] * ramp + mix[L:] * (1 - ramp)
    mix = mix[:L]
    return mix / (np.max(np.abs(mix)) + 1e-12) * 0.5


# ---------- the live scape's sound bank (AHG-style: a generative engine plays these) ----------

def _shape(x, bumps=(), lp=None, hp=None):
    """FFT spectral shaping: gaussian formant bumps [(hz, width_hz, gain)], low/high-pass."""
    n = len(x)
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1 / RATE)
    g = np.ones_like(f)
    for hz, w, gain in bumps:
        g += gain * np.exp(-0.5 * ((f - hz) / w) ** 2)
    if lp:
        g /= 1 + (f / lp) ** 4
    if hp:
        g *= 1 / (1 + (hp / np.maximum(f, 1)) ** 4)
    return np.fft.irfft(spec * g, n)


def _norm(x):
    return x / (np.max(np.abs(x)) + 1e-12)


def seamless(x, trim_s=2.0, xf_s=2.0):
    """Make a bed loop seamless: drop its faded ends, then crossfade its tail into its head
    (equal power), so it can repeat forever without a dip or a click."""
    x = np.asarray(x, dtype=np.float64)
    t, k = int(trim_s * RATE), int(xf_s * RATE)
    if len(x) > 2 * t + 2 * k:
        x = x[t:len(x) - t]
    k = min(k, len(x) // 4)
    r = np.linspace(0, np.pi / 2, k)
    head = x[:k] * np.sin(r) + x[len(x) - k:] * np.cos(r)
    return np.concatenate([head, x[k:len(x) - k]])


def drone_loop(freq, seconds, harmonics=5, rolloff=1.6, top_hz=1200, detune=0.003,
               breath=(2, 3), seed=1):
    """One drone partial as a SEAMLESS loop of `seconds`: every frequency is snapped to a
    whole number of cycles per loop, and its slow breathing envelope too, so the end runs
    straight into the start. Each partial gets its own loop length (after Eno's Music for
    Airports): summed, they line up again only after hours."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    L = n / RATE
    t = np.arange(n) / RATE
    x = np.zeros(n)
    for d in (1 - detune, 1 + detune):
        for k in range(1, harmonics + 1):
            f = freq * d * k
            if f > top_hz:
                break
            f = round(f * L) / L          # whole cycles per loop
            x += np.sin(2 * np.pi * f * t + rng.uniform(0, 6)) / k ** rolloff
    env = np.ones(n)
    for cycles in breath:                  # slow breathing, also periodic over the loop
        env *= 0.62 + 0.38 * np.sin(2 * np.pi * cycles * t / L + rng.uniform(0, 6))
    return _norm(x * env)


DRONE_ROOTS = {"D": [D3, A3, D4, E4], "G": [196.0, D4, 392.0, A3], "A": [A3, E4, 440.0, B3]}
LOOP_SECONDS = [17.0, 23.0, 29.0, 37.0]


def growl(seed):
    """A low creature growl, far off: a rough low voice (65-95 Hz with fry at ~28 Hz),
    throat formants at ~320 and ~540 Hz, muffled (it reaches you through earth and mist)."""
    rng = np.random.default_rng(seed)
    d = rng.uniform(2.2, 4.0)
    n = int(d * RATE)
    t = np.arange(n) / RATE
    walk = np.cumsum(rng.standard_normal(n)) / np.sqrt(RATE) * 0.6
    f0 = rng.uniform(65, 95) * (1 + 0.05 * np.sin(2 * np.pi * 0.7 * t) + 0.02 * walk / (np.max(np.abs(walk)) + 1e-9))
    ph = 2 * np.pi * np.cumsum(f0) / RATE
    x = sum(np.sin(k * ph) / k ** 0.9 for k in range(1, 22))
    fry = 1 + 0.55 * np.tanh(3 * np.sin(2 * np.pi * rng.uniform(24, 32) * t)) * rng.uniform(0.5, 1)
    x = x * fry + bandnoise(n, 150, 900, rng) * 0.35
    x = _shape(x, bumps=[(320, 70, 3.0), (540, 90, 2.0)], lp=900, hp=120)
    env = envelope(n, rng.uniform(0.4, 0.9), rng.uniform(0.8, 1.4), curve=1.5)
    env *= 0.8 + 0.2 * np.sin(2 * np.pi * rng.uniform(0.8, 1.6) * t)   # breathing out in pushes
    return _norm(x * env)


def twig(seed):
    """Snapping twigs: a cluster of 2-5 dry micro-cracks with woody resonances and a soft
    low thump, muffled by distance (no sharp highs: they hurt in the earpiece)."""
    rng = np.random.default_rng(seed)
    n = int(rng.uniform(0.25, 0.6) * RATE)
    x = np.zeros(n)
    at = 0.0
    for _ in range(rng.integers(2, 6)):
        k = int(rng.uniform(0.002, 0.006) * RATE)
        burst = rng.standard_normal(k) * np.exp(-np.arange(k) / (k / 4))
        i = int(at * RATE)
        if i + k < n:
            x[i:i + k] += burst * rng.uniform(0.4, 1.0)
        at += rng.uniform(0.008, 0.07)
    tt = np.arange(n) / RATE
    x += 0.25 * np.sin(2 * np.pi * rng.uniform(140, 220) * tt) * np.exp(-tt / 0.02)
    x = _shape(x, bumps=[(rng.uniform(900, 1400), 200, 4.0), (rng.uniform(1800, 2600), 300, 2.0)],
               lp=2600, hp=300)
    return _norm(x)


def crow(seed):
    """Muffled crows: 2-4 caws (a nasal, rough tone ~550-700 Hz that rises then falls),
    far away through mist: low-passed hard, each caw a little lower and softer."""
    rng = np.random.default_rng(seed)
    caws = rng.integers(2, 5)
    base = rng.uniform(520, 700)
    out = np.zeros(int((caws * 0.75 + 0.5) * RATE))
    at = 0.0
    for c in range(caws):
        d = rng.uniform(0.22, 0.42)
        n = int(d * RATE)
        t = np.arange(n) / RATE
        glide = np.interp(t / d, [0, 0.25, 1], [0.92, 1.04, 0.86])
        f0 = base * (1 - 0.04 * c) * glide
        ph = 2 * np.pi * np.cumsum(f0) / RATE
        x = sum(np.sin(k * ph) / k ** 0.7 for k in range(1, 7))
        x *= 1 + 0.6 * np.sin(2 * np.pi * rng.uniform(70, 95) * t)        # rasp
        x = _shape(x, bumps=[(1300, 250, 3.0)], lp=1100, hp=250)           # nasal, muffled
        x *= envelope(n, 0.03, 0.12, curve=1.2) * (0.85 ** c)
        place(out, x, at)
        at += d + rng.uniform(0.22, 0.5)
    return _norm(out[:int((at + 0.3) * RATE)])


def far_note(freq, seed):
    """A far Dorian note swelling in and out (with a faint octave shimmer)."""
    rng = np.random.default_rng(seed)
    d = rng.uniform(5.5, 9.0)
    x = drone([freq, freq * 2.003], d, d * 0.4, d * 0.5, harmonics=4, rolloff=1.8,
              top_hz=1300, seed=seed)
    return _norm(x)


def crackle_burst(seed):
    rng = np.random.default_rng(seed)
    return crackle(int(rng.uniform(0.5, 1.5) * RATE), rng, rate=rng.uniform(15, 40),
                   burst=False, lo=400, hi=2600)


def relay(seed):
    """An exchange relay somewhere on the line: two dull clicks."""
    rng = np.random.default_rng(seed)
    n = int(0.25 * RATE)
    x = np.zeros(n)
    for at, hz in ((0.0, 2000), (rng.uniform(0.045, 0.07), 1100)):
        k = int(0.03 * RATE)
        b = bandnoise(k, hz * 0.6, hz * 1.3, rng) * np.exp(-np.arange(k) / (0.004 * RATE))
        place(x, b * (1 if hz > 1500 else 0.7), at)
    return _norm(_shape(x, lp=2500))


# kind -> (maker, how many variants, reverb (sox reverberance %, 0 = dry))
BANK = {
    "growl": (growl, 6, 55),
    "twig": (twig, 10, 35),
    "crow": (crow, 6, 70),
    "note": (None, 10, 75),     # far_note over the Dorian set
    "murmur": (None, 5, 60),
    "crackle": (crackle_burst, 6, 20),
    "relay": (relay, 3, 30),
}
