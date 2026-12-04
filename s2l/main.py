"""Entry point: python3 -m s2l [--config config.toml] [--mock [--mic-file talk.wav]]

--mock runs the whole booth on a laptop: keyboard hook (u = lift, t = press and release,
h = pedal down / hang up, s = start / stop talking, q = quit), no sound card, no LEDs.
"""
import argparse
import logging
import math
import os
import queue
import random
import sys
import time
import wave
from pathlib import Path

from . import config as config_mod
from . import status as status_mod
from .audio import AlsaAudio, MockAudio
from .engine import Engine
from .hook import GpioHook, MockHook, Thocks
from .store import Store

log = logging.getLogger("s2l")

# --mock with no built listener lines: these names (no files) still walk the whole flow
MOCK_LINES = {"mmhmm": ["1", "soft_1"], "uhhuh": ["1"], "mm": ["1", "soft_1"],
              "yeah": ["1"], "isee": ["1"], "goon": ["1"], "keepgoing": ["1"],
              "tellmemore": ["1"], "listening": ["1"], "andthen": ["1"]}


def _resume_marker():
    """True if the service already ran since boot (so this start is a crash restart)."""
    rd = os.environ.get("RUNTIME_DIRECTORY")
    if not rd:
        return False
    marker = Path(rd.split(":")[0]) / "started"
    existed = marker.exists()
    try:
        marker.touch()
    except OSError:
        pass
    return existed


class MockMic:
    """--mock: the mic, in real time. Quiet noise, or while talking is on (key s) a voiced
    tone at about -20 dBFS (or --mic-file, looped). Use as Engine(mic=...)."""

    def __init__(self, rate, mic_file=None):
        import numpy as np
        self.np, self.rate, self.talking, self.n = np, rate, False, 0
        self.voice = None
        if mic_file:
            with wave.open(str(mic_file), "rb") as w:
                self.voice = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")

    def key(self, k):
        if k == "s":
            self.talking = not self.talking
            print(f"mock mic: {'talking' if self.talking else 'quiet'}", flush=True)

    def __call__(self, path):
        self.t = time.monotonic()
        return self

    def read(self):
        np, now = self.np, time.monotonic()
        k = int((now - self.t) * self.rate)
        self.t += k / self.rate
        i = np.arange(self.n, self.n + k)
        self.n += k
        if self.talking and self.voice is not None and len(self.voice):
            return self.voice[i % len(self.voice)].astype("<i2").tobytes()
        x = np.random.default_rng(self.n).normal(0, 10, k)
        if self.talking:
            ph = 2 * math.pi * 180 * i / self.rate
            x += 3000 * (np.sin(ph) + 0.4 * np.sin(2 * ph) + 0.2 * np.sin(4 * ph))
        return np.clip(x, -32768, 32767).astype("<i2").tobytes()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="speak2listen")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "config.toml"))
    ap.add_argument("--mock", action="store_true", help="keyboard hook + no sound card")
    ap.add_argument("--keys", action="store_true",
                    help="laptop test: keyboard pedal, but the real mic and speakers")
    ap.add_argument("--mic-file", help="mock: WAV played into the mic while talking (key s)")
    ap.add_argument("--play", action="store_true", help="mock: really play through aplay")
    ap.add_argument("--playback-device", help="mock --play: ALSA device")
    ap.add_argument("--build-assets", action="store_true", help="(re)build assets and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    tail = status_mod.LogTail()
    logging.getLogger().addHandler(tail)
    cfg = config_mod.load(a.config)
    cfg["paths"]["config"] = a.config   # for the murmur background job
    if a.mock and not a.mic_file:
        os.environ["S2L_SPEECH"] = "off"   # the mock tone is not speech to Silero: level only
    store = Store(cfg)
    store.clean_tmp()
    try:   # the voices, prompts, thocks and soundscape (s2l/soundscape.py)
        from . import soundscape
        soundscape.build(store.assets, cfg, force=a.build_assets)
    except Exception:   # never keep the booth from answering
        log.exception("sound build failed")
    if a.build_assets:
        return 0
    from . import speech
    log.info("speech model: %s", "ready" if speech.available() else "UNAVAILABLE, level only")

    events = queue.Queue()
    mic = lines = None
    if a.mock:
        audio = MockAudio(cfg, mic_file=a.mic_file, real_playback=a.play,
                          device=a.playback_device)
        hook = MockHook(cfg, events)
        mic = MockMic(cfg["audio"]["record_rate"], a.mic_file)
        hook.on_key = mic.key
        cfg["leds"]["driver"] = "null"
        try:
            from .soundscape import listener_lines
            lines = listener_lines(store.assets) or MOCK_LINES
        except Exception:
            lines = MOCK_LINES
    else:
        audio = AlsaAudio(cfg)
        while not audio.ready():
            log.warning("no USB audio device yet (capture=%s playback=%s); retrying in 5 s",
                        cfg["audio"]["capture_device"], cfg["audio"]["playback_device"])
            time.sleep(5)
        log.info("audio: capture %s, playback %s", audio.capture, audio.playback)
        if a.keys:   # laptop test: type u / t / h + Enter for the handset and pedal
            hook = MockHook(cfg, events)
            cfg["leds"]["driver"] = "null"
        else:   # no silent fallback to mock on the real install: fail so systemd retries
            hook = GpioHook(cfg, events, resume_offhook=_resume_marker())
    # a thock on every press and release; spaced out and capped under spam (s2l/hook.py)
    hook.on_edge = Thocks(audio, store.assets / "mix", cfg["hook"]["thock_min_gap_ms"],
                          cfg["hook"]["thock_max_overlap"])
    hook.start()
    leds = analytics = None
    try:
        from .leds import LedClient
        leds = LedClient(cfg)
    except Exception as e:   # the light must never stop the booth
        log.warning("no LED client: %s", e)
    try:
        from .analytics import Analytics
        analytics = Analytics(cfg["paths"]["data_dir"])
    except Exception as e:
        log.warning("no analytics: %s", e)
    engine = Engine(cfg, audio, store, events, random.Random(), leds=leds,
                    analytics=analytics, hook=hook, mic=mic, lines=lines)
    sc = cfg["status"]
    if sc["enabled"]:
        try:
            page = status_mod.Status(cfg, engine=engine, store=store, hook=hook, tail=tail,
                                     analytics=analytics)
            engine.status = page
            status_mod.serve(page, sc["host"], sc["port"])
        except Exception as e:
            log.warning("status page not started: %s", e)
    log.info("speak2listen ready (data %s)", store.root)
    why = None
    try:
        why = engine.run()
    except KeyboardInterrupt:
        pass
    finally:
        hook.stop()
        if leds is not None:
            leds.close()
    # a dead mixer or an unreadable switch: exit non-zero so the restart shows as a failure
    return 1 if why or hook.failed else 0


if __name__ == "__main__":
    sys.exit(main())
