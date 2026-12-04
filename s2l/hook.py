"""Hook switch: one switch, three meanings (pickup, press, hang-up).

The switch is PRESSED while the handset rests on the cradle.
HookClassifier is pure logic fed with (pressed, time) samples so it can be unit tested.

Rules (docs/design.md section 4):
- pickup : released and stays released >= pickup_ms (while on-hook)
- tap    : off-hook press shorter than hangup_ms, then the switch STAYS released for
           tap_confirm_ms. A re-press inside that window is treated as the same press
           continuing (a handset rocking on the cradle must not send the take).
- hangup : off-hook press held >= hangup_ms, measured from the first press; fires while held,
           and only once the switch has stayed down hangup_settle_ms without a break. So a
           handset rocking on the cradle hangs up as soon as it settles, while rapid repeated
           taps (each one merging into the last) never do.

With reset_ms (docs/design.md section 3.9) a long press has two stages:
- hold   : held >= hangup_ms (same settle rules as the hang-up below): HOLD, t = press start.
           Letting go before reset_ms: RELEASE. The call decides what a hold means.
- hangup : held >= reset_ms: HANGUP (the reset). A handset on the cradle simply stays down.

v3 (brief section 2.1): a hand holding the pedal looks exactly like the handset on it, so
the reset also needs silence. keep_alive(t), called when close speech is heard during a
hold, moves the start of the reset timer to t: a visitor can hold the pedal and talk for
minutes. reset_max_ms, measured from the real press and never moved, hangs up anyway
(a loud hall the resting handset keeps hearing). 0 = off.

Paddle spam (docs/design.md section 3.3): pumping the paddle must do nothing.
- a merged press of more than ROCK_PRESSES presses is a burst, not a rocking handset: it
  only hangs up after a full, unbroken hangup_ms hold (so pumping never ends the call)
- a burst of spam_presses or more presses sends no tap at all
- a press that starts within tap_quiet_ms of the previous press's release sends no tap:
  the paddle has to rest before a press counts again. The first press of a slow run
  counts, the rest do not.
- the thocks (Thocks) are spaced out, capped and sent from their own thread.
"""
import logging
import queue
import random
import sys
import threading
import time
from collections import deque, namedtuple
from pathlib import Path

log = logging.getLogger("s2l.hook")

PICKUP, TAP, HANGUP, RESUME = "pickup", "tap", "hangup", "resume"
HOLD, RELEASE = "hold", "release"
READ_FAIL_S = 5.0    # switch unreadable this long -> quit, so systemd restarts the service
ROCK_PRESSES = 2     # a handset settling on the cradle: at most this many presses merged
THOCK_STALE_S = 0.25  # a thock this late is worse than none
Event = namedtuple("Event", "kind t")  # t = press start for TAP, event time otherwise


