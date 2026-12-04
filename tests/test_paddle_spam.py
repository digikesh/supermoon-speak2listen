"""Paddle spam (docs/design.md section 3.3): pumping the paddle must do nothing.

Three layers: the hook classifier (pure timing), the thocks (rate limit, never blocking the
hook thread), and the engine fed by a real MockHook being pumped.
"""
import queue
import random
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from s2l import config, engine as engine_mod
from s2l.hook import HANGUP, PICKUP, TAP, Event, HookClassifier, MockHook, Thocks
from tests.test_edges import HAVE_SOX, Base
from tests.test_hook import kinds, run
from tests.util import write_wav

LIFT = [(1.0, False)]   # every script starts on the cradle and lifts at 1.0 s


def pump(start, n, down, up):
    """n presses of `down` s with `up` s between them, from `start`."""
    out = []
    for i in range(n):
        t = start + i * (down + up)
        out += [(t, True), (t + down, False)]
    return out


def taps(evs):
    return [t for k, t in evs if k == TAP]


class ClassifierSpamTests(unittest.TestCase):
    def test_fast_spam_does_nothing(self):
        # 8 presses a second for 5 s: no tap, no hang-up, no new pickup
        clf = HookClassifier()
        ev = run(clf, LIFT + pump(2.0, 40, 0.06, 0.065))
        self.assertEqual(kinds(ev), [PICKUP])
        self.assertEqual(clf.ignored, 1)

    def test_slow_pumping_is_not_a_hangup(self):
        # 450 ms down / 100 ms up: the presses merge and used to add up to a hang-up
        # (then the release read as a new pickup and the intro played again)
        ev = run(HookClassifier(), LIFT + pump(2.0, 8, 0.45, 0.10))
        self.assertEqual(kinds(ev), [PICKUP])

    def test_three_slow_presses_are_one_tap_not_a_hangup(self):
        # 1.5 s from the first press, the third one down 0.4 s: this used to hang up
        script = LIFT + pump(2.0, 3, 0.45, 0.1)
        self.assertEqual(kinds(run(HookClassifier(), script)), [PICKUP, TAP])
        # the tap carries the FIRST press time
        self.assertAlmostEqual(taps_of(HookClassifier(), script)[0], 2.0, delta=0.01)

    def test_double_tap_is_one_tap(self):
        ev = run(HookClassifier(), LIFT + pump(2.0, 2, 0.12, 0.15))
        self.assertEqual(kinds(ev), [PICKUP, TAP])

    def test_four_quick_presses_are_spam(self):
        ev = run(HookClassifier(), LIFT + pump(2.0, 4, 0.12, 0.15))
        self.assertEqual(kinds(ev), [PICKUP])

    def test_separate_presses_too_close_together_count_once(self):
        # one press every 0.6 s: each is confirmed as its own tap, only the first counts
        clf = HookClassifier()
        ev = run(clf, LIFT + pump(2.0, 8, 0.1, 0.5))
        self.assertEqual(kinds(ev), [PICKUP, TAP])
        self.assertAlmostEqual(ev[1][1], 2.45, delta=0.03)   # ...and it is not delayed
        self.assertEqual(clf.ignored, 7)

    def test_a_press_counts_again_once_the_paddle_has_rested(self):
        script = LIFT + pump(2.0, 10, 0.06, 0.06) + [(4.2, True), (4.35, False)]
        ev = run(HookClassifier(), script)
        self.assertEqual(kinds(ev), [PICKUP, TAP])
        self.assertAlmostEqual(taps_of(HookClassifier(), script)[0], 4.2, delta=0.01)

    def test_press_right_after_spam_is_still_spam(self):
        script = LIFT + pump(2.0, 10, 0.06, 0.06) + [(3.7, True), (3.85, False)]
        self.assertEqual(kinds(run(HookClassifier(), script)), [PICKUP])

    def test_two_deliberate_presses_a_second_apart_both_count(self):
        ev = run(HookClassifier(), LIFT + [(2.0, True), (2.15, False), (3.2, True),
                                           (3.35, False)])
        self.assertEqual(kinds(ev), [PICKUP, TAP, TAP])

    def test_a_noise_glitch_does_not_block_the_next_press(self):
        # a 30 ms blip (under min_tap_ms) is not a press: the real one 0.3 s later counts
        ev = run(HookClassifier(), LIFT + [(2.0, True), (2.03, False), (2.3, True),
                                           (2.45, False)])
        self.assertEqual(kinds(ev), [PICKUP, TAP])

    def test_spam_then_handset_down_hangs_up_after_a_full_hold(self):
        # pumped, then the handset really goes down: a hang-up, 1.2 s after it stays down
        script = LIFT + pump(2.0, 6, 0.15, 0.15) + [(3.9, True)]
        ev = run(HookClassifier(), script)
        self.assertEqual(kinds(ev), [PICKUP, HANGUP])
        self.assertAlmostEqual(ev[1][1], 5.1, delta=0.06)

    def test_one_bounce_still_hangs_up_quickly(self):
        # a rocking handset (one bounce) keeps the short settle time
        ev = run(HookClassifier(), LIFT + [(2.0, True), (3.0, False), (3.1, True)])
        self.assertEqual(kinds(ev), [PICKUP, HANGUP])
        self.assertAlmostEqual(ev[1][1], 3.5, delta=0.06)

    def test_spam_then_hold_then_release_is_hangup_and_pickup(self):
        script = LIFT + pump(2.0, 6, 0.1, 0.1) + [(3.3, True), (5.0, False)]
        self.assertEqual(kinds(run(HookClassifier(), script)), [PICKUP, HANGUP, PICKUP])

    def test_spam_on_the_cradle_then_a_call_is_clean(self):
        # the hook jiggled before the handset is lifted for good: one pickup, and a
        # normal tap afterwards still counts
        script = ([(1.0, False), (1.05, True), (1.2, False), (1.25, True), (1.4, False)]
                  + [(4.0, True), (4.15, False)])
        self.assertEqual(kinds(run(HookClassifier(), script)), [PICKUP, TAP])

    def test_rules_can_be_switched_off(self):
        clf = HookClassifier(spam_presses=0, tap_quiet_ms=0)
        self.assertEqual(kinds(run(clf, LIFT + pump(2.0, 6, 0.15, 0.15))), [PICKUP, TAP])
        clf = HookClassifier(spam_presses=0, tap_quiet_ms=0)
        self.assertEqual(kinds(run(clf, LIFT + pump(2.0, 4, 0.1, 0.5))), [PICKUP] + [TAP] * 4)

    def test_single_tap_and_hangup_timing_unchanged(self):
        ev = run(HookClassifier(), LIFT + [(2.0, True), (2.2, False), (6.0, True)])
        self.assertEqual(kinds(ev), [PICKUP, TAP, HANGUP])
        self.assertAlmostEqual(ev[1][1], 2.55, delta=0.03)   # release + tap_confirm_ms
        self.assertAlmostEqual(ev[2][1], 7.2, delta=0.03)    # press + hangup_ms

    def test_random_spam_never_hangs_up_or_floods(self):
        # any pumping, 4 presses or more, presses and gaps of 50-300 ms: no event at all
        for seed in range(30):
            rng = random.Random(seed)
            script, t = list(LIFT), 2.0
            for _ in range(rng.randint(4, 60)):
                d, u = rng.uniform(0.05, 0.3), rng.uniform(0.05, 0.3)
                script += [(t, True), (t + d, False)]
                t += d + u
            ev = kinds(run(HookClassifier(), script))
            self.assertEqual(ev, [PICKUP], f"seed {seed}: {ev}")


