import unittest

from s2l.hook import HANGUP, HOLD, PICKUP, RELEASE, RESUME, TAP, HookClassifier


def run(clf, script, step=0.005, until=None):
    """script: list of (time, pressed). Samples every `step` s; returns [(kind, t_event)]."""
    events, t, i, pressed = [], 0.0, 0, clf.raw
    end = until if until is not None else script[-1][0] + 3.0
    while t <= end:
        while i < len(script) and script[i][0] <= t:
            pressed = script[i][1]
            i += 1
        for ev in clf.update(pressed, t):
            events.append((ev.kind, round(t, 3)))
        t += step
    return events


def kinds(evs):
    return [k for k, _ in evs]


class HookTests(unittest.TestCase):
    def clf(self, **kw):
        return HookClassifier(initial_pressed=kw.pop("initial", True), **kw)

    def test_pickup_tap_hangup(self):
        ev = run(self.clf(), [(1.0, False), (3.0, True), (3.2, False), (6.0, True)])
        self.assertEqual(kinds(ev), [PICKUP, TAP, HANGUP])
        self.assertLess(dict((k, t) for k, t in ev)[HANGUP], 7.3)

    def test_knock_on_cradle_is_not_pickup(self):
        ev = run(self.clf(), [(1.0, False), (1.05, True)])
        self.assertEqual(kinds(ev), [])

    def test_bounce_does_not_tap(self):
        # 10 ms glitches while off-hook are filtered by the debounce
        script = [(1.0, False), (2.0, True), (2.01, False), (2.5, True), (2.51, False)]
        self.assertEqual(kinds(run(self.clf(), script)), [PICKUP])

    def test_hangup_fires_while_held(self):
        ev = run(self.clf(), [(1.0, False), (2.0, True)], until=3.5)
        self.assertEqual(kinds(ev), [PICKUP, HANGUP])

    def test_rocking_handset_is_hangup_not_tap(self):
        # set down, bounces up for 200 ms, settles: must hang up, never send
        script = [(1.0, False), (2.0, True), (2.3, False), (2.5, True)]
        self.assertEqual(kinds(run(self.clf(), script)), [PICKUP, HANGUP])

    def test_tap_needs_confirm_window(self):
        clf = self.clf(tap_confirm_ms=350)
        ev = run(clf, [(1.0, False), (2.0, True), (2.15, False)], until=2.4)
        self.assertEqual(kinds(ev), [PICKUP])  # not yet confirmed at 2.4 s
        ev = run(self.clf(tap_confirm_ms=350), [(1.0, False), (2.0, True), (2.15, False)])
        self.assertEqual(kinds(ev), [PICKUP, TAP])

    def test_tap_event_carries_press_time(self):
        clf = self.clf()
        out = []
        t = 0.0
        for when, p in [(0, True), (1.0, False), (2.0, True), (2.2, False)]:
            pass
        script = [(1.0, False), (2.0, True), (2.2, False)]
        pressed, i = True, 0
        while t < 4:
            while i < len(script) and script[i][0] <= t:
                pressed = script[i][1]
                i += 1
            out += clf.update(pressed, t)
            t += 0.005
        tap = [e for e in out if e.kind == TAP][0]
        self.assertAlmostEqual(tap.t, 2.0, delta=0.01)

    def test_offhook_at_boot_waits_for_hangup(self):
        clf = self.clf(initial=False)
        ev = run(clf, [(0.5, False), (2.0, True), (4.0, False)])
        self.assertEqual(kinds(ev), [PICKUP])  # only after a full hang-up + lift
        self.assertGreater(ev[0][1], 4.0)

    def test_offhook_at_start_starts_a_call(self):
        clf = HookClassifier(initial_pressed=False, call_offhook=True)
        ev = run(clf, [(0.5, False), (1.0, True), (1.2, False)])
        self.assertEqual(kinds(ev), [PICKUP, TAP])   # a call at once, then presses count

    def test_resume_after_crash_restart(self):
        clf = HookClassifier(initial_pressed=False, resume_offhook=True)
        ev = run(clf, [(0.5, False), (1.0, True), (1.2, False)])
        self.assertEqual(kinds(ev), [RESUME, TAP])


