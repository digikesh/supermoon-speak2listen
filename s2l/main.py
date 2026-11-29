"""Entry point: python3 -m s2l [--config config.toml] [--mock --mic-file take.wav]"""
import argparse
import logging
import os
import queue
import random
import sys
import time
from pathlib import Path

from . import config as config_mod
from . import process
from .audio import AlsaAudio, MockAudio
from .engine import Engine
from .hook import GpioHook, MockHook
from .light import make_light
from .store import Store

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
    ap.add_argument("--build-assets", action="store_true", help="(re)build assets and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    cfg = config_mod.load(a.config)
    store = Store(cfg)
    store.clean_tmp()
    process.build_assets(store.assets, cfg["audio"]["store_rate"], force=a.build_assets)
    if a.build_assets:
        return 0

    events = queue.Queue()
    if a.mock:
        audio = MockAudio(cfg, mic_file=a.mic_file, real_playback=a.play)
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
    hook.start()
    light = make_light(cfg, mock=a.mock)
    engine = Engine(cfg, audio, store, light, events, random.Random())
    log.info("speak2listen ready (data %s)", store.root)
    try:
        engine.run()
    except KeyboardInterrupt:
        pass
    finally:
        hook.stop()
        light.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
