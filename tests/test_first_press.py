"""The first note of a call waits for a paddle press, like every note after it."""
import time

from s2l.hook import PICKUP, TAP, Event
from tests.test_edges import Base
from tests.util import write_wav


class FirstPressTests(Base):
    def setUp(self):
        super().setUp()
        self.cfg["void"]["first_needs_press"] = True
        self.make(self.mic)

    def test_nothing_records_until_the_paddle(self):
        self.th.start()
        self.wait_for("WAIT_NOTE")
        time.sleep(0.3)
        self.assertNotIn("RECORDING", self.states())
        self.q.put(Event(TAP, time.monotonic()))
        self.wait_for("RECORDING")

    def test_quiet_line_is_press_to_begin_not_silence_note(self):
        write_wav(self.store.assets / "press_to_begin.wav", [(0.3, -20)], rate=24000)
        write_wav(self.store.assets / "silence_note.wav", [(0.3, -20)], rate=24000)
        self.cfg["void"]["note_wait_s"] = 0.2
        self.th.start()
        self.wait_for("NUDGE", info="press_to_begin")
        self.assertNotIn(("NUDGE", "silence_note"), self.eng.history)

    def test_release_hint_goes_straight_to_recording(self):
        write_wav(self.store.assets / "hold_hint.wav", [(0.5, -20)], rate=24000)
        self.audio.slow["intro.wav"] = 1.0
        self.audio.slow["greeting.wav"] = 1.0
        from s2l.hook import HANGUP
        self.th.start()
        self.wait_for("GREETING")
        time.sleep(0.2)
        self.q.put(Event(HANGUP, time.monotonic()))
        self.wait_for("HOLD_HINT")
        self.q.put(Event(PICKUP, time.monotonic()))
        self.wait_for("RECORDING")
        self.assertNotIn("WAIT_NOTE", self.states())
