"""Audio I/O: arecord/aplay on a USB card, or a mock backend for testing."""
import logging
import re
import shutil
import signal
import subprocess
import time
import wave
from pathlib import Path

log = logging.getLogger("s2l.audio")


def wav_duration(path):
    """Length in seconds of a WAV (or, via soxi, an Ogg / Opus / FLAC file); 0.0 if unreadable."""
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, OSError, EOFError):
        pass
    if Path(path).suffix in (".ogg", ".opus", ".flac") and Path(path).exists():
        try:
            r = subprocess.run(["soxi", "-D", str(path)], capture_output=True, text=True,
                               timeout=10)
            return float(r.stdout.strip() or 0)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return 0.0


def find_usb_card(cards_text=None):
    """Return the ALSA card id of the first USB audio card, by NAME (indexes reorder)."""
    if cards_text is None:
        try:
            cards_text = Path("/proc/asound/cards").read_text()
        except OSError:
            return None
    # line format: " 3 [Device         ]: USB-Audio - USB Audio Device"
    for m in re.finditer(r"^\s*\d+\s+\[(\S+)\s*\]:\s*(\S+)", cards_text, re.M):
        if m.group(2) == "USB-Audio":
            return m.group(1)
    return None


def resolve_device(setting):
    if setting and setting != "auto":
        return setting
    card = find_usb_card()
    return f"plughw:CARD={card},DEV=0" if card else None


class _Proc:
    """Wraps a Popen so the engine can poll/kill it uniformly."""

    def __init__(self, popen):
        self.p = popen

    def poll(self):
        return self.p.poll()

    def kill(self):
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(1)
            except subprocess.TimeoutExpired:
                self.p.kill()


class _RecProc(_Proc):
    def stop(self):
        # SIGINT lets arecord finish the WAV header cleanly.
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGINT)
            try:
                self.p.wait(2)
            except subprocess.TimeoutExpired:
                self.p.kill()


class AlsaAudio:
    def __init__(self, cfg):
        self.cfg = cfg
        self.capture = None
        self.playback = None
        self.mixer = None   # one always-open output stream (s2l/mixer.py), if [audio] mixer

    def ready(self):
        a = self.cfg["audio"]
        self.capture = resolve_device(a["capture_device"])
        self.playback = resolve_device(a["playback_device"])
        ok = bool(self.capture and self.playback)
        if ok and a.get("mixer") and self.mixer is None:
            from .mixer import MixerClient
            self.mixer = MixerClient(device=self.playback, fx=earpiece_fx(self.cfg),
                                     lead_ms=a.get("mixer_lead_ms", 20),
                                     buffer=a.get("mixer_buffer", 256),
                                     duck_db=self.cfg["mix"]["ambience_duck_db"])
        return ok

    def alive(self):
        """False once the mixer process has died: nothing restarts it but the service."""
        return self.mixer is None or self.mixer.proc.is_alive()

    def play(self, path, duck=False):
        """duck: a voice; the ambience dips under it (mixer only)."""
        if self.mixer:
            return self.mixer.play(path, duck=duck)
        fx = earpiece_fx(self.cfg)
        if fx and shutil.which("sox"):
            # everything to the earpiece goes through the earpiece EQ (see earpiece_fx)
            cmd = ["sox", "-q", "-V1", str(path), "-t", "alsa", self.playback, *fx]
        else:
            cmd = ["aplay", "-q", "-D", self.playback, str(path)]
        return _Proc(subprocess.Popen(cmd, stdin=subprocess.DEVNULL))

    def trigger(self, path, gain_db=0.0):
        """Fire-and-forget one-shot over whatever is playing (the paddle thocks)."""
        if self.mixer:
            self.mixer.trigger(path, gain_db)

    def ambience(self, path, gain_db=0.0, fade_s=2.0):
        if self.mixer:
            self.mixer.set_ambience(path, gain_db, fade_s)

    def ambience_level(self, gain_db, fade_s=0.5):
        if self.mixer:
            self.mixer.set_ambience_level(gain_db, fade_s)

    def rest(self, rest, fade_s=3.0):
        """Handset down: let the line go quiet and stop rendering it (mixer only)."""
        if self.mixer:
            self.mixer.set_rest(rest, fade_s)

    def record(self, path, max_s):
        a = self.cfg["audio"]
        cmd = ["arecord", "-q", "-D", self.capture, "-f", "S16_LE", "-c", "1",
               "-r", str(a["record_rate"]), "-t", "wav", "-d", str(int(max_s) + 5), str(path)]
        return _RecProc(subprocess.Popen(cmd, stdin=subprocess.DEVNULL))