def run_alive(clf, script, alive=(), until=None, step=0.005):
    """Like run(), and calls keep_alive(t) at each time in `alive` (close speech heard)."""
    events, t, i, j, pressed = [], 0.0, 0, 0, clf.raw
    alive = sorted(alive)
    end = until if until is not None else script[-1][0] + 3.0
    while t <= end:
        while i < len(script) and script[i][0] <= t:
            pressed = script[i][1]
            i += 1
        while j < len(alive) and alive[j] <= t:
            clf.keep_alive(t)
            j += 1
        for ev in clf.update(pressed, t):
            events.append((ev.kind, round(t, 3)))
        t += step
    return events


class HangUpV3Tests(unittest.TestCase):
    """Brief 2.1: pedal down 10 s with no close speech is a hang-up; speech restarts it."""

    def clf(self, **kw):
        kw.setdefault("reset_ms", 10000)
        kw.setdefault("reset_max_ms", 120000)
        return HookClassifier(initial_pressed=True, **kw)

    def hangups(self, evs):
        return [t for k, t in evs if k == HANGUP]

    def test_silent_hold_hangs_up_at_10_s(self):
        ev = run_alive(self.clf(), [(1.0, False), (5.0, True)], until=20)
        self.assertEqual(kinds(ev), [PICKUP, HOLD, HANGUP])
        self.assertAlmostEqual(self.hangups(ev)[0], 15.0, delta=0.05)

    def test_keep_alive_at_8_s_moves_it_to_18_s(self):
        ev = run_alive(self.clf(), [(1.0, False), (5.0, True)], alive=[13.0], until=30)
        self.assertAlmostEqual(self.hangups(ev)[0], 23.0, delta=0.05)

    def test_talking_keeps_a_hold_open_for_a_minute(self):
        talk = [5.0 + 0.5 * i for i in range(130)]   # speech every 0.5 s for 65 s
        ev = run_alive(self.clf(), [(1.0, False), (5.0, True), (70.0, False)], alive=talk,
                       until=75)
        self.assertEqual(kinds(ev), [PICKUP, HOLD, RELEASE])

    def test_reset_max_fires_whatever_is_heard(self):
        talk = [5.0 + 0.5 * i for i in range(400)]
        ev = run_alive(self.clf(), [(1.0, False), (5.0, True)], alive=talk, until=130)
        self.assertAlmostEqual(self.hangups(ev)[0], 125.0, delta=0.05)

    def test_reset_max_zero_is_off(self):
        talk = [5.0 + 0.5 * i for i in range(400)]
        ev = run_alive(self.clf(reset_max_ms=0), [(1.0, False), (5.0, True)], alive=talk,
                       until=180)
        self.assertEqual(self.hangups(ev), [])

    def test_release_before_the_hang_up_is_never_a_hang_up(self):
        for up in (5.5, 6.5, 9.0, 14.9):
            ev = run_alive(self.clf(), [(1.0, False), (5.0, True), (up, False)], until=30)
            self.assertNotIn(HANGUP, kinds(ev), up)

    def test_keep_alive_with_the_pedal_up_does_nothing(self):
        ev = run_alive(self.clf(), [(1.0, False), (8.0, True)], alive=[3.0, 6.0], until=25)
        self.assertAlmostEqual(self.hangups(ev)[0], 18.0, delta=0.05)

    def test_keep_alive_is_forgotten_by_the_next_press(self):
        ev = run_alive(self.clf(), [(1.0, False), (5.0, True), (7.0, False), (9.0, True)],
                       alive=[6.0], until=25)
        self.assertAlmostEqual(self.hangups(ev)[0], 19.0, delta=0.05)

    def test_time_only_mode_ignores_speech(self):
        ev = run_alive(self.clf(reset_needs_silence=False), [(1.0, False), (5.0, True)],
                       alive=[10.0, 13.0], until=20)
        self.assertAlmostEqual(self.hangups(ev)[0], 15.0, delta=0.05)

    def test_after_a_hang_up_a_lift_is_a_pickup(self):
        ev = run_alive(self.clf(), [(1.0, False), (5.0, True), (16.0, False)], until=20)
        self.assertEqual(kinds(ev), [PICKUP, HOLD, HANGUP, PICKUP])


if __name__ == "__main__":
    unittest.main()