class HookClassifier:
    def __init__(self, debounce_ms=20, pickup_ms=80, min_tap_ms=40, hangup_ms=1200,
                 tap_confirm_ms=350, initial_pressed=True, t0=0.0, resume_offhook=False,
                 call_offhook=False,
                 hangup_settle_ms=400, spam_presses=4, tap_quiet_ms=800, reset_ms=0,
                 reset_max_ms=0, reset_needs_silence=True):
        self.debounce = debounce_ms / 1000
        self.pickup = pickup_ms / 1000
        self.min_tap = min_tap_ms / 1000
        self.hangup = hangup_ms / 1000
        self.confirm = tap_confirm_ms / 1000
        self.settle = min(hangup_settle_ms, hangup_ms) / 1000
        self.spam = spam_presses       # 0 = off
        self.reset = reset_ms / 1000 if reset_ms and reset_ms > hangup_ms else None
        # the backstop only means something when it is longer than the reset itself
        self.reset_max = (reset_max_ms / 1000 if self.reset and reset_max_ms
                          and reset_max_ms > reset_ms else None)
        self.needs_silence = reset_needs_silence
        self.alive_t = None   # last close speech heard during this hold (keep_alive)
        self.holding = False  # HOLD sent for the current press, no RELEASE/HANGUP yet
        self.quiet = tap_quiet_ms / 1000
        self.presses = 1     # presses merged into the current one
        self.crowded = False  # the current press started too soon after the last one
        self.touch_t = None  # release of the last off-hook press (a tap or part of a burst)
        self.ignored = 0     # taps dropped as spam (for the log and the tests)
        self.down_t = t0     # start of the current unbroken press
        self.raw = initial_pressed
        self.raw_since = t0
        self.stable = initial_pressed
        self.press_t = t0 if initial_pressed else None
        self.release_t = None
        self.pending_tap = None  # (press_t, release_t)
        self.hung = initial_pressed
        self.offhook = False
        self.stale = False
        self.pending_resume = False
        self.pending_pickup = False
        if not initial_pressed:
            if resume_offhook:  # service restarted mid-call: carry on
                self.offhook = True
                self.pending_resume = True
            elif call_offhook:  # handset up at start: never idle, a call starts
                self.offhook = True
                self.pending_pickup = True
            else:  # handset left off at boot: ignore until a full hang-up press
                self.stale = True

    def keep_alive(self, t):
        """Close speech heard at t while the pedal is down: restart the reset timer from t.
        Ignored when the pedal is up, after the hang-up, or without the reset stage."""
        if (self.reset and self.needs_silence and self.stable and not self.hung
                and self.press_t is not None and t >= self.press_t):
            self.alive_t = t if self.alive_t is None else max(self.alive_t, t)

    def update(self, pressed, t):
        events = []
        if self.pending_resume:
            self.pending_resume = False
            events.append(Event(RESUME, t))
        if self.pending_pickup:
            self.pending_pickup = False
            events.append(Event(PICKUP, t))
        if pressed != self.raw:
            self.raw, self.raw_since = pressed, t
        if self.raw != self.stable and t - self.raw_since >= self.debounce:
            self.stable = self.raw
            edge_t = self.raw_since
            if self.stable:  # press edge
                self.down_t = edge_t
                self.alive_t = None
                if self.pending_tap is not None:
                    # re-pressed inside the confirm window: same press continues
                    self.press_t = self.pending_tap[0]
                    self.pending_tap = None
                    self.presses += 1
                else:
                    self.press_t = edge_t
                    self.presses = 1
                    self.crowded = (self.touch_t is not None
                                    and edge_t - self.touch_t < self.quiet)
                self.hung = False
            else:  # release edge
                if self.holding:   # let go after a hold, before the reset
                    self.holding = False
                    if self.offhook:
                        events.append(Event(RELEASE, edge_t))
                    self.touch_t = edge_t
                elif (self.offhook and self.press_t is not None and not self.hung
                        and edge_t - self.press_t >= self.min_tap):
                    self.pending_tap = (self.press_t, edge_t)
                    self.touch_t = edge_t
                self.press_t = None
                self.release_t = edge_t
        if self.stable:
            settled = (self.press_t is not None
                       and t - self.down_t >= (self.settle if self.presses <= ROCK_PRESSES
                                               else self.hangup))
            if (self.reset and not self.hung and not self.holding and settled
                    and t - self.press_t >= self.hangup):
                self.holding = True
                if self.offhook:
                    events.append(Event(HOLD, self.press_t))
            elif not self.hung and settled and self._due(t):
                self.hung = True
                self.holding = False
                if self.offhook:
                    events.append(Event(HANGUP, t))
                self.offhook = False
                self.stale = False
        else:
            if self.pending_tap is not None and t - self.pending_tap[1] >= self.confirm:
                if self.offhook:
                    burst = self.spam and self.presses >= self.spam
                    if burst or self.crowded:
                        self.ignored += 1
                        log.info("hook: tap ignored (%s)", f"{self.presses} quick presses"
                                 if burst else "too soon after the last press")
                    else:
                        events.append(Event(TAP, self.pending_tap[0]))
                self.pending_tap = None
            if (not self.offhook and not self.stale and self.release_t is not None
                    and t - self.release_t >= self.pickup):
                self.offhook = True
                events.append(Event(PICKUP, t))
        return events


    def _due(self, t):
        """Has the current press lasted long enough to be a hang-up?"""
        if self.reset_max and t - self.press_t >= self.reset_max:
            return True   # the backstop: whatever was heard
        start = self.press_t if self.alive_t is None else max(self.press_t, self.alive_t)
        return t - start >= (self.reset or self.hangup)