def earpiece_fx(cfg):
    """Output EQ for a very cheap handset earpiece, applied at playback to everything.

    A tiny earpiece reproduces nothing useful in the low end (that energy only makes it
    distort at full volume) and is harsh through the upper mids. So: high-pass, two
    peaking EQs (values tuned by ear in tools/eq-tuner.html), an optional steep FIR
    low-pass (80 dB down above the cut; 0 = off), then a limiter.
    """
    a = cfg["audio"]
    fx = []
    if a.get("out_highpass_hz"):
        fx += ["highpass", "-2", str(a["out_highpass_hz"])]
    if a.get("out_body_db"):
        fx += ["equalizer", str(a.get("out_body_hz", 1000)), f"{a.get('out_body_q', 1.2)}q",
               str(a["out_body_db"])]
    if a.get("out_dip_db"):
        fx += ["equalizer", str(a["out_dip_hz"]), f"{a.get('out_dip_q', 1.4)}q",
               str(a["out_dip_db"])]
    if a.get("out_lowpass_hz"):
        # steep FIR low-pass (80 dB stop band, ~10 % transition): above the cut is gone
        fx += ["sinc", "-a", "80", "-t", str(int(a["out_lowpass_hz"] * 0.1)),
               f"-{int(a['out_lowpass_hz'])}"]
    if (a.get("out_body_db") or 0) > 0 or (a.get("out_dip_db") or 0) > 0:
        # a boosting EQ must never clip (only then: sox's gain -l is a soft limiter that
        # starts well below full scale and would cost ~2 dB on everything)
        fx += ["gain", "-l", "0"]
    return fx


class _MockPlay:
    def __init__(self, seconds):
        self.end = time.monotonic() + seconds

    def poll(self):
        return 0 if time.monotonic() >= self.end else None

    def kill(self):
        self.end = 0


class _MockRec:
    def __init__(self, path, mic_file, rate):
        self.path, self.mic_file, self.rate = Path(path), mic_file, rate

    def poll(self):
        return None

    def kill(self):
        self.stop()

    def stop(self):
        if self.mic_file:
            shutil.copyfile(self.mic_file, self.path)
        else:  # 2 s of digital silence
            with wave.open(str(self.path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.rate)
                w.writeframes(b"\0\0" * self.rate * 2)


class MockAudio:
    """No sound card: playback just takes the file's duration (times `speed`),
    recording copies `mic_file`. Every played file is logged in `played`.
    `simulated` tells the engine that wall-clock times don't map onto file times."""

    simulated = True

    def __init__(self, cfg, mic_file=None, speed=1.0, real_playback=False, device=None):
        self.cfg, self.mic_file, self.speed = cfg, mic_file, speed
        self.real = real_playback
        self.device = device
        self.played = []
        self.triggered, self.ambience_log = [], []

    def ready(self):
        return True

    def play(self, path, duck=False):
        self.played.append(Path(path).name)
        log.info("[mock play] %s", Path(path).name)
        if self.real and shutil.which("aplay"):
            dev = ["-D", self.device] if self.device else []
            return _Proc(subprocess.Popen(["aplay", "-q", *dev, str(path)],
                                          stdin=subprocess.DEVNULL))
        return _MockPlay(wav_duration(path) * self.speed)

    def trigger(self, path, gain_db=0.0):
        self.triggered.append(Path(path).name)

    def ambience(self, path, gain_db=0.0, fade_s=2.0):
        self.ambience_log.append(("set", None if path is None else Path(path).name))

    def ambience_level(self, gain_db, fade_s=0.5):
        self.ambience_log.append(("level", round(gain_db, 1)))

    def rest(self, rest, fade_s=3.0):
        self.ambience_log.append(("rest", bool(rest)))

    def record(self, path, max_s):
        log.info("[mock record] -> %s", Path(path).name)
        return _MockRec(path, self.mic_file, self.cfg["audio"]["record_rate"])
