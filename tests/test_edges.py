"""Edge cases of the call flow and the spoken nudges (docs/voice-lines.md).

Mock audio + a queue of hook events + real sox, like tests/test_engine.py.
"""
import queue
import random
import shutil
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

from s2l import config, engine as engine_mod, hook as hook_mod, process, vad
from s2l.audio import MockAudio, _MockPlay
from s2l.engine import Engine
from s2l.hook import HANGUP, PICKUP, RESUME, TAP, Event, HookClassifier, MockHook
from s2l.light import NullLight
from s2l.store import Store, audio_files
from tests.test_hook import kinds, run
from tests.util import write_wav

HAVE_SOX = shutil.which("sox") is not None


class _Dead:
    """A player/recorder that failed at once (card unplugged)."""

    def poll(self):
        return 1

    def kill(self):
        pass

    stop = kill


class _Never:
    """A player that never reports the end."""

    def __init__(self):
        self.killed = False

    def poll(self):
        return None

    def kill(self):
        self.killed = True


class Audio(MockAudio):
    """MockAudio with switches for the failures and timings under test."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.rec_dead = self.play_dead = False
        self.slow = {}        # file name -> seconds it takes to play
        self.stuck = set()    # file names that never finish
        self.live_file = None  # a WAV "arecord" has written by the time it is checked
        self.is_alive = True

    def alive(self):
        return self.is_alive

    def play(self, path, duck=False):
        name = Path(path).name
        if self.play_dead:
            self.played.append(name)
            return _Dead()
        if name in self.stuck:
            self.played.append(name)
            self.never = _Never()
            return self.never
        if name in self.slow:
            self.played.append(name)
            return _MockPlay(self.slow[name])
        return super().play(path, duck)

    def record(self, path, max_s):
        if self.rec_dead:
            return _Dead()
        rec = super().record(path, max_s)
        if self.live_file:
            shutil.copyfile(self.live_file, path)
        return rec


class Base(unittest.TestCase):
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
                           hold_release_timeout_s=3.0)
        cfg["message"].update(max_s=3, min_length_s=0.0)
        self.cfg = cfg
        self.store = Store(cfg)
        for f in self.assets.iterdir():
            shutil.copy(f, self.store.assets / f.name)
        self.mic = write_wav(self.d / "mic.wav", [(0.6, None), (2.0, -20), (0.6, None)])
        self.q = queue.Queue()
        self.make(self.mic)

    def make(self, mic_file, target="call"):
        self.audio = Audio(self.cfg, mic_file=mic_file, speed=0.02)
        self.eng = Engine(self.cfg, self.audio, self.store, NullLight(), self.q,
                          random.Random(3))
        self.ret = []
        fn = self.eng.call if target == "call" else lambda: self.ret.append(self.eng.run())
        self.th = threading.Thread(target=fn, daemon=True)

    def tearDown(self):
        self.q.put(Event(HANGUP, time.monotonic()))
        self.q.put(Event("quit", time.monotonic()))
        if self.th.ident is not None:
            self.th.join(10)
        shutil.rmtree(self.d, ignore_errors=True)

    def states(self):
        return [s for s, _ in self.eng.history]

    def wait_for(self, state, n=1, timeout=20, info=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if sum(1 for s, i in self.eng.history
                   if s == state and (info is None or i == info)) >= n:
                return
            time.sleep(0.01)
        self.fail(f"never reached {state} {info or ''} x{n}: {self.eng.history}")

    def until(self, cond, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.02)
        return cond()

    def tap(self):
        time.sleep(0.05)
        self.q.put(Event(TAP, time.monotonic()))

    def hang(self):
        self.q.put(Event(HANGUP, time.monotonic()))

    def nudge_file(self, name):
        write_wav(self.store.assets / f"{name}.wav", [(0.5, -20)], rate=24000)

    def messages(self):
        return list(audio_files(self.store.messages))

    def tmp_files(self):
        return [p.name for p in self.store.tmp.iterdir()]


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class HangUpTests(Base):
    def test_hangup_during_the_sent_tone_still_stores(self):
        # say it, tap, put the handset straight down: the hang-up lands in the sent pips
        self.audio.slow["tone_sent.wav"] = 1.0
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("SENT")
        time.sleep(0.1)
        self.hang()
        self.th.join(10)
        self.assertTrue(self.until(lambda: len(self.messages()) == 1))
        self.assertTrue(self.until(lambda: self.tmp_files() == []), self.tmp_files())

    def test_hangup_in_the_void_wait_leaves_no_render_behind(self):
        self.cfg["void"].update(wait_min_s=200.0, wait_max_s=200.0)   # 4 s at mock speed
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("VOID_WAIT")
        self.hang()
        self.th.join(10)
        self.assertTrue(self.until(lambda: len(self.messages()) == 1))   # sent = kept
        self.assertTrue(self.until(lambda: self.tmp_files() == []), self.tmp_files())

    def test_hangup_during_the_outro_leaves_no_render_behind(self):
        write_wav(self.store.assets / "outro.wav", [(1.0, -20)], rate=24000)
        self.audio.slow["outro.wav"] = 5.0
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("OUTRO")
        self.hang()
        self.th.join(10)
        self.assertEqual(self.tmp_files(), [])

    def test_drain_after_a_hangup_keeps_a_later_pickup(self):
        t = time.monotonic()
        for kind in (TAP, PICKUP, TAP):
            self.q.put(Event(kind, t))
        self.eng._drain(hung=True)
        self.assertEqual([self.q.get_nowait().kind], [PICKUP])
        # lifted and put down again: nothing left to answer
        for kind in (PICKUP, HANGUP):
            self.q.put(Event(kind, t))
        self.eng._drain(hung=True)
        self.assertTrue(self.q.empty())
        # a call that ended without a hang-up must still see the handset go down
        for kind in (TAP, HANGUP):
            self.q.put(Event(kind, t))
        self.eng._drain(hung=False)
        self.assertEqual([self.q.get_nowait().kind], [HANGUP])

    def test_quiet_long_press_at_the_intro_end_is_a_new_pickup(self):
        # held 1.2 s in silence right after the intro, then let go while the booth was
        # still listening: the handset is up, the booth must not go deaf
        self.cfg["void"].update(hold_window_before_s=3.0, hold_window_after_s=5.0,
                                hold_needs_talking=True)
        self.make(None)
        self.th.start()
        self.wait_for("RECORDING")
        t = time.monotonic()
        self.q.put(Event(HANGUP, t))
        self.q.put(Event(PICKUP, t + 0.3))
        self.th.join(10)
        self.assertIn("HANGUP", self.states())
        self.assertEqual(self.q.get_nowait().kind, PICKUP)

    def test_release_then_real_hangup_during_the_hint_is_not_a_pickup(self):
        write_wav(self.store.assets / "hold_hint.wav", [(0.5, -20)], rate=24000)
        self.audio.slow["hold_hint.wav"] = 5.0
        self.cfg["void"].update(hold_window_before_s=3.0, hold_window_after_s=5.0)
        self.th.start()
        self.wait_for("RECORDING")
        self.q.put(Event(HANGUP, time.monotonic()))
        self.wait_for("HOLD_HINT")
        self.q.put(Event(PICKUP, time.monotonic()))    # let go ...
        time.sleep(0.2)
        self.q.put(Event(HANGUP, time.monotonic()))    # ... and put the handset down
        self.th.join(10)
        self.assertTrue(self.q.empty())

    def test_pickup_cuts_the_hang_up_sound_short(self):
        mix = self.store.assets / "mix"
        mix.mkdir(exist_ok=True)
        write_wav(mix / "hang_up.wav", [(3.0, -20)], rate=24000)
        self.audio.slow["hang_up.wav"] = 3.0
        self.make(self.mic, target="run")
        self.audio.slow["hang_up.wav"] = 3.0
        self.th.start()
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("RECORDING")
        self.hang()
        self.wait_for("IDLE")
        t0 = time.monotonic()
        self.q.put(Event(PICKUP, t0))
        self.wait_for("CALL", 2, timeout=1.5)
        self.assertLess(time.monotonic() - t0, 1.5)


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class DeviceTests(Base):
    def test_dead_capture_parks_instead_of_looping(self):
        self.audio.rec_dead = True
        t0 = time.monotonic()
        self.th.start()
        self.wait_for("PARKED")
        self.assertGreater(time.monotonic() - t0, 1.4)     # paused between the tries
        self.assertNotIn("SENT", self.states())            # no "sent" for a dead take
        self.assertEqual(self.states().count("RECORDING"), 2)
        self.assertEqual(self.messages(), [])

    def test_capture_that_cannot_start_does_not_kill_the_call(self):
        self.audio.record = mock.Mock(side_effect=OSError("no arecord"))
        self.th.start()
        self.wait_for("PARKED")

    def test_dead_output_does_not_spin_while_parked(self):
        self.audio.rec_dead = self.audio.play_dead = True
        self.th.start()
        self.wait_for("PARKED")
        n = len(self.audio.played)
        time.sleep(1.0)
        self.assertLessEqual(len(self.audio.played) - n, 4)   # one try per bed length

    def test_stuck_player_is_stopped(self):
        with mock.patch.object(engine_mod, "PLAY_GRACE_S", 0.3):
            self.audio.stuck = {"greeting.wav", "intro.wav"}
            self.th.start()
            self.wait_for("RECORDING", timeout=10)
            self.assertTrue(self.audio.never.killed)

    def test_void_wait_survives_a_failed_render(self):
        with mock.patch.object(process, "render_wait",
                               side_effect=process.SoxError("disk full")):
            self.th.start()
            self.wait_for("RECORDING")
            self.tap()
            self.wait_for("NOTHING")

    def test_park_survives_a_failed_render(self):
        self.audio.rec_dead = True
        with mock.patch.object(process, "render_park",
                               side_effect=process.SoxError("no bed")):
            self.th.start()
            self.wait_for("PARKED")
            time.sleep(0.5)
            self.assertTrue(self.th.is_alive())

    def test_slow_processing_is_given_up_on(self):
        self.cfg["void"]["worker_max_wait_s"] = 0.3
        real = self.eng._prepare

        def slow(*a):
            time.sleep(1.5)
            real(*a)
        self.eng._prepare = slow
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("NOTHING", info="processing timed out")
        self.wait_for("WAIT_NOTE")
        self.tap()                            # the next note starts with a press
        self.wait_for("RECORDING", 2)
        # the late worker still stores the message, and removes the render nobody heard
        self.assertTrue(self.until(lambda: len(self.messages()) == 1))
        self.assertTrue(self.until(
            lambda: not [n for n in self.tmp_files() if n.startswith("render-")]))

    def test_failed_store_is_not_announced_as_kept(self):
        write_wav(self.store.assets / "outro.wav", [(1.0, -20)], rate=24000)
        self.store.add = mock.Mock(side_effect=OSError("disk full"))
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("NOTHING")
        self.assertNotIn("OUTRO", self.states())
        self.assertFalse(self.eng.last_take["stored"])


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class RunLoopTests(Base):
    def setUp(self):
        super().setUp()
        self.make(self.mic, target="run")

    def test_a_failed_call_resumes_once_then_holds_until_hangup(self):
        real, n = self.eng._record, []

        def bad():
            n.append(1)
            if len(n) <= 2:
                raise RuntimeError("boom")
            return real()
        self.eng._record = bad
        self.th.start()
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("CALL", 2)            # carried on at the tone, no second greeting
        self.assertEqual(self.states().count("GREETING"), 1)
        self.wait_for("FAULT")              # failed again: the line is held open
        self.assertTrue(self.th.is_alive())
        self.hang()
        self.until(lambda: self.eng.state == "IDLE")
        self.q.put(Event(PICKUP, time.monotonic()))   # and the next visitor is answered
        self.wait_for("RECORDING")

    def test_hangup_right_after_a_failed_call_is_seen(self):
        self.eng._record = mock.Mock(side_effect=RuntimeError("boom"))
        self.th.start()
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("IDLE")
        self.hang()
        time.sleep(1.5)
        self.assertEqual(self.states().count("CALL"), 1)   # no call on a hung-up phone
        self.assertNotIn("FAULT", self.states())

    def test_dead_mixer_ends_the_service_for_a_restart(self):
        self.audio.is_alive = False
        self.th.start()
        self.th.join(5)
        self.assertEqual(self.ret, ["audio"])

    def test_history_is_capped(self):
        for i in range(engine_mod.HISTORY_MAX + 10):
            self.eng._note("X")
        self.assertLessEqual(len(self.eng.history), engine_mod.HISTORY_MAX)

    # ---- nudge_press: a long press during a recording
    def _long_press(self):
        self.th.start()
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("RECORDING")
        t = time.monotonic()
        self.q.put(Event(HANGUP, t))
        self.q.put(Event(PICKUP, t + 0.6))     # let go 0.6 s after the hang-up fired
        self.wait_for("RECORDING", 2)

    def test_long_press_nudge_resumes_without_the_intro(self):
        self.nudge_file("nudge_press")
        self._long_press()
        self.assertEqual(self.states().count("GREETING"), 1)
        self.assertIn(("NUDGE", "nudge_press"), self.eng.history)

    def test_long_press_without_the_recording_is_a_new_call(self):
        self._long_press()
        self.assertEqual(self.states().count("GREETING"), 2)
        self.assertNotIn("NUDGE", self.states())

    def test_relift_after_a_real_hangup_gets_the_intro(self):
        self.nudge_file("nudge_press")
        self.th.start()
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("RECORDING")
        t = time.monotonic()
        self.q.put(Event(HANGUP, t))
        self.q.put(Event(PICKUP, t + 10))      # lifted again much later
        self.wait_for("RECORDING", 2)
        self.assertEqual(self.states().count("GREETING"), 2)


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class NudgeTests(Base):
    def test_no_recordings_no_nudges(self):
        self.cfg["void"]["idle_park_s"] = 1.5
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("NOTHING")
        self.wait_for("PARKED", timeout=40)
        self.assertNotIn("NUDGE", self.states())

    def _one_take(self, tap=True):
        self.th.start()
        self.wait_for("RECORDING")
        if tap:
            self.tap()
        self.wait_for("NOTHING")
        return self.eng.history

    def test_short_take(self):
        self.cfg["message"]["min_length_s"] = 10.0
        for n in ("nudge_short", "nudge_unheard", "nudge_no_tap", "nudge_empty"):
            self.nudge_file(n)
        h = self._one_take()
        self.assertEqual([i for s, i in h if s == "NUDGE"], ["nudge_short"])
        self.assertLess(h.index(("NUDGE", "nudge_short")), self.states().index("NOTHING"))

    def test_unheard_take(self):
        for n in ("nudge_short", "nudge_unheard", "nudge_no_tap", "nudge_empty"):
            self.nudge_file(n)
        self.make(None)                       # the mic hears nothing
        h = self._one_take()
        self.assertEqual([i for s, i in h if s == "NUDGE"], ["nudge_unheard"])

    def test_spoken_but_never_sent(self):
        for n in ("nudge_short", "nudge_unheard", "nudge_no_tap", "nudge_empty"):
            self.nudge_file(n)
        h = self._one_take(tap=False)         # ran to max length
        self.assertEqual([i for s, i in h if s == "NUDGE"], ["nudge_no_tap"])

    def test_empty_void_is_the_line_not_an_echo(self):
        self.nudge_file("nudge_empty")
        h = self._one_take()                  # stored, reply drawn, nobody to pass on
        self.assertEqual([i for s, i in h if s == "NUDGE"], [])   # no echo to announce
        self.assertNotIn("ECHO", self.states())
        self.assertIn(("NOTHING", "no reply"), h)
        self.assertEqual(len(self.messages()), 1)

    def test_no_empty_nudge_when_a_stranger_answers(self):
        self.nudge_file("nudge_empty")
        seed = write_wav(self.d / "s.wav", [(1.5, -20)], rate=24000)
        shutil.copy(seed, self.store.seeds / "seed-a.wav")
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("REPLY")
        self.assertNotIn("NUDGE", self.states())

    def test_parked(self):
        self.nudge_file("nudge_parked")
        self.cfg["void"].update(park_nudge_every_s=0.5, idle_park_s=1.5)
        self.th.start()
        self.wait_for("PARKED", timeout=40)
        self.wait_for("NUDGE", 2, info="nudge_parked")     # on parking, then repeated
        self.assertEqual(self.eng.state in ("PARKED", "NUDGE"), True)

    def test_parked_once_only(self):
        self.nudge_file("nudge_parked")
        self.cfg["void"]["park_nudge_every_s"] = 0
        self.audio.rec_dead = True            # parks fast
        self.th.start()
        self.wait_for("NUDGE", info="nudge_parked")
        time.sleep(1.5)
        self.assertEqual(self.eng.history.count(("NUDGE", "nudge_parked")), 1)

    # ---- nudge_silence: read from the take while it is still being recorded
    def _silence(self, live, recorded=True):
        if recorded:
            self.nudge_file("nudge_silence")
        self.cfg["void"]["silence_nudge_s"] = 0.6
        self.audio.live_file = live
        self.th.start()

    def test_silence_after_the_tone_nudges_once_then_tone_again(self):
        quiet = write_wav(self.d / "quiet.wav", [(2.0, None)])
        self._silence(quiet)
        self.wait_for("NUDGE", info="nudge_silence")
        self.wait_for("RECORDING", 2)
        self.assertEqual(self.tmp_files().count("silence.wav"), 0)
        self.wait_for("SENT")                 # second take: no second nudge, runs to max
        self.assertEqual(self.eng.history.count(("NUDGE", "nudge_silence")), 1)
        st = self.states()
        self.assertNotIn("SENT", st[:st.index("NUDGE")])   # the silent take was dropped

    def test_no_silence_nudge_over_someone_speaking(self):
        self._silence(self.mic)
        self.wait_for("SENT")
        self.assertNotIn("NUDGE", self.states())

    def test_no_silence_nudge_when_the_take_cannot_be_read(self):
        self._silence(None)                   # nothing on disk yet: when in doubt, don't
        self.wait_for("SENT")
        self.assertNotIn("NUDGE", self.states())

    def test_no_silence_check_without_the_recording(self):
        quiet = write_wav(self.d / "quiet.wav", [(2.0, None)])
        self._silence(quiet, recorded=False)
        with mock.patch.object(self.eng, "_silent_so_far") as check:
            self.wait_for("SENT")
            check.assert_not_called()

    def test_prompts_are_built_for_every_nudge(self):
        for n in engine_mod.NUDGES.values():
            self.assertIn(n, process.PROMPTS)
        for n in ("nudge_silence", "nudge_parked", "nudge_press"):
            self.assertIn(n, process.PROMPTS)


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class VoiceBandTests(unittest.TestCase):
    def test_voice_band_seconds(self):
        d = Path(tempfile.mkdtemp())
        try:
            speech = write_wav(d / "s.wav", [(1.0, None), (1.0, -25), (1.0, None)])
            quiet = write_wav(d / "q.wav", [(3.0, None)])
            self.assertGreater(vad.voice_band_s(speech), 0.8)
            self.assertLess(vad.voice_band_s(quiet), 0.1)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class HookEdgeTests(unittest.TestCase):
    def test_rapid_taps_are_not_a_hangup(self):
        # six quick taps, 150 ms down / 150 ms up: 1.65 s from the first press. Never a
        # hang-up; and from spam_presses (4) on, not a send tap either (design.md 3.3)
        script = [(1.0, False)]
        for i in range(6):
            script += [(2.0 + i * 0.3, True), (2.15 + i * 0.3, False)]
        self.assertEqual(kinds(run(HookClassifier(), script)), [PICKUP])
        self.assertEqual(kinds(run(HookClassifier(spam_presses=0), script)), [PICKUP, TAP])

    def test_rapid_taps_then_resting_is_a_hangup(self):
        script = [(1.0, False)]
        for i in range(6):
            script += [(2.0 + i * 0.3, True), (2.15 + i * 0.3, False)]
        script += [(3.9, True)]
        self.assertEqual(kinds(run(HookClassifier(), script)), [PICKUP, HANGUP])

    def test_hangup_waits_for_the_handset_to_settle(self):
        # down 1.0 s, bounces up 100 ms, down for good: fires 0.4 s after it settles
        ev = run(HookClassifier(), [(1.0, False), (2.0, True), (3.0, False), (3.1, True)])
        self.assertEqual(kinds(ev), [PICKUP, HANGUP])
        self.assertAlmostEqual(ev[1][1], 3.5, delta=0.06)

    def test_plain_hangup_timing_unchanged(self):
        ev = run(HookClassifier(), [(1.0, False), (2.0, True)])
        self.assertAlmostEqual(ev[1][1], 3.2, delta=0.03)

    def test_unreadable_switch_quits_for_a_restart(self):
        class Broken(MockHook):
            def read_pressed(self):
                if getattr(self, "broken", False):
                    raise RuntimeError("gpio gone")
                return True
        q = queue.Queue()
        h = Broken(config.load(None), q, interactive=False)
        with mock.patch.object(hook_mod, "READ_FAIL_S", 0.2):
            h.start()
            h.broken = True
            ev = q.get(timeout=3)
        self.assertEqual(ev.kind, "quit")
        self.assertTrue(h.failed)

    def test_switch_read_glitch_recovers(self):
        class Flaky(MockHook):
            n = 0

            def read_pressed(self):
                self.n += 1
                if self.n == 5:
                    raise RuntimeError("glitch")
                return self.pressed
        q = queue.Queue()
        h = Flaky(config.load(None), q, interactive=False)
        h.start()
        time.sleep(0.2)
        h.lift()
        self.assertEqual(q.get(timeout=3).kind, PICKUP)
        h.stop()
        self.assertFalse(h.failed)


if __name__ == "__main__":
    unittest.main()


class HoldThroughIntroTests(Base):
    """Paddle held down during the intro: the intro plays to the end, then
    "release the paddle" (no cut-off greeting, no hang-up)."""

    def setUp(self):
        super().setUp()
        write_wav(self.store.assets / "hold_hint.wav", [(0.5, -20)], rate=24000)
        self.audio.slow["intro.wav"] = 1.0
        self.audio.slow["greeting.wav"] = 1.0

    def hold_during_intro(self):
        self.th.start()
        self.wait_for("GREETING")
        time.sleep(0.2)
        self.q.put(Event(HANGUP, time.monotonic()))   # held 1.2 s mid-intro

    def test_intro_finishes_then_hint_then_records_on_release(self):
        self.hold_during_intro()
        self.wait_for("HOLD_HINT")
        h = self.states()
        self.assertEqual(h.index("HOLD_HINT"), h.index("GREETING") + 1)
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("RELEASED")
        self.wait_for("RECORDING")
        self.assertNotIn("HANGUP", self.states())

    def test_never_released_is_a_hangup(self):
        self.hold_during_intro()
        self.wait_for("HOLD_HINT")
        self.th.join(10)
        self.assertIn("HANGUP", self.states())
        self.assertNotIn("RECORDING", self.states())

    def test_released_before_the_intro_ends_just_carries_on(self):
        self.hold_during_intro()
        time.sleep(0.1)
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("RECORDING")
        self.assertNotIn("HOLD_HINT", self.states())
        self.assertNotIn("HANGUP", self.states())

    def test_off_without_a_hint_recording(self):
        (self.store.assets / "hold_hint.wav").unlink()
        self.hold_during_intro()
        self.th.join(10)
        self.assertIn("HANGUP", self.states())