class _PollingHook:
    """Polls a level source and feeds the classifier; pushes events to a queue."""

    def __init__(self, cfg, events: queue.Queue, resume_offhook=False):
        self.cfg = cfg
        self.events = events
        self.resume_offhook = resume_offhook
        self._stop = threading.Event()
        self.offhook_since = None
        self.on_edge = None   # called with pressed (bool) on every debounced edge (thocks)
        self.failed = False   # the switch could not be read: the service should restart

    def read_pressed(self):
        raise NotImplementedError

    def start(self):
        h = self.cfg["hook"]
        first = self.read_pressed()
        # "call": handset up at start (boot, deploy or crash restart alike) is a full call:
        # intro, then the wait for a press. Never idle, never straight into recording
        if h.get("offhook_at_start", "call") == "call":
            self.resume_offhook = False
        self.clf = HookClassifier(h["debounce_ms"], h["pickup_ms"], h["min_tap_ms"],
                                  h["hangup_ms"], h.get("tap_confirm_ms", 350),
                                  initial_pressed=first, t0=time.monotonic(),
                                  resume_offhook=self.resume_offhook,
                                  call_offhook=h.get("offhook_at_start", "call") == "call",
                                  hangup_settle_ms=h.get("hangup_settle_ms", 400),
                                  spam_presses=h.get("spam_presses", 4),
                                  tap_quiet_ms=h.get("tap_quiet_ms", 800),
                                  reset_ms=h.get("reset_ms", 0),
                                  reset_max_ms=h.get("reset_max_ms", 0),
                                  reset_needs_silence=h.get("reset_needs_silence", True))
        if not first:
            log.warning("handset off the hook at start: %s",
                        "resuming the call" if self.resume_offhook
                        else "starting a call (never idle with the handset up)"
                        if h.get("offhook_at_start", "call") == "call"
                        else "waiting for a hang-up first")
        threading.Thread(target=self._loop, name="hook", daemon=True).start()

    def _loop(self):
        period = self.cfg["hook"]["poll_ms"] / 1000
        warn_after = 3600
        bad_since = None
        while not self._stop.is_set():
            now = time.monotonic()
            try:
                pressed = self.read_pressed()
                bad_since = None
            except Exception as e:
                # a dead hook thread is a dead booth that still looks alive: retry, and if
                # the switch stays unreadable, stop the service so systemd starts it again
                if bad_since is None:
                    bad_since = now
                    log.error("hook switch read failed: %s", e)
                elif now - bad_since > READ_FAIL_S:
                    log.error("hook switch unreadable for %.0f s: quitting for a restart",
                              READ_FAIL_S)
                    self.failed = True
                    self.events.put(Event("quit", now))
                    return
                time.sleep(period)
                continue
            before = self.clf.stable
            evs = self.clf.update(pressed, now)
            if self.clf.stable != before and self.on_edge:
                try:
                    self.on_edge(self.clf.stable)
                except Exception as e:  # a sound must never stop the hook
                    log.warning("edge sound: %s", e)
            for ev in evs:
                log.info("hook: %s", ev.kind)
                self.events.put(ev)
            # a broken wire reads exactly like a lifted handset: say so in the log
            if pressed:
                self.offhook_since = None
            elif self.offhook_since is None:
                self.offhook_since = now
            elif now - self.offhook_since > warn_after:
                log.warning("switch has read off-hook for over %d min: handset left off "
                            "or hook-switch wire broken?", warn_after // 60)
                warn_after += 3600
            time.sleep(period)

    def keep_alive(self, t):
        """Close speech heard during a hold (called by the engine): see HookClassifier."""
        clf = getattr(self, "clf", None)
        if clf is not None:
            clf.keep_alive(t)

    def stop(self):
        self._stop.set()


class Thocks:
    """The paddle thocks: one on every press and release, heard ~60 ms after the paddle
    moves. Use as hook.on_edge.

    Called on the hook thread, so the call itself only decides and queues: the send to the
    mixer happens on a thread of its own, and a full queue drops the thock. A stuck mixer
    pipe can then never stop the switch from being read. Under spam the thocks stay sparse:
    never closer together than min_gap_ms, never more than max_overlap sounding at once."""

    def __init__(self, audio, mixdir, min_gap_ms=60, max_overlap=3, rng=None,
                 clock=time.monotonic, start=True):
        self.audio, self.mixdir = audio, Path(mixdir)
        self.min_gap, self.max_overlap = min_gap_ms / 1000, max_overlap
        self.rng, self.clock = rng or random.Random(), clock
        self.q = queue.Queue(maxsize=4)
        self.last = None       # when the last thock was let through
        self.ends = deque()    # when each thock still sounding ends
        self.dropped = 0
        self.takes, self.scanned = {}, None
        self._scan()
        if start:
            threading.Thread(target=self._run, name="thocks", daemon=True).start()

    def _scan(self):
        """The takes and their lengths, read once (not on every edge)."""
        from .audio import wav_duration
        self.scanned = self.clock()
        self.takes = {pressed: [(p, wav_duration(p)) for p in
                                sorted(self.mixdir.glob(f"paddle_{d}_*.wav"))]
                      for pressed, d in ((True, "down"), (False, "up"))}

    def __call__(self, pressed):
        now = self.clock()
        takes = self.takes.get(pressed)
        if not takes:
            return False
        while self.ends and self.ends[0] <= now:
            self.ends.popleft()
        if ((self.last is not None and now - self.last < self.min_gap)
                or len(self.ends) >= self.max_overlap):
            self.dropped += 1
            return False
        path, dur = self.rng.choice(takes)
        try:
            self.q.put_nowait((path, now))
        except queue.Full:   # the sender is behind (mixer pipe stuck): never wait for it
            self.dropped += 1
            return False
        self.last = now
        self.ends.append(now + dur)
        return True

    def send_one(self, timeout=None):
        """Send the next queued thock to the mixer (the sender thread's loop body)."""
        try:
            path, t = self.q.get(timeout=timeout)
        except queue.Empty:
            if not any(self.takes.values()) and self.clock() - self.scanned > 30:
                self._scan()   # the sounds were not built at start-up: look again
            return False
        if self.clock() - t > THOCK_STALE_S:
            return False
        try:
            self.audio.trigger(path)
        except Exception as e:   # a sound must never matter
            log.warning("thock: %s", e)
            return False
        return True

    def _run(self):
        while True:
            self.send_one(timeout=5.0)


class GpioHook(_PollingHook):
    def start(self):
        from gpiozero import Button  # imported here so mock mode needs no gpiozero
        self.button = Button(self.cfg["hook"]["gpio"], pull_up=True, bounce_time=None)
        super().start()

    def read_pressed(self):
        return self.button.is_pressed


class MockHook(_PollingHook):
    """Keyboard-driven switch: u = pick up (pedal up), t = press and release,
    h = pedal down (hang up, or a hold if released within reset_ms), q = quit.
    Any other key goes to on_key (main.py: s = start / stop talking into the mock mic)."""

    def __init__(self, cfg, events, interactive=True, resume_offhook=False):
        super().__init__(cfg, events, resume_offhook)
        self.pressed = True
        self.interactive = interactive
        self.on_key = None

    def read_pressed(self):
        return self.pressed

    def start(self):
        super().start()
        if self.interactive:
            threading.Thread(target=self._keys, name="keys", daemon=True).start()

    def lift(self):
        self.pressed = False

    def tap(self, hold=0.15):
        self.pressed = True
        time.sleep(hold)
        self.pressed = False

    def hang(self):
        self.pressed = True

    def _keys(self):
        print("mock hook: u=pick up / pedal up  t=press+release  h=pedal down (hang up)  "
              "s=talk on/off  q=quit", flush=True)
        for line in sys.stdin:
            k = line.strip().lower()
            if k == "u":
                self.lift()
            elif k == "t":
                threading.Thread(target=self.tap, daemon=True).start()
            elif k == "h":
                self.hang()
            elif k == "q":
                self.events.put(Event("quit", time.monotonic()))
                return
            elif k and self.on_key:
                self.on_key(k)
