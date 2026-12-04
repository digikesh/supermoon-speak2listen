"""Voice activity analysis (stdlib only).

Deliberately NOT peak-relative (that is what cut voices off in the AHG build):
threshold = clamp(noise_floor + 12 dB, -55, -48) dBFS. The ceiling of -48 means a take
that is all speech can never push the threshold above quiet speech. The noise floor
is the lower of the 10th-percentile frame and the lead-in frames (the moments right
after the "speak now" tone, before people start talking).
Used only for validity and edge-trim times; nothing inside a message is ever removed.
"""
import array
import math
import sys
import wave

FRAME_S = 0.02
MIN_RUN = 3          # frames (60 ms) to open a voiced region
HANGOVER = 15        # frames (300 ms) a region stays open after the last voiced frame
REL_DB = 12.0
THR_MIN, THR_MAX = -55.0, -48.0
LEAD_FRAMES = 12     # 240 ms lead-in used for the noise floor


def _db(rms):
    return 20 * math.log10(rms / 32768.0) if rms > 0 else -120.0


def read_mono16(path):
    with wave.open(str(path), "rb") as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"expected 16-bit WAV, got {width * 8}-bit")
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - len(raw) % 2])
    if sys.byteorder == "big":
        samples.byteswap()
    if ch > 1:
        samples = array.array("h", samples[::ch])
    return samples, rate


def frame_db(samples, rate):
    n = max(1, int(rate * FRAME_S))
    out = []
    for i in range(0, len(samples) - n + 1, n):
        chunk = samples[i:i + n]
        out.append(_db(math.sqrt(sum(s * s for s in chunk) / n)))
    return out


def loud_level_db(path, pct=0.9):
    """Level of the loud end of a file (90th-percentile 20 ms frame), in dBFS."""
    samples, rate = read_mono16(path)
    dbs = sorted(frame_db(samples, rate))
    return dbs[min(len(dbs) - 1, int(len(dbs) * pct))] if dbs else -120.0


def segment(dbs, thr_min=THR_MIN):
    """Frame dBs -> (floor_db, threshold_db, voiced flags, regions [[a, b), ...]).
    thr_min: lowest allowed threshold. -55 for raw audio; a denoised take can go lower
    (its floor is ~-80), which is what lets whispers through."""
    floor = sorted(dbs)[len(dbs) // 10]
    lead = sorted(dbs[:LEAD_FRAMES])
    if len(lead) >= 3:
        floor = min(floor, lead[len(lead) // 2])
    thr = min(max(floor + REL_DB, thr_min), THR_MAX)
    voiced = [d >= thr for d in dbs]
    regions, i = [], 0
    while i < len(voiced):
        if voiced[i]:
            j = i
            while j < len(voiced) and voiced[j]:
                j += 1
            if j - i >= MIN_RUN:
                if regions and i - regions[-1][1] <= HANGOVER:
                    regions[-1][1] = j
                else:
                    regions.append([i, j])
            i = j
        else:
            i += 1
    return floor, thr, voiced, regions


def analyze(path, start_s=0.0, end_s=None, thr_min=THR_MIN):
    """Analyse [start_s, end_s) of the file. Times in the result are file times."""
    samples, rate = read_mono16(path)
    duration = len(samples) / rate if rate else 0.0
    a = max(0, int(start_s * rate))
    b = len(samples) if end_s is None else min(len(samples), int(end_s * rate))
    win = samples[a:b] if b > a else array.array("h")
    off = a / rate if rate else 0.0
    dbs = frame_db(win, rate)
    peak = max((abs(s) for s in win), default=0)
    if not dbs:
        return {"duration": duration, "voiced_s": 0.0, "first": None, "last": None,
                "floor_db": -120.0, "threshold_db": thr_min, "voiced_rms_db": -120.0,
                "peak_db": _db(peak)}
    floor, thr, voiced, regions = segment(dbs, thr_min)

    vframes = [k for a, b in regions for k in range(a, b) if voiced[k]]
    if vframes:
        power = sum(10 ** (dbs[k] / 10) for k in vframes) / len(vframes)
        vrms = 10 * math.log10(power)
    else:
        vrms = -120.0
    return {
        "duration": duration,
        "voiced_s": len(vframes) * FRAME_S,
        "first": off + regions[0][0] * FRAME_S if regions else None,
        "last": off + regions[-1][1] * FRAME_S if regions else None,
        "floor_db": floor,
        "threshold_db": thr,
        "voiced_rms_db": vrms,
        "peak_db": _db(peak),
    }


VOICE_BAND = "300-3400"
TALK_DB = -55.0      # voice-band frame level that counts as voice (Mic capture at 100 %)


def voice_band_dbs(path):
    """20 ms frame levels (dBFS) of the file, in the voice band only (300-3400 Hz)."""
    import subprocess
    import tempfile
    from pathlib import Path as _P
    with tempfile.TemporaryDirectory() as td:
        band = _P(td) / "band.wav"
        subprocess.run(["sox", "-V1", str(path), "-b", "16", str(band), "sinc", VOICE_BAND],
                       check=True, capture_output=True)
        samples, rate = read_mono16(band)
    return frame_db(samples, rate)


def voice_band_s(path, talk_db=TALK_DB):
    """Seconds of the file at or above talk_db in the voice band. Near 0 for a silent
    line; anyone speaking (or a loud room) gives far more. Used for the silence nudge."""
    return sum(1 for x in voice_band_dbs(path) if x >= talk_db) * FRAME_S


def is_talking(path, min_voiced_s=0.25, min_spread_db=8.0):
    """Short capture -> is someone speaking into it?

    Judged in the voice band only (300-3400 Hz): the handset's low rumble reads ~-45 dBFS
    full-band even resting on the cradle, but in the voice band a resting handset sits at
    ~-65 and barely moves (2-3 dB), while talking or whispering puts 0.3-1.0 s of every
    second above -55 and swings 12-36 dB (measured on the booth handset 20261201).
    Both must hold: enough voice-band level AND a fluctuating (syllable-like) level.
    """
    dbs = voice_band_dbs(path)
    if len(dbs) < 10:
        return False
    voiced_s = sum(1 for x in dbs if x >= TALK_DB) * FRAME_S
    srt = sorted(dbs)
    spread = srt[int(len(srt) * 0.9)] - srt[int(len(srt) * 0.1)]
    return voiced_s >= min_voiced_s and spread >= min_spread_db
