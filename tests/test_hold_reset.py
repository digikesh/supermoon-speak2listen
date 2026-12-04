"""Paddle down 1.2 s = HOLD (the hint, only while a note records), 5 s = reset."""
import time
import unittest

from s2l.hook import HANGUP, HOLD, RELEASE, TAP, Event, HookClassifier
from tests.test_edges import Base
from tests.test_hook import kinds, run
from tests.util import write_wav


class ClassifierTests(unittest.TestCase):
    def clf(self):
        c = HookClassifier(initial_pressed=True, reset_ms=5000)
        run(c, [(0.0, True), (0.5, False), (1.0, False)])   # pickup
        return c

    def test_hold_then_let_go_is_hold_release(self):
        ev = run(self.clf(), [(2.0, True), (4.0, False), (5.0, False)])
        self.assertEqual(kinds(ev), [HOLD, RELEASE])
        self.assertAlmostEqual(ev[0][1], 3.2, delta=0.05)     # fires 1.2 s into the press

    def test_five_seconds_down_is_the_reset(self):
        ev = run(self.clf(), [(2.0, True), (7.5, True)])
        self.assertEqual(kinds(ev), [HOLD, HANGUP])

    def test_short_press_is_still_a_tap(self):
        ev = run(self.clf(), [(2.0, True), (2.3, False), (3.5, False)])
        self.assertEqual(kinds(ev), [TAP])


class HoldInCallTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["hook"]["reset_ms"] = 5000
        self.cfg["message"]["max_s"] = 30
        write_wav(self.store.assets / "hold_hint.wav", [(0.5, -20)], rate=24000)
        self.audio.slow["hold_hint.wav"] = 5.0
        self.make(self.mic)

    def test_hold_while_recording_hints_then_release_sends(self):
        self.th.start()
        self.wait_for("RECORDING")
        time.sleep(1.2)
        t = time.monotonic()
        self.q.put(Event(HOLD, t - 1.2))
        self.wait_for("HOLD_HINT")
        self.q.put(Event(RELEASE, time.monotonic()))
        self.wait_for("RELEASED")
        self.wait_for("SENT")
        self.assertNotIn("HANGUP", self.states())

    def test_hold_outside_a_note_does_nothing(self):
        self.th.start()
        self.wait_for("GREETING")
        self.q.put(Event(HOLD, time.monotonic()))
        self.q.put(Event(RELEASE, time.monotonic() + 0.5))
        self.wait_for("RECORDING")
        self.assertNotIn("HOLD_HINT", self.states())
        self.assertNotIn("HANGUP", self.states())

    def test_reset_during_the_hint_hangs_up(self):
        self.th.start()
        self.wait_for("RECORDING")
        self.q.put(Event(HOLD, time.monotonic()))
        self.wait_for("HOLD_HINT")
        self.q.put(Event(HANGUP, time.monotonic()))
        self.th.join(10)
        self.assertIn("HANGUP", self.states())
