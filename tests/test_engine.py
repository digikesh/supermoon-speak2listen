"""End-to-end call flow with mock audio and real sox (skipped if sox is missing)."""
import queue
import random
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from s2l import config, process
from s2l.audio import MockAudio
from s2l.engine import Engine
from s2l.hook import HANGUP, PICKUP, TAP, Event
from s2l.light import NullLight
from s2l.store import Store
from tests.util import write_wav

HAVE_SOX = shutil.which("sox") is not None


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class EngineTests(unittest.TestCase):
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
        cfg["void"].update(wait_min_s=0.3, wait_max_s=0.4, reply_probability=1.0)
        cfg["message"]["max_s"] = 3
        self.cfg = cfg
        self.store = Store(cfg)
        for f in self.assets.iterdir():
            shutil.copy(f, self.store.assets / f.name)
        self.mic = write_wav(self.d / "mic.wav", [(0.6, None), (2.0, -20), (0.6, None)])
        self.audio = MockAudio(cfg, mic_file=self.mic, speed=0.02)
        self.q = queue.Queue()
        self.eng = Engine(cfg, self.audio, self.store, NullLight(), self.q, random.Random(3))
        self.th = threading.Thread(target=self.eng.call, daemon=True)

    def tearDown(self):
        self.q.put(Event(HANGUP, time.monotonic()))
        self.th.join(10)
        shutil.rmtree(self.d, ignore_errors=True)

    def wait_for(self, state, n=1, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if sum(1 for s, _ in self.eng.history if s == state) >= n:
                return
            time.sleep(0.01)
        self.fail(f"never reached {state} x{n}: {self.eng.history}")

    def tap(self):
        time.sleep(0.05)
        self.q.put(Event(TAP, time.monotonic()))

    def test_send_stores_and_echoes_when_pool_empty(self):
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("ECHO")
        self.wait_for("RECORDING", 2)  # loops back with no greeting
        self.assertEqual(len(list(self.store.messages.glob("*.wav"))), 1)
        states = [s for s, _ in self.eng.history]
        self.assertEqual(states.count("GREETING"), 1)

    def test_reply_from_pool(self):
        seed = write_wav(self.d / "s.wav", [(1.5, -20)], rate=24000)
        shutil.copy(seed, self.store.seeds / "seed-a.wav")
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("REPLY")
        self.assertIn(("REPLY", "seed-a"), self.eng.history)

    def test_hangup_while_recording_discards(self):
        self.th.start()
        self.wait_for("RECORDING")
        self.q.put(Event(HANGUP, time.monotonic()))
        self.th.join(10)
        self.assertEqual(list(self.store.messages.glob("*.wav")), [])
        self.assertEqual([p for p in self.store.tmp.iterdir()], [])

    def test_untapped_takes_not_stored_then_park(self):
        self.th.start()
        self.wait_for("PARKED", timeout=40)
        self.assertEqual(list(self.store.messages.glob("*.wav")), [])

    def test_stored_take_is_trimmed_and_loud_enough(self):
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("ECHO")
        from s2l import vad
        msg = next(self.store.messages.glob("*.wav"))
        a = vad.analyze(msg)
        self.assertGreater(a["voiced_s"], 1.5)          # speech kept
        self.assertAlmostEqual(a["voiced_rms_db"], -20, delta=3)
        self.assertLess(a["peak_db"], -0.5)


if __name__ == "__main__":
    unittest.main()
