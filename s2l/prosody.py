"""Prosody for the listener (brief section 4.1): pitch, loudness and a filler measure,
judged against this visitor's own running statistics. numpy only.

Fed one 32 ms chunk at a time (512 samples at 16 kHz, float32 -1..1) together with the
listener's speaking flag for that chunk. Internally it works in 40 ms frames with a
10 ms hop. Pitch (YIN) is only computed on speaking frames; frames that are not speaking
(silence, or the listener's own line leaking back) never enter the statistics.

YIN measures the period of the waveform, not the strongest spectral peak, so it still
finds a fundamental that the telephone band has removed: harmonics 3, 4, 5... of 100 Hz
repeat every 10 ms just as the full voice does.
"""
from collections import deque

import numpy as np

WIN_S = 0.040        # analysis frame
HOP_S = 0.010        # frame step
F_MIN, F_MAX = 70.0, 400.0
YIN_THRESHOLD = 0.25  # frames whose best dip is above this are unvoiced / low confidence
MIN_DB = -60.0       # quieter frames get no pitch
REF_HZ = 100.0       # semitones are counted from here

MOVE_WIN_S = 0.300   # final pitch movement: last 150-300 ms of voiced speech
MOVE_MIN_S = 0.140
END_WIN_S = 0.500    # low-pitch stretch and loudness: last 500 ms of the phrase
VAR_WIN_S = 2.0      # pitch variation of "the last phrase"
FILLER_S = 0.150     # an "um": at least this much flat, steady voice at the very end
FILLER_PITCH_ST = 1.0   # total pitch change allowed over that stretch
FILLER_DB_SD = 1.5      # loudness spread allowed
FILLER_CENTROID_CV = 0.10  # spectral centroid spread allowed (relative)
MIN_PITCH_STATS = 100   # voiced frames (1 s) before the 26th percentile means anything


def st_to_hz(st):
    return REF_HZ * 2.0 ** (st / 12.0)


def yin(frames, rate, threshold=YIN_THRESHOLD):
    """Pitch in Hz per row of `frames` (shape F x W), NaN where no clear period."""
    frames = np.atleast_2d(np.asarray(frames, dtype=np.float64))
    n_fr, w = frames.shape
    tau_max = int(rate / F_MIN)
    tau_min = int(rate / F_MAX)
    n = w - tau_max                      # integration window
    nfft = 1 << int(np.ceil(np.log2(w + n)))
    x = frames - frames.mean(axis=1, keepdims=True)
    # r[tau] = sum_j x[j] * x[j + tau], j < n, through the FFT
    a = np.fft.rfft(x[:, :n], nfft)
    b = np.fft.rfft(x, nfft)
    r = np.fft.irfft(np.conj(a) * b, nfft)[:, :tau_max + 1]
    c = np.concatenate([np.zeros((n_fr, 1)), np.cumsum(x * x, axis=1)], axis=1)
    taus = np.arange(tau_max + 1)
    e_tau = c[:, taus + n] - c[:, taus]
    d = c[:, n:n + 1] + e_tau - 2.0 * r            # difference function
    d[:, 0] = 0.0
    cum = np.cumsum(d[:, 1:], axis=1)
    dn = np.ones_like(d)
    dn[:, 1:] = d[:, 1:] * taus[1:] / np.maximum(cum, 1e-12)   # cumulative mean normalised
    out = np.full(n_fr, np.nan)
    for i in range(n_fr):
        row = dn[i]
        below = np.nonzero(row[tau_min:tau_max] < threshold)[0]
        if not len(below):
            continue
        tau = tau_min + below[0]
        while tau + 1 < tau_max and row[tau + 1] < row[tau]:
            tau += 1                       # walk down to the bottom of the dip
        y0, y1, y2 = row[tau - 1], row[tau], row[tau + 1]
        den = y0 - 2 * y1 + y2
        shift = 0.5 * (y0 - y2) / den if abs(den) > 1e-12 else 0.0
        out[i] = rate / (tau + float(np.clip(shift, -1, 1)))
    return out


