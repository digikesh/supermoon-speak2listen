"""Is someone speaking? Silero VAD (models/silero_vad.onnx, MIT licence).

A level check alone reads a fan, music or a loud room as "voice". Silero is a small neural
net trained on speech, so it tells speech from noise. On the Pi 4 it runs at ~25x real time.
Stream runs it live on the session mic (the listener and the hang-up check); probabilities()
runs it over a file (the murmur's phrase cutting).
It needs onnxruntime from PyPI (Debian's build crashes on the Pi 4 CPU). If onnxruntime
or the model is missing, every call returns None and the booth falls back to the level
check alone.
"""
import collections
import logging
import os
import subprocess
import tempfile
import threading
from pathlib import Path

log = logging.getLogger("s2l.speech")

MODEL = Path(__file__).resolve().parent.parent / "models" / "silero_vad.onnx"
RATE = 16000
CHUNK = 512          # 32 ms at 16 kHz
CONTEXT = 64         # samples carried over from the previous chunk (Silero v5)
CHUNK_S = CHUNK / RATE

_sess = None
_lock = threading.Lock()
_failed = False


def _session():
    global _sess, _failed
    if os.environ.get("S2L_SPEECH") == "off":   # the test suite's fake tone "voices"
        return None
    if _sess is not None or _failed:
        return _sess
    with _lock:
        if _sess is None and not _failed:
            try:
                import onnxruntime as ort
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1      # leave the other cores to the mixer
                opts.inter_op_num_threads = 1
                _sess = ort.InferenceSession(str(MODEL), sess_options=opts,
                                             providers=["CPUExecutionProvider"])
            except Exception as e:   # not installed, model missing, unsupported CPU
                _failed = True
                log.warning("speech model unavailable, level check only: %s", e)
    return _sess


def available():
    return _session() is not None


def probabilities(path, start_s=0.0, end_s=None):
    """Speech probability per 32 ms chunk of [start_s, end_s) of the file, or None."""
    sess = _session()
    if sess is None:
        return None
    import numpy as np
    with tempfile.TemporaryDirectory() as td:
        pcm = Path(td) / "s.raw"
        trim = ["trim", f"{max(0.0, start_s):.3f}"]
        if end_s is not None:
            trim.append(f"={max(start_s, end_s):.3f}")
        subprocess.run(["sox", "-V1", str(path), "-t", "raw", "-e", "float", "-b", "32",
                        "-c", "1", "-r", str(RATE), str(pcm), *trim],
                       check=True, capture_output=True)
        x = np.fromfile(pcm, dtype="<f4")
    state = np.zeros((2, 1, 128), dtype=np.float32)
    ctx = np.zeros(CONTEXT, dtype=np.float32)
    sr = np.array(RATE, dtype=np.int64)
    out = []
    for i in range(0, len(x) - CHUNK + 1, CHUNK):
        chunk = x[i:i + CHUNK]
        inp = np.concatenate([ctx, chunk])[None, :]
        p, state = sess.run(None, {"input": inp, "state": state, "sr": sr})
        out.append(float(p[0][0]))
        ctx = chunk[-CONTEXT:]
    return out


def speech_s(path, start_s=0.0, end_s=None, threshold=0.5):
    """Seconds of the file Silero hears as speech, or None (model unavailable / error)."""
    try:
        probs = probabilities(path, start_s, end_s)
    except Exception as e:
        log.warning("speech check failed, level check only: %s", e)
        return None
    if probs is None:
        return None
    return sum(1 for p in probs if p >= threshold) * CHUNK_S


MIN_RUN = 3   # chunks (~100 ms) of speech in a row to count as words, not a click


def edges(probs, threshold=0.5, min_run=MIN_RUN):
    """(speech_s, first_s, last_s): seconds of speech, and the start of the first / end
    of the last run of at least min_run speech chunks (None, None if there is none)."""
    sp = [p >= threshold for p in probs]
    first = last = None
    run = 0
    for i, v in enumerate(sp):
        run = run + 1 if v else 0
        if run == min_run:
            if first is None:
                first = (i - min_run + 1) * CHUNK_S
        if v and run >= min_run:
            last = (i + 1) * CHUNK_S
    return sum(sp) * CHUNK_S, first, last


