"""Entry point: python3 -m s2l [--config config.toml] [--mock --mic-file take.wav]"""
import argparse
import logging
import os
import queue
import random
import sys
import time
from pathlib import Path

from . import soundscape, config as config_mod
from . import process, speech
from .audio import AlsaAudio, MockAudio
from .engine import Engine
from .hook import GpioHook, MockHook, Thocks
from .light import make_light
from .store import Store
from . import status as status_mod

log = logging.getLogger("s2l")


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


def main(argv=None):
    ap = argparse.ArgumentParser(prog="speak2listen")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "config.toml"))
    ap.add_argument("--mock", action="store_true", help="keyboard hook + no sound card")
    ap.add_argument("--mic-file", help="mock: WAV used as every recorded take")
    ap.add_argument("--play", action="store_true", help="mock: really play through aplay")
    ap.add_argument("--playback-device", help="mock --play: ALSA device, e.g. plughw:CARD=Headphones,DEV=0")
    ap.add_argument("--build-assets", action="store_true", help="(re)build assets and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    tail = status_mod.LogTail()
    logging.getLogger().addHandler(tail)
    cfg = config_mod.load(a.config)
    store = Store(cfg)
    store.clean_tmp()
    process.build_assets(store.assets, cfg["audio"]["store_rate"], force=a.build_assets)
    process.build_prompts(store.assets, cfg, force=a.build_assets)
    try:   # the whole sound: levelled, ethereal voice, sound-design cues (s2l/soundscape.py)
        soundscape.build(store.assets, cfg, force=a.build_assets)
    except Exception:   # never keep the booth from answering: plain assets still work
        log.exception("soundscape build failed; using the plain assets")
    if a.build_assets:
        return 0
    if cfg["message"]["speech_check"]:   # load the speech model now, not on the first take
        log.info("speech model: %s", "ready" if speech.available() else
                 "UNAVAILABLE, level check only")

    events = queue.Queue()
    if a.mock:
        audio = MockAudio(cfg, mic_file=a.mic_file, real_playback=a.play,
                          device=a.playback_device)
        hook = MockHook(cfg, events)
    else:
        audio = AlsaAudio(cfg)
        while not audio.ready():
            log.warning("no USB audio device yet (capture=%s playback=%s); retrying in 5 s",
                        cfg["audio"]["capture_device"], cfg["audio"]["playback_device"])
            time.sleep(5)
        log.info("audio: capture %s, playback %s", audio.capture, audio.playback)
        # no silent fallback to mock on the real install: fail so systemd retries
        hook = GpioHook(cfg, events, resume_offhook=_resume_marker())
    # a thock on every press and release; spaced out and capped under spam (s2l/hook.py)
    hook.on_edge = Thocks(audio, store.assets / "mix", cfg["hook"]["thock_min_gap_ms"],
                          cfg["hook"]["thock_max_overlap"])
    hook.start()
    light = make_light(cfg, mock=a.mock)
    engine = Engine(cfg, audio, store, light, events, random.Random())
    sc = cfg["status"]
    if sc["enabled"]:
        status_mod.serve(status_mod.Status(cfg, engine, store, hook, tail), sc["host"], sc["port"])
    log.info("speak2listen ready (data %s)", store.root)
    why = None
    try:
        why = engine.run()
    except KeyboardInterrupt:
        pass
    finally:
        hook.stop()
        light.close()
    # a dead mixer or an unreadable switch: exit non-zero so the restart shows as a failure
    return 1 if why or hook.failed else 0


if __name__ == "__main__":
    sys.exit(main())