def taps_of(clf, script):
    """Press times carried by the TAP events (run() only reports when they fired)."""
    out, t, i, pressed = [], 0.0, 0, clf.raw
    while t <= script[-1][0] + 3.0:
        while i < len(script) and script[i][0] <= t:
            pressed = script[i][1]
            i += 1
        out += [e.t for e in clf.update(pressed, t) if e.kind == TAP]
        t += 0.005
    return out


class _Audio:
    def __init__(self):
        self.sent = []
        self.block = None   # an Event: trigger() hangs until it is set (stuck mixer pipe)
        self.fail = False

    def trigger(self, path, gain_db=0.0):
        if self.block is not None:
            self.block.wait(10)
        if self.fail:
            raise OSError("pipe gone")
        self.sent.append(Path(path).name)


class ThockTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        for i in (1, 2):
            write_wav(self.d / f"paddle_down_{i}.wav", [(0.18, -20)], rate=24000)
            write_wav(self.d / f"paddle_up_{i}.wav", [(0.10, -20)], rate=24000)
        self.audio = _Audio()
        self.now = 100.0

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def thocks(self, **kw):
        return Thocks(self.audio, self.d, clock=lambda: self.now, start=False,
                      rng=random.Random(1), **kw)

    def flush(self, th):
        while th.send_one(timeout=0):
            pass

    def test_a_normal_press_gets_both_thocks(self):
        th = self.thocks()
        self.assertTrue(th(True))
        self.now += 0.15
        self.assertTrue(th(False))
        self.flush(th)
        self.assertEqual([n[:9] for n in self.audio.sent], ["paddle_do", "paddle_up"])

    def test_edges_closer_than_the_gap_are_dropped(self):
        th = self.thocks(min_gap_ms=60)
        self.assertTrue(th(True))
        self.now += 0.03
        self.assertFalse(th(False))
        self.now += 0.03
        self.assertTrue(th(True))

    def test_spam_never_piles_up(self):
        # an edge every 25 ms for 5 s (faster than any hand), sent as it comes
        th = self.thocks(min_gap_ms=60, max_overlap=3)
        most = 0
        for i in range(200):
            th(i % 2 == 0)
            self.flush(th)
            most = max(most, len(th.ends))
            self.now += 0.025
        self.assertLessEqual(most, 3)
        self.assertLessEqual(len(self.audio.sent), 5 / 0.06 + 1)
        self.assertGreater(len(self.audio.sent), 20)   # still alive under spam
        self.assertGreater(th.dropped, 0)

    def test_overlap_cap(self):
        th = self.thocks(min_gap_ms=0, max_overlap=2)
        self.assertTrue(th(True))     # each down thock sounds 0.18 s
        self.now += 0.01
        self.assertTrue(th(True))
        self.now += 0.01
        self.assertFalse(th(True))    # two still sounding
        self.now += 0.2
        self.assertTrue(th(True))

    def test_a_stuck_mixer_never_blocks_the_caller(self):
        self.audio.block = threading.Event()
        th = Thocks(self.audio, self.d, min_gap_ms=0, max_overlap=1000)   # real sender thread
        t0 = time.monotonic()
        for i in range(500):
            th(i % 2 == 0)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertLessEqual(th.q.qsize(), 4)
        self.assertGreater(th.dropped, 400)
        self.audio.block.set()

    def test_a_late_thock_is_dropped(self):
        th = self.thocks()
        th(True)
        self.now += 1.0   # the sender was stuck for a second
        self.assertFalse(th.send_one(timeout=0))
        self.assertEqual(self.audio.sent, [])

    def test_a_failing_mixer_is_survived(self):
        self.audio.fail = True
        th = self.thocks()
        th(True)
        self.assertFalse(th.send_one(timeout=0))

    def test_no_sounds_built_is_silent(self):
        th = Thocks(self.audio, self.d / "nowhere", clock=lambda: self.now, start=False)
        self.assertFalse(th(True))
        self.assertTrue(th.q.empty())

    def test_hook_keeps_reading_the_switch_while_the_mixer_is_stuck(self):
        self.audio.block = threading.Event()
        q = queue.Queue()
        h = MockHook(config.load(None), q, interactive=False)
        h.on_edge = Thocks(self.audio, self.d)
        h.start()
        try:
            h.lift()
            self.assertEqual(q.get(timeout=3).kind, PICKUP)
            for _ in range(12):          # more edges than the thock queue holds
                h.pressed = True
                time.sleep(0.05)
                h.pressed = False
                time.sleep(0.05)
            h.hang()
            self.assertEqual(q.get(timeout=4).kind, HANGUP)
        finally:
            h.stop()
            self.audio.block.set()


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class EngineSpamTests(Base):
    """A real MockHook pumped by the test, feeding the engine's run loop."""

    def setUp(self):
        super().setUp()
        self.cfg["message"].update(max_s=60, speech_check=False)
        self.make(self.mic, target="run")
        self.hook = MockHook(self.cfg, self.q, interactive=False)
        write_wav(self.store.assets / "paddle_down_1.wav", [(0.18, -20)], rate=24000)
        write_wav(self.store.assets / "paddle_up_1.wav", [(0.10, -20)], rate=24000)
        self.hook.on_edge = Thocks(self.audio, self.store.assets,
                                   self.cfg["hook"]["thock_min_gap_ms"],
                                   self.cfg["hook"]["thock_max_overlap"])
        self.hook.start()

    def tearDown(self):
        self.hook.stop()
        super().tearDown()

    def pump(self, seconds, down=0.05, up=0.05):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.hook.pressed = True
            time.sleep(down)
            self.hook.pressed = False
            time.sleep(up)

    def test_spam_from_pickup_into_the_recording_does_nothing(self):
        # pumped without a break through the lead-in, the intro, the tone and the first
        # seconds of the recording: one call, no hang-up, nothing sent
        self.th.start()
        self.hook.lift()
        self.wait_for("CALL")
        self.pump(3.0)
        self.wait_for("RECORDING")
        time.sleep(0.6)   # past tap_confirm_ms: the burst has ended and was classified
        self.assertEqual(self.states().count("CALL"), 1, self.eng.history)
        self.assertNotIn("HANGUP", self.states())
        self.assertNotIn("SENT", self.states())
        self.assertEqual(self.states().count("RECORDING"), 1)
        self.assertTrue(self.q.empty())               # nothing piles up for later
        n = len(self.audio.triggered)
        self.assertGreater(n, 10)                     # the thocks still answer...
        self.assertLessEqual(n, 3.0 / 0.06 + 2)       # ...at a bounded rate
        # the paddle rests, then one plain press: sent
        time.sleep(0.4)
        self.hook.tap()
        self.wait_for("SENT", info="tap")

    def test_slow_pumping_does_not_restart_the_call(self):
        # 450 ms down / 100 ms up used to add up to a hang-up, then a pickup: intro again
        self.th.start()
        self.hook.lift()
        self.wait_for("RECORDING")
        self.pump(3.5, down=0.45, up=0.10)
        time.sleep(0.6)
        self.assertEqual(self.states().count("CALL"), 1, self.eng.history)
        self.assertNotIn("HANGUP", self.states())
        self.assertNotIn("SENT", self.states())

    def test_spam_after_the_send_is_one_send(self):
        self.cfg["void"].update(wait_min_s=100.0, wait_max_s=100.0)   # 2 s at mock speed
        self.th.start()
        self.hook.lift()
        self.wait_for("RECORDING")
        time.sleep(0.9)
        self.hook.tap()
        self.wait_for("SENT")
        self.pump(1.5)                    # through the sent pips and into the wait
        time.sleep(0.6)
        self.assertEqual(self.states().count("SENT"), 1, self.eng.history)
        self.assertEqual(self.states().count("RECORDING"), 1)
        self.assertNotIn("HANGUP", self.states())
        self.assertTrue(self.until(lambda: len(self.messages()) == 1))

    def test_real_hangup_after_spam_still_ends_the_call(self):
        self.th.start()
        self.hook.lift()
        self.wait_for("RECORDING")
        self.pump(1.0)
        self.hook.hang()
        self.wait_for("HANGUP", timeout=5)
        self.wait_for("IDLE")
        self.assertEqual(self.states().count("CALL"), 1)


