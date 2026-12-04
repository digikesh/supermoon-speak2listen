"""Phrase leveler (stdlib): every take ends up at the same loudness, and so does every
phrase inside it - a shout and a whisper in one take come out at about the same level.

Per 20 ms frame: loudness = power mean of the VOICED frames within +-window/2 (so pauses
and breaths don't drag the estimate down), gain = target - loudness, clamped. Frames with
no voice nearby (long gaps, silence) hold the nearest phrase gain but are capped so the
take's noise floor never rises above gap_floor_db. The gain curve is smoothed (no
pumping) and interpolated per sample. A fast limiter after this (in process.py) catches
plosive peaks. Nothing is removed: only volume changes.
"""
import array
import math
import sys
import wave

from . import vad


def _smooth(vals, width):
    if width < 2:
        return vals
    half = width // 2
    pre = [0.0]
    for v in vals:
        pre.append(pre[-1] + v)
    out = []
    for k in range(len(vals)):
        a, b = max(0, k - half), min(len(vals), k + half + 1)
        out.append((pre[b] - pre[a]) / (b - a))
    return out


def gain_curve(dbs, target_db, max_gain_db, min_gain_db, window_s, smooth_s, gap_floor_db,
               thr_min=vad.THR_MIN):
    """Frame dBs -> smoothed gain (dB) per frame."""
    n = len(dbs)
    floor, _thr, voiced, regions = vad.segment(dbs, thr_min)
    vflag = [False] * n
    for a, b in regions:
        for k in range(a, b):
            vflag[k] = voiced[k]
    clamp = lambda g: max(min_gain_db, min(max_gain_db, g))
    gap_cap = gap_floor_db - floor  # gain that would lift the floor to gap_floor_db
    if not any(vflag):
        loud = sorted(dbs)[min(n - 1, int(n * 0.9))]
        return [min(clamp(target_db - loud), max(gap_cap, 0.0))] * n

    w = max(1, int(window_s / 2 / vad.FRAME_S))
    psum, pcnt = [0.0], [0]
    for k in range(n):
        psum.append(psum[-1] + (10 ** (dbs[k] / 10) if vflag[k] else 0.0))
        pcnt.append(pcnt[-1] + (1 if vflag[k] else 0))
    g = [None] * n
    for k in range(n):
        a, b = max(0, k - w), min(n, k + w + 1)
        c = pcnt[b] - pcnt[a]
        if c:
            g[k] = clamp(target_db - 10 * math.log10((psum[b] - psum[a]) / c))
    # gaps: hold the nearest phrase gain, but never lift the noise floor past gap_floor_db
    last = None
    fwd = []
    for v in g:
        last = v if v is not None else last
        fwd.append(last)
    last = None
    for k in range(n - 1, -1, -1):
        if g[k] is not None:
            last = g[k]
            continue
        near = [x for x in (fwd[k], last) if x is not None]
        g[k] = min(min(near), gap_cap)
    return _smooth(_smooth(g, int(smooth_s / vad.FRAME_S)), int(smooth_s / vad.FRAME_S))


def level(src, dst, target_db=-20.0, max_gain_db=24.0, min_gain_db=-15.0,
          window_s=1.0, smooth_s=0.2, gap_floor_db=-55.0, thr_min=vad.THR_MIN):
    """Write a leveled copy of src to dst. Returns the gain curve (dB per 20 ms frame)."""
    samples, rate = vad.read_mono16(src)
    dbs = vad.frame_db(samples, rate)
    if not dbs:
        gains = [0.0]
    else:
        gains = gain_curve(dbs, target_db, max_gain_db, min_gain_db, window_s, smooth_s,
                           gap_floor_db, thr_min)
    lin = [10 ** (x / 20) for x in gains]
    nf = max(1, int(rate * vad.FRAME_S))
    out = array.array("h", bytes(2 * len(samples)))
    last = len(lin) - 1
    for i, s in enumerate(samples):
        f = i / nf - 0.5  # interpolate between frame centres
        k = int(f) if f > 0 else 0
        if k >= last:
            g = lin[last]
        else:
            t = f - k if f > 0 else 0.0
            g = lin[k] + (lin[k + 1] - lin[k]) * t
        v = int(s * g)
        out[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)
    if sys.byteorder == "big":
        out.byteswap()
    with wave.open(str(dst), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(out.tobytes())
    return gains
