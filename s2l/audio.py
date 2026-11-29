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
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, OSError, EOFError):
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

    def ready(self):
        a = self.cfg["audio"]
        self.capture = resolve_device(a["capture_device"])
        self.playback = resolve_device(a["playback_device"])
        return bool(self.capture and self.playback)

    def play(self, path):
        return _Proc(subprocess.Popen(["aplay", "-q", "-D", self.playback, str(path)],
                                      stdin=subprocess.DEVNULL))

    def record(self, path, max_s):
        a = self.cfg["audio"]
        cmd = ["arecord", "-q", "-D", self.capture, "-f", "S16_LE", "-c", "1",
               "-r", str(a["record_rate"]), "-t", "wav", "-d", str(int(max_s) + 5), str(path)]
        return _RecProc(subprocess.Popen(cmd, stdin=subprocess.DEVNULL))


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

    def __init__(self, cfg, mic_file=None, speed=1.0, real_playback=False):
        self.cfg, self.mic_file, self.speed = cfg, mic_file, speed
        self.real = real_playback
        self.played = []

    def ready(self):
        return True

    def play(self, path):
        self.played.append(Path(path).name)
        log.info("[mock play] %s", Path(path).name)
        if self.real and shutil.which("aplay"):
            return _Proc(subprocess.Popen(["aplay", "-q", str(path)]))
        return _MockPlay(wav_duration(path) * self.speed)

    def record(self, path, max_s):
        log.info("[mock record] -> %s", Path(path).name)
        return _MockRec(path, self.mic_file, self.cfg["audio"]["record_rate"])