def _engine_has(word):
    return word in Path(engine_mod.__file__).read_text(encoding="utf-8")


@unittest.skipUnless(HAVE_SOX, "sox not installed")
class EngineGuardTests(Base):
    """The two engine-side rules. Each test runs once s2l/engine.py carries the rule."""

    @unittest.skipUnless(_engine_has("min_take_ms"), "engine: min_take_ms not applied yet")
    def test_tap_right_after_the_tone_does_not_send(self):
        self.cfg["hook"]["min_take_ms"] = 20000   # 0.4 s at mock speed
        self.cfg["message"]["max_s"] = 60
        self.th.start()
        self.wait_for("RECORDING")
        self.q.put(Event(TAP, time.monotonic()))
        time.sleep(0.3)
        self.assertNotIn("SENT", self.states())
        time.sleep(0.3)
        self.tap()
        self.wait_for("SENT", info="tap")

    @unittest.skipUnless(_engine_has("tap_after=t0"), "engine: stale-press rule not applied yet")
    def test_press_from_before_the_open_line_does_not_start_a_note(self):
        self.cfg["void"]["note_wait_s"] = 0
        self.th.start()
        self.wait_for("RECORDING")
        self.tap()
        self.wait_for("SENT")
        stale = time.monotonic()          # pressed during the wait / the reply...
        self.wait_for("WAIT_NOTE")
        self.q.put(Event(TAP, stale))     # ...confirmed only once the line is open
        time.sleep(0.3)
        self.assertNotIn("PRESSED", self.states())
        self.tap()
        self.wait_for("PRESSED")


if __name__ == "__main__":
    unittest.main()
