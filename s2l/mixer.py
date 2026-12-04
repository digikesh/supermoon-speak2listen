"""One always-open output stream to the earpiece, mixed in Python (numpy).

Why: with one player process per sound, the line went dead between sounds (and during
recording), nothing could play over anything else, and every sound paid a device open.
Here a single sox process holds the playback device for good and applies the earpiece EQ;
a thread feeds it 10 ms blocks mixed from these layers:

    ambience   a long loop that never stops (the open line), crossfaded on change,
               ducked under voices, lowered while the visitor speaks
    voices     what the engine plays (play() returns a handle with poll()/kill() and the
               times it started and ended, for masking the listener's own lines)
    triggers   fire-and-forget one-shots (the paddle thocks), mixed in the next block
    murmur     past callers, far off: pre-rendered beds looped at a gain, crossfading
               (3 s) into the next bed when one runs out (brief 6.4)
    echo       the visitor's own voice, faint and late: live mic PCM from a pipe (live()),
               through s2l/echo.py (brief 6.1). Silent if echo.py is missing or refuses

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
        self.fade = None        # samples left in a kill fade-out (of fade_len)
        self.fade_len = 1
        self.rc = None          # None while playing, 0 done, 1 device lost
        # time.monotonic() when its first / last block went into the output stream
        # (it is heard about the output latency later)
        self.started = self.ended = None

    def poll(self):
        return self.rc

    def kill(self, fade_s=0.015):
        if self.rc is None and self.fade is None:
            self.fade = self.fade_len = max(1, int(fade_s * RATE))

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


class _Bed:
    """One murmur bed playing: its own crossfade gain (the layer gain is separate)."""

    def __init__(self, data, pos, gain, target, ramp):
        self.data, self.pos = data, pos % len(data)
        self.gain, self.target, self.ramp = gain, target, ramp
        self.next_started = False

    def render(self, n):
        idx = (self.pos + np.arange(n)) % len(self.data)
        self.pos += n
        return self.data[idx]


# 48 kHz mic -> 24 kHz: a short windowed-sinc low-pass at 7 kHz (flat to ~4 kHz, the echo
# keeps 300 Hz - 3 kHz anyway), then every 2nd sample
_DEC = np.sinc(7000 / 24000 * (np.arange(47) - 23)) * np.blackman(47)
_DEC = (_DEC / _DEC.sum()).astype(np.float32)


class Mixer:
    def __init__(self, device, fx=(), lead_ms=40, duck_db=-8.0, sink_cmd=None, buffer=512,
                 cfg=None):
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
        self.cfg = cfg             # the whole config, for the echo
        # murmur layer
        self.beds, self.bank, self.bank_i = [], [], 0
        self.m_gain, self.m_target, self.m_ramp = 0.0, 0.0, 0.0
        self.m_xfade = 3.0
        self.m_stopping = False    # murmur_stop: drop the beds once faded out
        self.rng = np.random.default_rng()
        # echo layer
        self.echo = None           # s2l.echo.Echo, made at the first live()
        self._echo_tried = False
        self.echo_speaking = None  # the speech model's flag from the main process
        self.mic_fd, self._new_mic = None, None
        self.mic_rate, self._mic_rem = RATE, b""
        self._dec_tail, self._dec_phase = np.zeros(len(_DEC) - 1, dtype=np.float32), 0
        self.echo_q = np.zeros(0, dtype=np.float32)
        self.echo_primed = False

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
        for fd in (self.mic_fd, self._new_mic and self._new_mic[0]):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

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

    # ---------- murmur ----------
    def murmur_bed(self, paths, start_s=None, xfade_s=3.0):
        """Start the murmur on paths[0] (at start_s, or a random point); when a bed runs
        out it crossfades into the next one in the list (round and round). Paths can be
        one path. The layer's gain is murmur_gain(); this only picks the beds."""
        if isinstance(paths, (str, Path)):
            paths = [paths]
        bank = [load(p) for p in paths]
        bank = [b for b in bank if len(b) > RATE]
        with self.mu:
            ramp = 1.0 / max(1, int(xfade_s * RATE / BLOCK))
            for b in self.beds:
                b.target, b.ramp = 0.0, ramp
            self.bank, self.bank_i, self.m_xfade = bank, 0, xfade_s
            self.m_stopping = False
            if bank:
                first = bank[0]
                pos = (int(start_s * RATE) if start_s is not None
                       else int(self.rng.integers(0, len(first))))
                self.beds.append(_Bed(first, pos, 0.0 if self.beds else 1.0, 1.0, ramp))

    def murmur_gain(self, gain_db, ramp_s=0.0):
        """The murmur layer's level (dB), ramped (linear in amplitude) over ramp_s."""
        with self.mu:
            self.m_stopping = False
            self.m_target = db(gain_db)
            self.m_ramp = abs(self.m_target - self.m_gain) / max(1, int(ramp_s * RATE / BLOCK))

    def murmur_stop(self, fade_s=3.0):
        """Fade the murmur out; the beds are dropped once it is silent."""
        with self.mu:
            self.m_target, self.m_stopping = 0.0, True
            self.m_ramp = self.m_gain / max(1, int(fade_s * RATE / BLOCK))

    # ---------- echo ----------
    def live(self, fd, rate=48000):
        """Read the mic from `fd` (the read end of a pipe of raw S16_LE mono PCM at `rate`,
        24000 or 48000) into the echo layer. Replaces any earlier pipe; EOF closes it."""
        if rate not in (RATE, 2 * RATE):
            raise ValueError(f"mic rate {rate}: 24000 or 48000 only")
        os.set_blocking(fd, False)
        self._ensure_echo()
        with self.mu:
            if self._new_mic is not None:
                os.close(self._new_mic[0])
            self._new_mic = (fd, rate)

    def _ensure_echo(self):
        """Make the echo layer on first use. Every echo_* call does this, so a gain sent
        before the mic pipe arrives is not lost (it used to be, on the first ending after
        a restart: the echo stayed muted)."""
        if not self._echo_tried:
            self._echo_tried = True
            self.echo = _make_echo(self.cfg)

    def echo_gain(self, gain_db, ramp_s=0.0):
        """Echo level relative to its configured level (0 dB = [echo] level_db), ramped."""
        self._ensure_echo()
        if self.echo:
            with self.mu:
                self.echo.set_gain(gain_db, ramp_s)

    def echo_mute(self, ramp_s=0.3):
        self._ensure_echo()
        if self.echo:
            with self.mu:
                self.echo.mute(ramp_s)

    def echo_reset(self):
        """New session: empty delay line, muted, watchdog trips cleared."""
        self._ensure_echo()
        if self.echo:
            with self.mu:
                self.echo.reset()

    def echo_trips(self):
        return getattr(self.echo, "trips", 0) if self.echo else 0

    def hush(self, fade_s=0.3):
        """Everything but the ambience fades out: voices, murmur, echo (RESET / PARKED)."""
        with self.mu:
            for v in self.voices:
                v.kill(fade_s)
        self.murmur_stop(fade_s)
        self.echo_mute(fade_s)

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

    def _read_mic(self):
        """Everything the mic pipe has for us now, as float32 at RATE (may be empty)."""
        if self._new_mic is not None:
            with self.mu:
                new, self._new_mic = self._new_mic, None
            if self.mic_fd is not None:
                os.close(self.mic_fd)
            self.mic_fd, self.mic_rate = new
            self._mic_rem = b""
        if self.mic_fd is None:
            return None
        chunks = []
        while True:
            try:
                b = os.read(self.mic_fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                b = b""
            if not b:   # the writer closed it
                os.close(self.mic_fd)
                self.mic_fd = None
                break
            chunks.append(b)
        raw = self._mic_rem + b"".join(chunks)
        cut = len(raw) // 2 * 2
        self._mic_rem = raw[cut:]
        x = np.frombuffer(raw[:cut], dtype="<i2").astype(np.float32) / 32768.0
        if self.mic_rate == 2 * RATE and len(x):
            y = np.concatenate([self._dec_tail, x])
            f = np.convolve(y, _DEC, mode="valid").astype(np.float32)   # one per new sample
            self._dec_tail = y[len(y) - (len(_DEC) - 1):]
            out = f[self._dec_phase::2]
            self._dec_phase = (self._dec_phase - len(x)) % 2
            x = out
        return x

    def _echo_block(self, mic, n):
        """n samples of echo. The mic arrives in bursts (every ~20 ms); its echo is queued
        and played out evenly, ~30 ms behind (the delay line setting allows for this)."""
        if mic is not None and len(mic) and self.echo is not None:
            out = self.echo.process(mic, self.echo_speaking)
            self.echo_q = np.concatenate([self.echo_q, out])
        q = self.echo_q
        if len(q) > int(0.15 * RATE):             # drifted behind: drop back to 60 ms
            q = q[len(q) - int(0.06 * RATE):]
        if not self.echo_primed:
            self.echo_primed = len(q) >= int(0.03 * RATE)
            self.echo_q = q
            return None
        seg, self.echo_q = q[:n], q[n:]
        if len(seg) < n:                          # ran dry: wait for the next burst
            self.echo_primed = False
            seg = np.pad(seg, (0, n - len(seg)))
        return seg

    def mix_block(self, n=BLOCK):
        mic = self._read_mic()
        with self.mu:
            target = 0.0 if self.rest else 1.0
            if self.rest_gain != target:
                d = target - self.rest_gain
                self.rest_gain += max(-self.rest_ramp, min(self.rest_ramp, d)) if self.rest_ramp else d
            if self.rest_gain <= 0.0 and not self.voices:   # at rest: nothing to compute
                self.echo_q, self.echo_primed = self.echo_q[:0], False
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
            if self.beds and self.rest_gain > 0.0:
                out += self._murmur(n) * self.rest_gain
            now = time.monotonic()
            for v in self.voices:
                seg = v.data[v.pos:v.pos + n]
                g = np.full(len(seg), v.gain, dtype=np.float32)
                if v.fade is not None:
                    k = min(len(seg), v.fade)
                    g[:k] *= np.linspace(v.fade / v.fade_len, 0, k, dtype=np.float32)
                    g[k:] = 0
                    v.fade -= k
                out[:len(seg)] += seg * g
                if v.started is None:
                    v.started = now
                v.pos += n
                if v.pos >= len(v.data) or (v.fade is not None and v.fade <= 0):
                    v.rc, v.ended = 0, now
            self.voices = [v for v in self.voices if v.rc is None]
            e = self._echo_block(mic, n)
            if e is not None:
                out += e * self.rest_gain
        np.clip(out, -1.0, 32767 / 32768, out=out)
        return (out * 32768.0).astype("<i2").tobytes()

    def _murmur(self, n):
        """The murmur layer (under self.mu): the beds, crossfading, times the layer gain."""
        g0 = self.m_gain
        if self.m_gain != self.m_target:
            d = self.m_target - self.m_gain
            self.m_gain += max(-self.m_ramp, min(self.m_ramp, d)) if self.m_ramp else d
        cur = self.beds[-1]
        xf = int(self.m_xfade * RATE)
        if self.bank and not cur.next_started and len(cur.data) - cur.pos <= xf:
            cur.next_started = True          # this bed runs out: crossfade into the next
            self.bank_i = (self.bank_i + 1) % len(self.bank)
            ramp = 1.0 / max(1, int(self.m_xfade * RATE / BLOCK))
            cur.target, cur.ramp = 0.0, ramp
            self.beds.append(_Bed(self.bank[self.bank_i], 0, 0.0, 1.0, ramp))
        m = np.zeros(n, dtype=np.float32)
        for b in self.beds:
            b0 = b.gain
            if b.gain != b.target:
                b.gain += max(-b.ramp, min(b.ramp, b.target - b.gain))
            m += b.render(n) * np.linspace(b0, b.gain, n, dtype=np.float32)
        self.beds = [b for b in self.beds if b.gain > 0 or b.target > 0]
        if self.m_stopping and self.m_gain <= 0:
            self.beds, self.m_stopping = [], False   # stopped: drop the beds
        return m * np.linspace(g0, self.m_gain, n, dtype=np.float32)


def _make_echo(cfg):
    """s2l.echo.Echo for the echo layer, or None (no module, no config, or it refuses)."""
    if cfg is None:
        return None
    try:
        from .echo import Echo
        e = Echo(cfg, RATE)
    except Exception as ex:   # missing or broken: the echo layer just stays silent
        log.warning("echo unavailable: %s", ex)
        return None
    en = getattr(e, "enabled", None)
    if callable(en) and not en():
        log.info("echo is off (not enabled, or the feedback test has not passed)")
        return None
    return e


# ---------- the mixer in its own process ----------

def _child(conn, fdconn, kw):
    import signal
    from multiprocessing import reduction
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        os.nice(-5)
    except OSError:
        pass
    m = Mixer(**kw).start()
    playing, trips = {}, 0
    simple = {"trigger": m.trigger, "amb": m.set_ambience, "level": m.set_ambience_level,
              "rest": m.set_rest, "echo_gain": m.echo_gain, "echo_mute": m.echo_mute,
              "echo_reset": m.echo_reset, "murmur_bed": m.murmur_bed,
              "murmur_gain": m.murmur_gain, "murmur_stop": m.murmur_stop, "hush": m.hush}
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
                        v.kill(msg[2])
                elif op == "live":   # the mic pipe's read end follows on fdconn
                    m.live(reduction.recv_handle(fdconn), msg[1])
                elif op == "speaking":
                    m.echo_speaking = msg[1]
                elif op in simple:
                    simple[op](*msg[1:])
                elif op == "close":
                    break
            except Exception as e:   # a bad file must not kill the stream
                log.warning("mixer %s: %s", op, e)
                if op == "play":
                    conn.send(("done", msg[1], 1, time.monotonic()))
        for vid, v in list(playing.items()):
            if v.started is not None and not getattr(v, "_told", False):
                v._told = True
                conn.send(("start", vid, v.started))
            if v.rc is not None:
                conn.send(("done", vid, v.rc, v.ended))
                del playing[vid]
        if m.echo_trips() != trips:
            trips = m.echo_trips()
            conn.send(("echo_trips", trips))
    m.close()


class _Handle:
    """A sound playing in the mixer process. started / ended: time.monotonic() when its
    first / last block went into the output stream (None until then)."""

    def __init__(self, client, vid):
        self.client, self.vid, self.rc = client, vid, None
        self.started = self.ended = None

    def poll(self):
        return self.rc

    def kill(self, fade_s=0.015):
        """Stop it, fading out over fade_s (interruptible replies: 0.015; a cut intro: 0.3)."""
        if self.rc is None:
            self.client._send(("kill", self.vid, fade_s))

    stop = kill


class MixerClient:
    """Parent side: same calls as Mixer, forwarded to the mixer process."""

    def __init__(self, **kw):
        ctx = mp.get_context("spawn")
        self.conn, child = ctx.Pipe()
        self.fdconn, fdchild = ctx.Pipe()   # only for passing the mic pipe's fd
        self.proc = ctx.Process(target=_child, args=(child, fdchild, kw), name="s2l-mixer",
                                daemon=True)
        self.proc.start()
        child.close()
        fdchild.close()
        self.fdmu = threading.Lock()
        self.handles, self.n, self.mu = {}, 0, threading.Lock()
        self.echo_trips = 0        # echo watchdog trips this session (echo_guard count)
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
            if msg[0] == "start":
                h = self.handles.get(msg[1])
                if h:
                    h.started = msg[2]
            elif msg[0] == "done":
                h = self.handles.pop(msg[1], None)
                if h:
                    h.ended = msg[3]
                    h.rc = msg[2]
            elif msg[0] == "echo_trips":
                self.echo_trips = msg[1]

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

    def live(self, fd, rate=48000):
        """Hand the read end of the mic pipe to the mixer process (see Mixer.live). The
        caller may close its own copy of fd afterwards."""
        from multiprocessing import reduction
        with self.fdmu:
            if not self._send(("live", rate)):
                return False
            try:   # waits for the mixer process to take it (it acknowledges)
                reduction.send_handle(self.fdconn, fd, self.proc.pid)
            except (OSError, RuntimeError):
                return False
        return True

    def echo_speaking(self, flag):
        """The speech model's verdict for the mic right now (True / False / None)."""
        self._send(("speaking", flag))

    def echo_gain(self, gain_db, ramp_s=0.0):
        self._send(("echo_gain", gain_db, ramp_s))

    def echo_mute(self, ramp_s=0.3):
        self._send(("echo_mute", ramp_s))

    def echo_reset(self):
        self.echo_trips = 0
        self._send(("echo_reset",))

    def murmur_bed(self, paths, start_s=None, xfade_s=3.0):
        if isinstance(paths, (str, Path)):
            paths = [paths]
        self._send(("murmur_bed", [str(p) for p in paths], start_s, xfade_s))

    def murmur_gain(self, gain_db, ramp_s=0.0):
        self._send(("murmur_gain", gain_db, ramp_s))

    def murmur_stop(self, fade_s=3.0):
        self._send(("murmur_stop", fade_s))

    def hush(self, fade_s=0.3):
        self._send(("hush", fade_s))

    def close(self):
        self._send(("close",))
        self.proc.join(2)
        if self.proc.is_alive():
            self.proc.terminate()
