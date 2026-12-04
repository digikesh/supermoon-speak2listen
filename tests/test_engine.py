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
from s2l.store import Store, audio_files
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
        cfg["message"]["min_length_s"] = 0.0   # mock takes are ~3 s
        # hold-while-talking check off by default (tests hang up right after the intro)
        cfg["void"].update(hold_window_before_s=0.0, hold_window_after_s=0.0,
                           hold_release_timeout_s=3.0)
        self.cfg = cfg
        self.store = Store(cfg)
        for f in self.assets.iterdir():
            shutil.copy(f, self.store.assets / f.name)
        self.mic = write_wav(self.d / "mic.wav", [(0.6, None), (2.0, -20), (0.6, None)])
        self.audio = MockAudio(cfg, mic_file=self.mic, speed=0.02)
        self.q = queue.Queue()
        self.eng = Engine(cfg, self.audio, self.store, NullLight(), self.q, random.Random(3))
        self.th = threading.Thread(target=self.eng.call, daemon=True)

    def _engine(self, mic_file):
        self.audio = MockAudio(self.cfg, mic_file=mic_file, speed=0.02)
        self.eng = Engine(self.cfg, self.audio, self.store, NullLight(), self.q,
                          random.Random(3))
        self.th = threading.Thread(target=self.eng.call, daemon=True)

    def states(self):
        return [s for s, _ in self.eng.history]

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

    def test_send_stores_and_plays_nothing_when_pool_empty(self):
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("NOTHING")
        self.wait_for("WAIT_NOTE")
        time.sleep(0.3)
        self.assertEqual(self.states().count("RECORDING"), 1)   # never records by itself
        self.tap()
        self.wait_for("RECORDING", 2)  # the press starts the next note, with no greeting
        self.assertEqual(len(list(audio_files(self.store.messages))), 1)
        states = [s for s, _ in self.eng.history]
        self.assertEqual(states.count("GREETING"), 1)
        self.assertEqual(states.count("LEAD_IN"), 1)      # buffer once, before the greeting
        self.assertLess(states.index("LEAD_IN"), states.index("GREETING"))

    def test_line_lowered_while_recording_then_restored(self):
        self.th.start()
        self.wait_for("RECORDING")
        mx = self.cfg["mix"]
        self.assertIn(("level", round(mx["ambience_rec_db"] - mx["ambience_db"], 1)),
                      self.audio.ambience_log)
        self.tap()
        self.wait_for("NOTHING")
        self.assertIn(("level", 0.0), self.audio.ambience_log)   # back up after the take

    def test_line_rests_between_calls(self):
        self.th.start()
        self.wait_for("RECORDING")
        self.assertEqual(self.audio.ambience_log[0], ("rest", False))   # awake for the call
        self.q.put(Event(HANGUP, time.monotonic()))
        self.th.join(10)
        self.assertEqual(self.audio.ambience_log[-1], ("rest", True))   # resting after it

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
        self.assertEqual(list(audio_files(self.store.messages)), [])
        self.assertEqual([p for p in self.store.tmp.iterdir()], [])

    def test_untapped_takes_not_stored_then_park(self):
        self.cfg["void"]["idle_park_s"] = 1.5
        self.th.start()
        self.wait_for("PARKED", timeout=40)
        self.assertEqual(list(audio_files(self.store.messages)), [])

    def test_stored_take_is_trimmed_and_loud_enough(self):
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("NOTHING")
        from s2l import vad
        msg = audio_files(self.store.messages)[0]
        self.assertEqual(msg.suffix, ".ogg")            # stored compressed
        wav = self.d / "decoded.wav"
        process.sox(msg, wav)
        a = vad.analyze(wav)
        self.assertGreater(a["voiced_s"], 1.5)          # speech kept
        self.assertAlmostEqual(a["voiced_rms_db"], self.cfg["message"]["target_rms_db"], delta=3)
        self.assertLess(a["peak_db"], -0.5)


    def test_outro_only_after_a_saved_message(self):
        write_wav(self.store.assets / "outro.wav", [(1.0, -20)], rate=24000)
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("NOTHING")
        st = self.states()
        self.assertIn("OUTRO", st)
        self.assertLess(st.index("OUTRO"), st.index("NOTHING"))

    def test_no_outro_when_not_saved(self):
        write_wav(self.store.assets / "outro.wav", [(1.0, -20)], rate=24000)
        self._engine(mic_file=None)          # silence: invalid, not stored
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("NOTHING")
        self.assertNotIn("OUTRO", self.states())

    def test_short_take_is_not_stored(self):
        self.cfg["message"]["min_length_s"] = 10.0   # mock take is 3.2 s
        write_wav(self.store.assets / "outro.wav", [(1.0, -20)], rate=24000)
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("NOTHING")
        self.assertEqual(len(list(audio_files(self.store.messages))), 0)
        self.assertNotIn("OUTRO", self.states())
        self.assertEqual(len(list(audio_files(self.store.raw))), 0)

    def _round(self):
        seed = write_wav(self.d / "s.wav", [(1.0, -20)], rate=24000)   # a stranger answers
        shutil.copy(seed, self.store.seeds / "seed-a.wav")
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("WAIT_NOTE")

    def test_after_reply_line_then_press_records(self):
        write_wav(self.store.assets / "after_reply.wav", [(1.0, -20)], rate=24000)
        self._round()
        self.wait_for("NUDGE")
        st = self.states()
        self.assertIn(("NUDGE", "after_reply"), self.eng.history)
        self.assertLess(st.index("REPLY"), st.index("WAIT_NOTE"))
        time.sleep(0.5)
        self.assertEqual(st.count("RECORDING"), 1)
        self.tap()
        self.wait_for("RECORDING", 2)

    def test_press_during_the_line_starts_the_note(self):
        # 150 s at mock speed: plays 3 s, long enough to press over
        write_wav(self.store.assets / "after_reply.wav", [(150.0, -20)], rate=8000)
        self._round()
        self.wait_for("NUDGE")
        self.tap()
        self.wait_for("RECORDING", 2, timeout=5)
        self.assertIn(("PRESSED", "during after_reply"), self.eng.history)

    def test_silence_line_once_then_park(self):
        write_wav(self.store.assets / "silence_note.wav", [(0.5, -20)], rate=24000)
        self.cfg["void"].update(note_wait_s=0.5, idle_park_s=2.0)
        self._round()
        self.wait_for("PARKED", timeout=20)
        self.assertEqual(self.eng.history.count(("NUDGE", "silence_note")), 1)
        self.assertEqual(self.states().count("RECORDING"), 1)

    def test_silence_line_then_press_records(self):
        write_wav(self.store.assets / "silence_note.wav", [(0.5, -20)], rate=24000)
        self.cfg["void"].update(note_wait_s=0.3, idle_park_s=30.0)
        self._round()
        self.wait_for("NUDGE")
        self.wait_for("WAIT_NOTE", 2)
        self.tap()
        self.wait_for("RECORDING", 2)

    def _hold_after_intro(self, mic_file):
        write_wav(self.store.assets / "hold_hint.wav", [(0.5, -20)], rate=24000)
        self.cfg["void"].update(hold_window_before_s=3.0, hold_window_after_s=5.0)
        self._engine(mic_file)
        self.th.start()
        self.wait_for("RECORDING")
        # paddle pressed right as the intro ended, held 1.2 s -> the hook fires a hang-up
        self.q.put(Event(HANGUP, time.monotonic()))

    def test_hold_while_talking_plays_hint_then_records_on_release(self):
        self._hold_after_intro(self.mic)
        self.wait_for("HOLD_HINT")
        self.q.put(Event(PICKUP, time.monotonic()))   # paddle released
        self.wait_for("RELEASED")
        self.wait_for("RECORDING", 2)
        self.assertNotIn("HANGUP", self.states())

    def test_hold_with_quiet_mic_is_a_real_hangup(self):
        self.cfg["void"]["hold_needs_talking"] = True
        self._hold_after_intro(None)                 # mic hears nothing
        self.th.join(10)
        self.assertIn("HANGUP", self.states())
        self.assertNotIn("HOLD_HINT", self.states())

    def test_hold_hint_without_release_hangs_up(self):
        self._hold_after_intro(self.mic)
        self.wait_for("HOLD_HINT")
        self.th.join(10)                              # never released
        self.assertIn("HANGUP", self.states())
        self.assertNotIn("RELEASED", self.states())

    def test_hold_with_quiet_mic_plays_hint_by_default(self):
        self._hold_after_intro(None)                 # no talking check: just ask
        self.wait_for("HOLD_HINT")
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("RECORDING", 2)
        self.assertNotIn("HANGUP", self.states())

    def test_hangup_outside_window_is_immediate(self):
        self.cfg["void"].update(hold_window_before_s=3.0, hold_window_after_s=0.0)
        self._engine(self.mic)
        self.th.start()
        self.wait_for("RECORDING")
        time.sleep(1.5)  # press (t - 1.2 s) now starts after the window closed
        self.q.put(Event(HANGUP, time.monotonic()))
        self.th.join(10)
        self.assertNotIn("HOLD_HINT", self.states())
        self.assertIn("HANGUP", self.states())


if __name__ == "__main__":
    unittest.main()
