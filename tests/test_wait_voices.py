"""Waiting for a press never stays silent: strangers' voices drift in."""
import time

from s2l.hook import TAP, Event
from tests.test_edges import Base
from tests.util import write_wav


class WaitVoicesTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["void"].update(voices_after_s=0.5, note_wait_s=0.2, reply_probability=0.0)
        for i in range(3):
            write_wav(self.store.seeds / f"seed-{i}.wav", [(0.2, None), (2.0, -20)], rate=24000)
        self.make(self.mic)

    def test_voices_drift_in_after_the_gap_and_repeat(self):
        self.th.start()
        self.wait_for("WAIT_NOTE")
        self.wait_for("VOICES", 2)
        self.assertNotIn(("NUDGE", "silence_note"), self.eng.history)

    def test_press_during_voices_starts_the_note(self):
        self.th.start()
        self.wait_for("VOICES")
        self.q.put(Event(TAP, time.monotonic()))
        self.wait_for("PRESSED")
        self.wait_for("RECORDING", 2)

    def test_dropped_take_goes_to_voices_not_a_silent_wait(self):
        self.make(None)                                   # mic hears nothing
        self.cfg["void"]["voices_after_s"] = 30.0         # only "voices now" can be fast
        self.cfg["message"]["max_s"] = 3
        self.th.start()
        self.wait_for("NOTHING")
        self.wait_for("VOICES", timeout=8)
