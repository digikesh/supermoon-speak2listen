#!/usr/bin/env python3
"""Render the Speak to Listen sound cues to WAV files (mono, 16-bit, 24 kHz by default).

Standard library only, so it runs on the booth Pi as-is.

The cue definitions come from the Soundbook page (soundbook.html). The page's "Copy JSON"
button exports every cue as a list of synth voices; this script plays the same voices
sample by sample. Without --json it reads cues.json next to this script, which holds the
page defaults (regenerate it with `node export_cues.js`). Each cue's other A/B take
(B is "the keeper" for most cues) is written to <out>/alt/ for comparison.

Usage:
    python3 render_sounds.py                     # cues.json -> ./wav/
    python3 render_sounds.py --json mine.json --out /home/pi/s2l/assets/sfx
    python3 render_sounds.py --only paddle_down paddle_up --phone

Voice format (shared with the page):
    {"k": "tone"|"noise", "t": start_s, "dur": s, "g": peak_gain,
     "f": Hz or [[t, Hz], ...]            (tone; exponential glide between points)
     "parts": [[ratio, amp, decay_scale]] (tone; sine partials)
     "env": {"a": attack_s, "h": hold_s, "tau": decay_time_constant_s, "rel": end_fade_s},
     "fil": {"type": "lowpass"|"highpass"|"bandpass", "q": linear_Q, "f": Hz or path},
     "trem": {"rate": Hz, "depth": 0..1},
     "vib":  {"rate": Hz, "cents": depth}}   (tone; wow/flutter)
Signal order per voice: partials x envelope -> filter -> tremolo -> end fade.
Filters follow the RBJ cookbook, as the Web Audio BiquadFilterNode does.
"""
import argparse
import json
import math
import os
import random
import struct
import sys
import wave

TWO_PI = 2.0 * math.pi
BLOCK = 16  # samples per filter-coefficient update on sweeps


def points(f):
    if isinstance(f, (int, float)):
        return [(0.0, float(f))]
    return [(float(t), float(x)) for t, x in f]


def path_at(pts, t):
    if t <= pts[0][0]:
        return pts[0][1]
    for (t0, f0), (t1, f1) in zip(pts, pts[1:]):
        if t < t1:
            if t1 <= t0:
                return f1
            return f0 * (f1 / f0) ** ((t - t0) / (t1 - t0))
    return pts[-1][1]


def path_samples(pts, n, sr):
    if len(pts) == 1:
        return [pts[0][1]] * n
    out = [pts[0][1]] * n
    for (t0, f0), (t1, f1) in zip(pts, pts[1:]):
        if t1 <= t0:
            continue
        i0 = max(0, int(math.ceil(t0 * sr)))
        i1 = min(n, int(math.ceil(t1 * sr)))
        r = math.log(f1 / f0) / ((t1 - t0) * sr)
        base = t0 * sr
        for i in range(i0, i1):
            out[i] = f0 * math.exp(r * (i - base))
    tl, fl = pts[-1]
    for i in range(max(0, int(math.ceil(tl * sr))), n):
        out[i] = fl
    return out


def envelope_into(buf, src, pk, env, tau, sr):
    """buf[i] += src(i) * envelope(i). src is a list."""
    n = len(buf)
    a_n = env["a"] * sr
    ah_n = (env["a"] + env["h"]) * sr
    k = math.exp(-1.0 / (max(tau, 1e-4) * sr))
    dec = None
    for i in range(n):
        if i < a_n:
            e = pk * i / a_n
        elif i < ah_n:
            e = pk
        else:
            dec = pk * math.exp(-(i - ah_n) / (max(tau, 1e-4) * sr)) if dec is None else dec * k
            e = dec
        buf[i] += src[i] * e


def render_tone(v, n, sr):
    env = v["env"]
    freqs = path_samples(points(v["f"]), n, sr)
    if v.get("vib"):  # wow/flutter: pitch wobble in cents, like an LFO on Web Audio detune
        rate, cents = v["vib"]["rate"], v["vib"]["cents"]
        w = TWO_PI * rate / sr
        freqs = [f * 2.0 ** (cents * math.sin(w * i) / 1200.0) for i, f in enumerate(freqs)]
    out = [0.0] * n
    nyq = sr * 0.45
    a_n = env["a"] * sr
    ah_n = (env["a"] + env["h"]) * sr
    for ratio, amp, ds in v["parts"]:
        if freqs[0] * ratio > nyq:
            continue
        pk = v["g"] * amp
        tau_n = max(env["tau"] * ds, 1e-4) * sr
        k = math.exp(-1.0 / tau_n)
        w = TWO_PI * ratio / sr
        ph = 0.0
        dec = None
        sin = math.sin
        for i in range(n):
            if i < a_n:
                e = pk * i / a_n
            elif i < ah_n:
                e = pk
            else:
                dec = pk * math.exp(-(i - ah_n) / tau_n) if dec is None else dec * k
                e = dec
            out[i] += e * sin(ph)
            ph += w * freqs[i]
    return out


def render_noise(v, n, sr, rng):
    env = v["env"]
    out = [0.0] * n
    src = [rng.uniform(-1.0, 1.0) for _ in range(n)]
    envelope_into(out, src, v["g"], env, env["tau"], sr)
    return out