def _median3(v):
    """3-point median smoothing (ends kept)."""
    v = np.asarray(v, dtype=float)
    if len(v) < 3:
        return v
    m = np.median(np.stack([v[:-2], v[1:-1], v[2:]]), axis=0)
    return np.concatenate([v[:1], m, v[-1:]])


class Prosody:
    def __init__(self, rate=16000):
        self.rate = rate
        self.win = int(round(WIN_S * rate))
        self.hop = int(round(HOP_S * rate))
        self._hann = np.hanning(self.win)
        self._freqs = np.fft.rfftfreq(self.win, 1.0 / rate)
        self.reset()

    def reset(self):
        """Forget the visitor: call at the start of every session."""
        self.buf = np.zeros(0, dtype=np.float32)
        self.total = 0                 # samples received
        self.buf_start = 0             # absolute sample index of buf[0]
        self.next_frame = 0            # absolute sample index of the next frame start
        # recent frames: (t_end, speaking, db, pitch_st or nan, centroid_hz)
        self.frames = deque(maxlen=int(3.0 / HOP_S))
        # per-visitor statistics, speaking frames only (about 2 min of voice)
        self.pitch_stats = deque(maxlen=12000)
        self.db_stats = deque(maxlen=12000)

    # ---- feeding --------------------------------------------------------------------
    def update(self, t, samples, speaking):
        """One chunk of audio ending at time t (seconds)."""
        x = np.asarray(samples, dtype=np.float32).ravel()
        self.buf = np.concatenate([self.buf, x])
        self.total += len(x)
        starts = []
        while self.next_frame + self.win <= self.total:
            starts.append(self.next_frame)
            self.next_frame += self.hop
        if starts:
            idx = np.array(starts) - self.buf_start
            frames = np.stack([self.buf[i:i + self.win] for i in idx]).astype(np.float64)
            db = 10.0 * np.log10(np.mean(frames * frames, axis=1) + 1e-12)
            pitch = np.full(len(starts), np.nan)
            cent = np.full(len(starts), np.nan)
            if speaking:
                loud = db > MIN_DB
                if loud.any():
                    hz = yin(frames[loud], self.rate)
                    pitch[loud] = 12.0 * np.log2(hz / REF_HZ)
                    spec = np.abs(np.fft.rfft(frames[loud] * self._hann, axis=1))
                    cent[loud] = (spec @ self._freqs) / np.maximum(spec.sum(axis=1), 1e-12)
            for i, s in enumerate(starts):
                t_end = t - (self.total - (s + self.win)) / self.rate
                self.frames.append((t_end, bool(speaking), float(db[i]),
                                    float(pitch[i]), float(cent[i])))
                if speaking:
                    self.db_stats.append(float(db[i]))
                    if not np.isnan(pitch[i]):
                        self.pitch_stats.append(float(pitch[i]))
        # keep only what the next frame needs
        keep_from = self.next_frame - self.buf_start
        if keep_from > 0:
            self.buf = self.buf[keep_from:]
            self.buf_start += keep_from

    # ---- reading --------------------------------------------------------------------
    def stats(self):
        """Running statistics of this visitor's voice."""
        p = np.array(self.pitch_stats)
        d = np.array(self.db_stats)
        return {
            "median_pitch_hz": round(st_to_hz(float(np.median(p))), 1) if len(p) else None,
            "pitch_sd_st": round(float(np.std(p)), 2) if len(p) else None,
            "median_db": round(float(np.median(d)), 1) if len(d) else None,
            "loud_sd_db": round(float(np.std(d)), 2) if len(d) else None,
            "voiced_s": round(len(p) * HOP_S, 2),
        }

    def phrase_end_cues(self):
        """Features of the most recent phrase, relative to this visitor.
        pitch_move_st: signed pitch change over the last 150-300 ms of voiced speech
        low_pitch_ms:  longest stretch in the last 500 ms below the visitor's 26th
                       percentile pitch (0 until there is 1 s of voiced speech)
        loud_z:        loudness of the last 500 ms against the visitor's usual (z-score)
        rel_db:        the same in dB (last 500 ms minus the visitor's median)
        level_db:      loudness of the last 500 ms, dBFS
        pitch_var:     pitch spread of the last ~2 s, semitones
        pitch_sd:      the visitor's usual pitch spread, semitones
        filler:        the phrase ends on a held, flat, steady sound ("um", "uh")"""
        cues = {"pitch_move_st": 0.0, "low_pitch_ms": 0.0, "loud_z": 0.0, "rel_db": 0.0,
                "pitch_var": 0.0, "pitch_sd": 0.0, "filler": False, "level_db": None}
        fr = [f for f in self.frames if f[1]]
        if not fr:
            return cues
        t_end = fr[-1][0]
        t = np.array([f[0] for f in fr])
        db = np.array([f[2] for f in fr])
        st = np.array([f[3] for f in fr])
        cent = np.array([f[4] for f in fr])
        d_all = np.array(self.db_stats)
        p_all = np.array(self.pitch_stats)

        last = t > t_end - END_WIN_S
        level = float(10 * np.log10(np.mean(10 ** (db[last] / 10))))
        cues["level_db"] = round(level, 2)
        if len(d_all) > 1:
            rel = level - float(np.median(d_all))
            cues["rel_db"] = round(rel, 2)
            cues["loud_z"] = round(rel / max(float(np.std(d_all)), 1.0), 2)
        if len(p_all) > 1:
            cues["pitch_sd"] = round(float(np.std(p_all)), 2)

        voiced = ~np.isnan(st)
        recent = (t > t_end - VAR_WIN_S) & voiced
        if recent.sum() > 2:
            cues["pitch_var"] = round(float(np.std(st[recent])), 2)

        # final pitch movement over the last voiced stretch (up to 300 ms)
        if voiced.any():
            tv_end = t[voiced][-1]
            sel = voiced & (t > tv_end - MOVE_WIN_S)
            if sel.sum() >= 6 and t[sel][-1] - t[sel][0] >= MOVE_MIN_S:
                s = _median3(st[sel])
                cues["pitch_move_st"] = round(float(np.mean(s[-3:]) - np.mean(s[:3])), 2)

        # longest low-pitch stretch in the last 500 ms (frames must be adjacent)
        if len(p_all) >= MIN_PITCH_STATS:
            p26 = float(np.percentile(p_all, 26))
            low = last & voiced & (np.nan_to_num(st, nan=1e9) < p26)
            best = run = 0
            prev_t = None
            for ti, lo in zip(t, low):
                adjacent = prev_t is not None and ti - prev_t < 1.5 * HOP_S
                run = (run + 1 if adjacent else 1) if lo else 0
                best = max(best, run)
                prev_t = ti if lo else None
            cues["low_pitch_ms"] = round(best * HOP_S * 1000.0, 1)

        # filler: the final FILLER_S all voiced, with flat pitch, steady level and timbre
        tail = t > t_end - FILLER_S - 1e-6
        n_tail = int(tail.sum())
        if (n_tail >= int(FILLER_S / HOP_S) - 1 and voiced[tail].all()
                and t[tail][-1] - t[tail][0] >= FILLER_S - 2 * HOP_S):
            s = _median3(st[tail])
            slope = np.polyfit(t[tail] - t[tail][0], s, 1)[0]
            change = abs(slope) * (t[tail][-1] - t[tail][0])
            c = cent[tail]
            steady = (np.std(db[tail]) < FILLER_DB_SD
                      and np.std(c) / max(np.mean(c), 1.0) < FILLER_CENTROID_CV)
            cues["filler"] = bool(change < FILLER_PITCH_ST and np.ptp(s) < 2 * FILLER_PITCH_ST
                                  and steady)
        return cues
