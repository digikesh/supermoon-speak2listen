"""The live end of a take (engine._record_live), with a scripted stand-in for the speech
model: no voice -> discarded, quiet after the words -> sent, 5 min cap -> sent."""
import queue
import random
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from s2l import config, process
from s2l import engine as engine_mod
from s2l.audio import MockAudio
from s2l.engine import Engine
from s2l.hook import HANGUP, Event
from s2l.light import NullLight
from s2l.store import Store, audio_files
from tests.util import write_wav

HAVE_SOX = shutil.which("sox") is not None


def fake_stream(speak_from=None, speak_to=None):
    """Speech between speak_from and speak_to seconds after the tone (speak_to None: on)."""
    class Fake:
        ok = True

        def __init__(self, rate, threshold=0.5):
            self.t0 = time.monotonic()

        def feed(self, pcm):
            pass

        @property
        def t(self):
            return time.monotonic() - self.t0

        @property
        def first(self):
            return speak_from if speak_from is not None and self.t >= speak_from else None

        @property
        def last(self):
            if self.first is None:
                return None
            return self.t if speak_to is None else min(self.t, speak_to)

        @property
        def speech_s(self):
            return 0.0 if self.first is None else self.last - self.first
    return Fake


class LiveAudio(MockAudio):
    simulated = False     # the engine runs the live check (the real one is mocked)


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class LiveTakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.assets = Path(tempfile.mkdtemp())
        process.build_assets(cls.assets)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.assets, ignore_errors=True)

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        cfg = config.load(None)
        cfg["paths"]["data_dir"] = str(self.d)
        cfg["storage"]["min_free_mb"] = 1
        cfg["void"].update(wait_min_s=0.3, wait_max_s=0.4, reply_probability=1.0,
                           hold_window_before_s=0.0, hold_window_after_s=0.0,
                           silence_nudge_s=0.0, idle_park_s=30.0, note_wait_s=0.0)
        cfg["message"].update(max_s=30, min_length_s=0.0, end_silence_s=0.6,
                              no_voice_s=1.0)
        self.cfg = cfg
        self.store = Store(cfg)
        for f in self.assets.iterdir():
            shutil.copy(f, self.store.assets / f.name)
        self.mic = write_wav(self.d / "mic.wav", [(0.6, None), (2.0, -20), (0.6, None)])
        self.q = queue.Queue()

    def start(self, stream):
        self.patch = mock.patch.object(engine_mod.speech, "Stream", stream)
        self.patch.start()
        self.audio = LiveAudio(self.cfg, mic_file=self.mic, speed=0.02)
        self.eng = Engine(self.cfg, self.audio, self.store, NullLight(), self.q,
                          random.Random(3))
        self.th = threading.Thread(target=self.eng.call, daemon=True)
        self.th.start()

    def tearDown(self):
        self.q.put(Event(HANGUP, time.monotonic()))
        if hasattr(self, "th"):
            self.th.join(10)
        if hasattr(self, "patch"):
            self.patch.stop()
        shutil.rmtree(self.d, ignore_errors=True)

    def wait_for(self, state, info=None, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if any(s == state and (info is None or i == info) for s, i in self.eng.history):
                return
            time.sleep(0.01)
        self.fail(f"never reached {state} {info or ''}: {self.eng.history}")

    def states(self):
        return [s for s, _ in self.eng.history]

    def test_no_voice_is_discarded_with_nothing_played_back(self):
        self.start(fake_stream())
        self.wait_for("NOTHING", "no voice")
        self.wait_for("WAIT_NOTE")             # the open line; no echo, no tone again
        self.assertNotIn("SENT", self.states())
        self.assertNotIn("ECHO", self.states())
        self.assertEqual(audio_files(self.store.messages), [])
        self.assertEqual([p for p in self.store.tmp.iterdir() if p.suffix == ".wav"], [])

    def test_quiet_after_the_words_sends_it(self):
        self.start(fake_stream(0.1, 0.9))
        self.wait_for("SENT", "end")           # no press: sent after end_silence_s
        self.wait_for("WAIT_NOTE")
        self.assertTrue(self._until(lambda: len(audio_files(self.store.messages)) == 1))

    def test_talking_to_the_cap_sends_it(self):
        self.cfg["message"]["max_s"] = 2
        self.start(fake_stream(0.1, None))
        self.wait_for("SENT", "cap")
        self.assertTrue(self._until(lambda: len(audio_files(self.store.messages)) == 1))

    def test_no_echo_even_with_a_kept_take(self):
        self.start(fake_stream(0.1, 0.9))
        self.wait_for("WAIT_NOTE")
        self.assertNotIn("ECHO", self.states())
        self.assertIn(("NOTHING", "no reply"), self.eng.history)   # empty pool: the line

    def _until(self, cond, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.05)
        return cond()


if __name__ == "__main__":
    unittest.main()