def coeffs(typ, f, q, sr):
    f = min(max(f, 10.0), sr * 0.45)
    w0 = TWO_PI * f / sr
    c, s = math.cos(w0), math.sin(w0)
    alpha = s / (2.0 * q)
    if typ == "lowpass":
        b0, b1, b2 = (1 - c) / 2, 1 - c, (1 - c) / 2
    elif typ == "highpass":
        b0, b1, b2 = (1 + c) / 2, -(1 + c), (1 + c) / 2
    elif typ == "bandpass":  # constant 0 dB peak gain, as Web Audio
        b0, b1, b2 = alpha, 0.0, -alpha
    else:
        raise ValueError("unknown filter type %r" % typ)
    a0, a1, a2 = 1 + alpha, -2 * c, 1 - alpha
    return b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0


def biquad(sig, typ, q, fpts, sr):
    n = len(sig)
    out = [0.0] * n
    x1 = x2 = y1 = y2 = 0.0
    static = len(fpts) == 1
    if static:
        cb = coeffs(typ, fpts[0][1], q, sr)
    for start in range(0, n, BLOCK):
        if not static:
            cb = coeffs(typ, path_at(fpts, start / sr), q, sr)
        b0, b1, b2, a1, a2 = cb
        for i in range(start, min(n, start + BLOCK)):
            x = sig[i]
            y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
            x2, x1, y2, y1 = x1, x, y1, y
            out[i] = y
    return out


def render_voice(v, sr, rng):
    n = max(1, int(round(v["dur"] * sr)))
    sig = render_tone(v, n, sr) if v["k"] == "tone" else render_noise(v, n, sr, rng)
    if v.get("fil"):
        fil = v["fil"]
        sig = biquad(sig, fil["type"], float(fil["q"]), points(fil["f"]), sr)
    if v.get("trem"):
        rate, depth = v["trem"]["rate"], v["trem"]["depth"]
        base, half, w = 1 - depth / 2, depth / 2, TWO_PI * rate / sr
        for i in range(n):
            sig[i] *= base + half * math.sin(w * i)
    rel_n = v["env"]["rel"] * sr
    if rel_n > 0:
        start = max(0, int(n - rel_n))
        for i in range(start, n):
            sig[i] *= max(0.0, (n - i) / rel_n)
    return sig


def render_cue(voices, sr, master, seed):
    rng = random.Random(seed)
    total = max(v["t"] + v["dur"] for v in voices)
    buf = [0.0] * (int(math.ceil(total * sr)) + 1)
    for v in voices:
        sig = render_voice(v, sr, rng)
        off = int(round(v["t"] * sr))
        for i, s in enumerate(sig):
            j = off + i
            if j < len(buf):
                buf[j] += s * master
    return buf


def phone_band(buf, sr):
    """Handset preview: 2x high-pass 300 Hz, 2x low-pass 3400 Hz (Butterworth sections)."""
    for typ, f in (("highpass", 300.0), ("highpass", 300.0), ("lowpass", 3400.0), ("lowpass", 3400.0)):
        buf = biquad(buf, typ, 0.7071, [(0.0, f)], sr)
    return buf


def db(x):
    return 20 * math.log10(x) if x > 0 else -120.0


def write_wav(path, buf, sr):
    peak = max(abs(s) for s in buf) if buf else 0.0
    scale = 1.0
    if peak > 0.98:  # never clip: pull the whole cue down instead
        scale = 0.98 / peak
        print("  ! %s peaked at %.2f, scaled by %.1f dB" % (os.path.basename(path), peak, db(scale)))
    frames = b"".join(struct.pack("<h", int(round(max(-1.0, min(1.0, s * scale)) * 32767))) for s in buf)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(frames)
    rms = math.sqrt(sum(s * s for s in buf) / len(buf)) * scale if buf else 0.0
    return db(peak * scale), db(rms)


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", default=os.path.join(here, "cues.json"), help="exported cue JSON (default: cues.json beside this script)")
    ap.add_argument("--out", default=os.path.join(here, "wav"), help="output folder (default: ./wav)")
    ap.add_argument("--sr", type=int, default=None, help="sample rate (default: from JSON, 24000)")
    ap.add_argument("--only", nargs="*", help="render only these cue ids")
    ap.add_argument("--phone", action="store_true", help="also band-limit to 300-3400 Hz (preview of the handset)")
    ap.add_argument("--no-variants", action="store_true", help="skip the four varied paddle takes")
    ap.add_argument("--no-alt", action="store_true", help="skip the other A/B take of each cue (written to alt/)")
    args = ap.parse_args(argv)

    with open(args.json, encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("format") != "s2l-cues/1":
        sys.exit("not a Speak to Listen cue file: %s" % args.json)
    sr = args.sr or int(data.get("sampleRate", 24000))
    master = float(data.get("master", 0.85))
    os.makedirs(os.path.join(args.out, "alt"), exist_ok=True)

    print("%-22s %8s %9s %9s" % ("file", "seconds", "peak dBFS", "rms dBFS"))
    for cid, cue in data["cues"].items():
        if args.only and cid not in args.only:
            continue
        takes = [(cid, cue["voices"])]
        if cue.get("variants") and not args.no_variants:
            takes += [("%s_%d" % (cid, i + 1), vs) for i, vs in enumerate(cue["variants"])]
        if cue.get("alt") and not args.no_alt:  # the other A/B take, for comparison
            takes.append(("alt/%s_%s" % (cid, cue["alt"]["variant"]), cue["alt"]["voices"]))
        for name, voices in takes:
            buf = render_cue(voices, sr, master, seed=sum(map(ord, name)))
            if args.phone:
                buf = phone_band(buf, sr)
            path = os.path.join(args.out, name + ".wav")
            peak, rms = write_wav(path, buf, sr)
            print("%-22s %8.3f %9.1f %9.1f" % (name + ".wav", len(buf) / sr, peak, rms))
    print("wrote to", args.out)


if __name__ == "__main__":
    main()
