"""One always-open output stream to the earpiece, mixed in Python (numpy).

Why: with one player process per sound, the line went dead between sounds (and during
recording), nothing could play over anything else, and every sound paid a device open.
Here a single sox process holds the playback device for good and applies the earpiece EQ;
a thread feeds it 10 ms blocks mixed from three layers:

    ambience   a long loop that never stops (the open line), crossfaded on change,
               ducked under voices, lowered while the visitor speaks
    voices     what the engine plays (play() returns a handle with poll()/kill())
    triggers   fire-and-forget one-shots (the paddle thocks), mixed in the next block

Rest (set_rest): with the handset down nobody hears the line, so the ambience fades out
and the scape stops rendering altogether (its clock pauses). The stream stays open, fed
silence, so a thock or the next pickup is still heard at once.

Latency: the feeder keeps only `lead_ms` of audio queued in the pipe (FIONREAD), so a
trigger is heard about lead_ms + the device buffer after it is fired.

The mixer runs in its OWN PROCESS (MixerClient): in the service process, busy Python
threads (the take worker) starve a feeder thread of the GIL and the stream drops out.
"""
import multiprocessing as mp
import fcntl
import logging
import os
import subprocess
import termios
import threading
import time
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger("s2l.mixer")

RATE = 24000
BLOCK = 240          # 10 ms
F_SETPIPE_SZ = 1031  # linux


def db(x):
    return 10.0 ** (x / 20.0)


def load(path, rate=RATE):
    """WAV -> float32 mono at `rate` (converted by sox if needed)."""
    path = Path(path)
    with wave.open(str(path), "rb") as w:
        ok = (w.getframerate() == rate and w.getnchannels() == 1 and w.getsampwidth() == 2)
        if ok:
            raw = w.readframes(w.getnframes())
    if not ok:
        r = subprocess.run(["sox", "-q", "-V1", str(path), "-t", "raw", "-e", "signed-integer",
                            "-b", "16", "-c", "1", "-r", str(rate), "-"],
                           capture_output=True, check=True)
        raw = r.stdout
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


class Voice:
    """Handle for a sound played through the mixer (same shape as audio._Proc)."""

    def __init__(self, data, gain=1.0, duck=False):
        self.data, self.pos, self.gain, self.duck = data, 0, gain, duck
        self.fade = None        # samples left in a kill fade-out
        self.rc = None          # None while playing, 0 done, 1 device lost

    def poll(self):
        return self.rc

    def kill(self):
        if self.rc is None and self.fade is None:
            self.fade = int(0.015 * RATE)

    def stop(self):
        self.kill()


class _Loop:
    """An ambience layer: a looping array, or a live source with render(n) (s2l/scape.py)."""

    def __init__(self, data, gain, target, ramp):
        self.data, self.pos = data, 0
        self.gain, self.target, self.ramp = gain, target, ramp

    def render(self, n):
        if hasattr(self.data, "render"):
            return self.data.render(n)
        idx = (self.pos + np.arange(n)) % len(self.data)
        self.pos = (self.pos + n) % len(self.data)
        return self.data[idx]


