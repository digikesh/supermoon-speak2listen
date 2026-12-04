"""Edge cases: the hook switch failing or bouncing, and the engine surviving a broken
sound card, a stuck player, a missing listener line and a lost mic (brief sections 2, 10)."""
import queue
import time
import unittest
from unittest import mock

from s2l import config, hook as hook_mod
from s2l.engine import ECHO_MURMUR, IDLE, TALKING, WAIT_PRESS
from s2l.hook import HANGUP, PICKUP, TAP, Event, HookClassifier, MockHook
from tests.test_engine import Base, FakeListener, Handle
from tests.test_hook import kinds, run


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


class EngineEdgeTests(Base):
    def test_playback_that_cannot_start_does_not_stop_the_call(self):
        def broken(*a, **k):
            raise OSError("card gone")
        self.audio.play = broken
        self.ev(PICKUP)
        self.until(WAIT_PRESS)   # no consent, no intro: straight on
        self.press()
        self.assertEqual(self.eng.state, TALKING)

    def test_stuck_player_is_given_up_on(self):
        class Never(Handle):
            def poll(self):
                return None
        self.audio.play = lambda path, duck=False, gain_db=0.0: Never(self.clock, 0)
        self.ev(PICKUP)
        t = self.clock.t
        t_wait = self.until(WAIT_PRESS)
        self.assertLess(t_wait - t, 100)   # consent and intro each cut after their limit

    def test_missing_reply_file_still_uses_up_its_stage(self):
        self.audio.simulated = False       # real files only, and none are built
        self.to_echo()                     # the decay still runs to the end
        self.assertEqual(len(self.an.events("reply")), 8)

    def test_recording_that_cannot_start_keeps_the_booth_going(self):
        def broken(*a, **k):
            raise OSError("no capture device")
        self.audio.record = broken
        self.to_talking()
        self.hang_up()
        self.assertEqual(self.eng.state, IDLE)

    def test_no_mic_audio_means_no_speech_timeout_still_works(self):
        self.to_talking()
        self.eng.s.tail = None
        self.run_for(121)
        self.assertEqual(self.ends(), ["timeout_no_speech"])

    def test_a_failing_listener_call_is_survived(self):
        self.to_talking()
        def bad(t):
            raise RuntimeError("bug")
        self.eng.s.listener.tick = bad
        self.run_for(2)
        self.assertEqual(self.eng.state, TALKING)

    def test_status_page_errors_never_matter(self):
        class Bad:
            def set(self, **k):
                raise RuntimeError("page broke")
        self.eng.status = Bad()
        self.to_echo()
        self.assertEqual(self.eng.state, ECHO_MURMUR)

    def test_fast_hand_off_inherits_the_session(self):
        # handset down 5 s and up again: no hang-up from the hook, so the session goes on
        self.to_talking()
        sid = self.eng.s.sid
        self.ev(TAP)
        self.assertEqual((self.eng.state, self.eng.s.sid), (TALKING, sid))

    def test_hang_up_event_twice_is_harmless(self):
        self.to_talking()
        self.hang_up()
        self.ev(HANGUP)
        self.assertEqual(self.eng.state, IDLE)
        self.assertEqual(self.ends(), ["hangup"])


if __name__ == "__main__":
    unittest.main()