Chunk = collections.namedtuple("Chunk", "t prob x")   # end time (s), probability, 16 kHz


class Stream:
    """Live speech detection on the session's mic while it is being recorded.
    feed() raw 16-bit mono PCM at `rate`; it returns one Chunk per 32 ms analysed:
      t     seconds analysed so far, at the end of this chunk
      prob  Silero's speech probability, or None when the model is unavailable
      x     the chunk itself, 512 float32 samples at 16 kHz (for the level and prosody)
    and keeps:
      speaking  the last chunk's flag (prob >= threshold)
      first / last  start of the first / end of the latest words (s), None until then
      speech_s  seconds of speech so far"""

    def __init__(self, rate, threshold=0.5):
        import numpy as np
        self.np = np
        self.sess = _session()
        self.ok = self.sess is not None
        self.rate, self.thr = rate, threshold
        self.t, self.first, self.last, self.run = 0.0, None, None, 0
        self.speech_s, self.speaking = 0.0, False
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.ctx = np.zeros(CONTEXT, dtype=np.float32)
        self.buf = np.zeros(0, dtype=np.float32)
        self.sr = np.array(RATE, dtype=np.int64)
        self.k = rate // RATE if rate % RATE == 0 else 0
        self.rest = np.zeros(0, dtype=np.float32)

    def _to16k(self, x):
        np = self.np
        if self.rate == RATE:
            return x
        if self.k:   # 48 kHz: average each 3 samples (low-pass and decimate in one)
            x = np.concatenate([self.rest, x])
            n = len(x) // self.k * self.k
            self.rest = x[n:]
            return x[:n].reshape(-1, self.k).mean(axis=1)
        n = int(len(x) * RATE / self.rate)
        return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype("f4")

    def feed(self, pcm):
        np = self.np
        x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        self.buf = np.concatenate([self.buf, self._to16k(x)])
        out = []
        while len(self.buf) >= CHUNK:
            chunk, self.buf = self.buf[:CHUNK], self.buf[CHUNK:]
            prob = None
            if self.ok:
                inp = np.concatenate([self.ctx, chunk])[None, :]
                p, self.state = self.sess.run(None, {"input": inp, "state": self.state,
                                                     "sr": self.sr})
                prob = float(p[0][0])
            self.ctx = chunk[-CONTEXT:]
            self.t += CHUNK_S
            self.speaking = prob is not None and prob >= self.thr
            if self.speaking:
                self.speech_s += CHUNK_S
                self.run += 1
                if self.run >= MIN_RUN:
                    if self.first is None:
                        self.first = self.t - self.run * CHUNK_S
                    self.last = self.t
            else:
                self.run = 0
            out.append(Chunk(self.t, prob, chunk))
        return out


def band_db(x, lo=300.0, hi=3400.0, rate=RATE):
    """Voice-band level of one chunk (float samples), in dBFS: the "close speech" test."""
    import numpy as np
    if len(x) == 0:
        return -120.0
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    f = np.fft.rfftfreq(len(x), 1.0 / rate)
    band = spec[(f >= lo) & (f <= hi)].sum()
    # Hann window power gain (0.375) and the one-sided spectrum: scale back to mean square
    ms = 2.0 * band / (len(x) ** 2 * 0.375)
    return float(10 * np.log10(ms + 1e-12))


class Tail:
    """The live mic: reads the WAV that arecord is still writing. Each read() returns the
    new PCM bytes (whole 16-bit samples) since the last one."""

    def __init__(self, path):
        self.path, self.pos = Path(path), None

    def read(self):
        try:
            with open(self.path, "rb") as f:
                if self.pos is None:
                    i = f.read(4096).find(b"data")
                    if i < 0:
                        return b""
                    self.pos = i + 8
                f.seek(self.pos)
                data = f.read()
        except OSError:
            return b""
        data = data[:len(data) - len(data) % 2]
        self.pos += len(data)
        return data