class Mixer:
    def __init__(self, device, fx=(), lead_ms=40, duck_db=-8.0, sink_cmd=None, buffer=512):
        self.device, self.fx, self.lead_ms, self.duck = device, list(fx), lead_ms, db(duck_db)
        self.buffer = buffer       # sox --buffer (bytes): sets the ALSA period/buffer size
        self.sink_cmd = sink_cmd   # tests: write the stream somewhere else
        self.voices, self.loops = [], []
        self.level = 1.0           # ambience level (set_ambience_level), ramped
        self.level_target, self.level_ramp = 1.0, 0.0
        self.duck_now = 1.0
        self.rest, self.rest_gain, self.rest_ramp = False, 1.0, 0.0
        self._silence = None
        self.mu = threading.Lock()
        self.proc = None
        self.underruns = 0
        self._stop = threading.Event()
        self._cache = {}
        self.thread = None

    # ---------- control (any thread) ----------
    def start(self):
        self._open()
        self.thread = threading.Thread(target=self._run, name="mixer", daemon=True)
        self.thread.start()
        return self

    def close(self):
        self._stop.set()
        if self.thread:
            self.thread.join(1)
        self._close_sink()

    def play(self, path, gain_db=0.0, duck=False):
        v = Voice(load(path), db(gain_db), duck)
        if not self.alive():
            v.rc = 1
            return v
        with self.mu:
            self.voices.append(v)
        return v

    def trigger(self, path, gain_db=0.0):
        """One-shot (cached): heard in the next block."""
        p = Path(path)
        key = (str(p), p.stat().st_mtime)
        data = self._cache.get(key)
        if data is None:
            data = self._cache[key] = load(p)
        with self.mu:
            self.voices.append(Voice(data, db(gain_db)))

    def set_ambience(self, path, gain_db=0.0, fade_s=2.0):
        """Crossfade to a new ambience (None = fade to silence). A .json path is a scape
        manifest: the live generative scape (s2l/scape.py) instead of a fixed loop."""
        ramp = 1.0 / max(1, int(fade_s * RATE / BLOCK))
        if path is None:
            new = None
        elif str(path).endswith(".json"):
            from .scape import Scape, load_bank
            new = _Loop(Scape(load_bank(path, load)), 0.0, db(gain_db), ramp)
        else:
            new = _Loop(load(path), 0.0, db(gain_db), ramp)
        with self.mu:
            for lp in self.loops:
                lp.target, lp.ramp = 0.0, ramp
            if new is not None:
                self.loops.append(new)

    def set_ambience_level(self, gain_db, fade_s=0.5):
        with self.mu:
            self.level_target = db(gain_db)
            self.level_ramp = abs(self.level_target - self.level) / max(1, int(fade_s * RATE / BLOCK))

    def set_rest(self, rest, fade_s=3.0):
        """rest=True: fade the ambience out, then stop rendering it (the handset is down).
        rest=False: start it again, fading in over fade_s."""
        with self.mu:
            self.rest = bool(rest)
            self.rest_ramp = 1.0 / max(1, int(fade_s * RATE / BLOCK))

    def resting(self):
        """Fully at rest: the ambience has faded out and nothing is rendering."""
        return self.rest and self.rest_gain <= 0.0

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    # ---------- the stream ----------
    def _open(self):
        cmd = self.sink_cmd or ["sox", "-q", "-V1", "--buffer", str(self.buffer),
                                "-t", "raw", "-e", "signed-integer", "-b", "16", "-c", "1",
                                "-r", str(RATE), "-", "-t", "alsa", self.device, *self.fx]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)
        try:
            fcntl.fcntl(self.proc.stdin.fileno(), F_SETPIPE_SZ, 4096)
        except OSError:
            pass
        log.info("output stream open on %s", self.device)

    def _close_sink(self):
        if self.proc:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(1)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def _queued(self, fd):
        try:
            return int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, b"\0\0\0\0"), "little")
        except OSError:
            return 0

    def _run(self):
        lead = int(self.lead_ms / 1000 * RATE) * 2
        retry = 0.0
        while not self._stop.is_set():
            if not self.alive():
                with self.mu:   # device gone: every playing voice fails now
                    for v in self.voices:
                        v.rc = 1
                    self.voices = []
                if time.monotonic() >= retry:
                    err = b""
                    if self.proc and self.proc.stderr:
                        try:
                            err = self.proc.stderr.read() or b""
                        except OSError:
                            pass
                    log.warning("output stream closed (%s); reopening",
                                err.decode(errors="replace").strip()[-200:] or "no message")
                    retry = time.monotonic() + 2.0
                    try:
                        self._open()
                    except OSError as e:
                        log.warning("output stream: %s", e)
                time.sleep(0.05)
                continue
            fd = self.proc.stdin.fileno()
            if self._queued(fd) >= lead:
                time.sleep(0.005 if self.resting() else 0.002)
                continue
            block = self.mix_block()
            try:
                os.write(fd, block)
            except (BrokenPipeError, OSError):
                continue

    def mix_block(self, n=BLOCK):
        with self.mu:
            target = 0.0 if self.rest else 1.0
            if self.rest_gain != target:
                d = target - self.rest_gain
                self.rest_gain += max(-self.rest_ramp, min(self.rest_ramp, d)) if self.rest_ramp else d
            if self.rest_gain <= 0.0 and not self.voices:   # at rest: nothing to compute
                if self._silence is None or len(self._silence) != 2 * n:
                    self._silence = bytes(2 * n)
                return self._silence
        out = np.zeros(n, dtype=np.float32)
        with self.mu:
            ducking = any(v.duck and v.rc is None for v in self.voices)
            dt = self.duck if ducking else 1.0
            # duck: 150 ms down, 600 ms back up
            step = (1.0 - self.duck) * n / RATE / (0.15 if dt < self.duck_now else 0.6)
            self.duck_now = (max(dt, self.duck_now - step) if dt < self.duck_now
                             else min(dt, self.duck_now + step))
            if self.level != self.level_target:
                d = self.level_target - self.level
                self.level += max(-self.level_ramp, min(self.level_ramp, d)) if self.level_ramp else d
            amb = self.level * self.duck_now * self.rest_gain
            for lp in (self.loops if self.rest_gain > 0.0 else ()):   # resting: paused
                g0 = lp.gain
                if lp.gain != lp.target:
                    d = lp.target - lp.gain
                    lp.gain += max(-lp.ramp, min(lp.ramp, d))
                out += lp.render(n) * np.linspace(g0, lp.gain, n, dtype=np.float32) * amb
            self.loops = [lp for lp in self.loops if lp.gain > 0 or lp.target > 0]
            for v in self.voices:
                seg = v.data[v.pos:v.pos + n]
                g = np.full(len(seg), v.gain, dtype=np.float32)
                if v.fade is not None:
                    k = min(len(seg), v.fade)
                    g[:k] *= np.linspace(v.fade / (0.015 * RATE), 0, k, dtype=np.float32)
                    g[k:] = 0
                    v.fade -= k
                out[:len(seg)] += seg * g
                v.pos += n
                if v.pos >= len(v.data) or (v.fade is not None and v.fade <= 0):
                    v.rc = 0
            self.voices = [v for v in self.voices if v.rc is None]
        np.clip(out, -1.0, 32767 / 32768, out=out)
        return (out * 32768.0).astype("<i2").tobytes()


# ---------- the mixer in its own process ----------

def _child(conn, kw):
    import signal
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        os.nice(-5)
    except OSError:
        pass
    m = Mixer(**kw).start()
    playing = {}
    while True:
        try:
            ready = conn.poll(0.01)
            msg = conn.recv() if ready else None
        except (EOFError, OSError):
            break
        if msg:
            op = msg[0]
            try:
                if op == "play":
                    playing[msg[1]] = m.play(msg[2], msg[3], msg[4])
                elif op == "kill":
                    v = playing.get(msg[1])
                    if v:
                        v.kill()
                elif op == "trigger":
                    m.trigger(msg[1], msg[2])
                elif op == "amb":
                    m.set_ambience(msg[1], msg[2], msg[3])
                elif op == "level":
                    m.set_ambience_level(msg[1], msg[2])
                elif op == "rest":
                    m.set_rest(msg[1], msg[2])
                elif op == "close":
                    break
            except Exception as e:   # a bad file must not kill the stream
                log.warning("mixer %s: %s", op, e)
                if op == "play":
                    conn.send(("done", msg[1], 1))
        for vid, v in list(playing.items()):
            if v.rc is not None:
                conn.send(("done", vid, v.rc))
                del playing[vid]
    m.close()


class _Handle:
    def __init__(self, client, vid):
        self.client, self.vid, self.rc = client, vid, None

    def poll(self):
        return self.rc

    def kill(self):
        if self.rc is None:
            self.client._send(("kill", self.vid))

    stop = kill


class MixerClient:
    """Parent side: same calls as Mixer, forwarded to the mixer process."""

    def __init__(self, **kw):
        ctx = mp.get_context("spawn")
        self.conn, child = ctx.Pipe()
        self.proc = ctx.Process(target=_child, args=(child, kw), name="s2l-mixer", daemon=True)
        self.proc.start()
        child.close()
        self.handles, self.n, self.mu = {}, 0, threading.Lock()
        threading.Thread(target=self._reader, name="mixer-rx", daemon=True).start()

    def _send(self, msg):
        with self.mu:
            try:
                self.conn.send(msg)
            except (OSError, BrokenPipeError):
                return False
        return True

    def _reader(self):
        while True:
            try:
                msg = self.conn.recv()
            except (EOFError, OSError):
                for h in list(self.handles.values()):
                    h.rc = 1
                return
            if msg[0] == "done":
                h = self.handles.pop(msg[1], None)
                if h:
                    h.rc = msg[2]

    def play(self, path, gain_db=0.0, duck=False):
        with self.mu:
            self.n += 1
            vid = self.n
        h = _Handle(self, vid)
        self.handles[vid] = h
        if not self.proc.is_alive() or not self._send(("play", vid, str(path), gain_db, duck)):
            self.handles.pop(vid, None)
            h.rc = 1
        return h

    def trigger(self, path, gain_db=0.0):
        self._send(("trigger", str(path), gain_db))

    def set_ambience(self, path, gain_db=0.0, fade_s=2.0):
        self._send(("amb", None if path is None else str(path), gain_db, fade_s))

    def set_ambience_level(self, gain_db, fade_s=0.5):
        self._send(("level", gain_db, fade_s))

    def set_rest(self, rest, fade_s=3.0):
        self._send(("rest", bool(rest), fade_s))

    def close(self):
        self._send(("close",))
        self.proc.join(2)
        if self.proc.is_alive():
            self.proc.terminate()
