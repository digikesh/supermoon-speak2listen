"""Hook switch: one switch, three meanings (pickup, send tap, hang-up).

The switch is PRESSED while the handset rests on the cradle.
HookClassifier is pure logic fed with (pressed, time) samples so it can be unit tested.

Rules (docs/design.md section 4):
- pickup : released and stays released >= pickup_ms (while on-hook)
- tap    : off-hook press shorter than hangup_ms, then the switch STAYS released for
           tap_confirm_ms. A re-press inside that window is treated as the same press
           continuing (a handset rocking on the cradle must not send the take).
- hangup : off-hook press held >= hangup_ms, measured from the first press; fires while held.
"""
import logging
import queue
import sys
import threading
import time
from collections import namedtuple

log = logging.getLogger("s2l.hook")

PICKUP, TAP, HANGUP, RESUME = "pickup", "tap", "hangup", "resume"
Event = namedtuple("Event", "kind t")  # t = press start for TAP, event time otherwise


class HookClassifier:
    def __init__(self, debounce_ms=20, pickup_ms=80, min_tap_ms=40, hangup_ms=1200,
                 tap_confirm_ms=350, initial_pressed=True, t0=0.0, resume_offhook=False):
        self.debounce = debounce_ms / 1000
        self.pickup = pickup_ms / 1000
        self.min_tap = min_tap_ms / 1000
        self.hangup = hangup_ms / 1000
        self.confirm = tap_confirm_ms / 1000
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
        if not initial_pressed:
            if resume_offhook:  # service restarted mid-call: carry on
                self.offhook = True
                self.pending_resume = True
            else:  # handset left off at boot: ignore until a full hang-up press
                self.stale = True

    def update(self, pressed, t):
        events = []
        if self.pending_resume:
            self.pending_resume = False
            events.append(Event(RESUME, t))
        if pressed != self.raw:
            self.raw, self.raw_since = pressed, t
        if self.raw != self.stable and t - self.raw_since >= self.debounce:
            self.stable = self.raw
            edge_t = self.raw_since
            if self.stable:  # press edge
                if self.pending_tap is not None:
                    # re-pressed inside the confirm window: same press continues
                    self.press_t = self.pending_tap[0]
                    self.pending_tap = None
                else:
                    self.press_t = edge_t
                self.hung = False
            else:  # release edge
                if (self.offhook and self.press_t is not None and not self.hung
                        and edge_t - self.press_t >= self.min_tap):
                    self.pending_tap = (self.press_t, edge_t)
                self.press_t = None
                self.release_t = edge_t
        if self.stable:
            if (not self.hung and self.press_t is not None
                    and t - self.press_t >= self.hangup):
                self.hung = True
                if self.offhook:
                    events.append(Event(HANGUP, t))
                self.offhook = False
                self.stale = False
        else:
            if self.pending_tap is not None and t - self.pending_tap[1] >= self.confirm:
                if self.offhook:
                    events.append(Event(TAP, self.pending_tap[0]))
                self.pending_tap = None
            if (not self.offhook and not self.stale and self.release_t is not None
                    and t - self.release_t >= self.pickup):
                self.offhook = True
                events.append(Event(PICKUP, t))
        return events


class _PollingHook:
    """Polls a level source and feeds the classifier; pushes events to a queue."""

    def __init__(self, cfg, events: queue.Queue, resume_offhook=False):
        self.cfg = cfg
        self.events = events
        self.resume_offhook = resume_offhook
        self._stop = threading.Event()
        self.offhook_since = None

    def read_pressed(self):
        raise NotImplementedError

    def start(self):
        h = self.cfg["hook"]
        first = self.read_pressed()
        self.clf = HookClassifier(h["debounce_ms"], h["pickup_ms"], h["min_tap_ms"],
                                  h["hangup_ms"], h.get("tap_confirm_ms", 350),
                                  initial_pressed=first, t0=time.monotonic(),
                                  resume_offhook=self.resume_offhook)
        if not first:
            log.warning("handset off the hook at start: %s",
                        "resuming the call" if self.resume_offhook
                        else "waiting for a hang-up first")
        threading.Thread(target=self._loop, name="hook", daemon=True).start()

    def _loop(self):
        period = self.cfg["hook"]["poll_ms"] / 1000
        warn_after = 3600
        while not self._stop.is_set():
            now = time.monotonic()
            pressed = self.read_pressed()
            for ev in self.clf.update(pressed, now):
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

    def stop(self):
        self._stop.set()


class GpioHook(_PollingHook):
    def start(self):
        from gpiozero import Button  # imported here so mock mode needs no gpiozero
        self.button = Button(self.cfg["hook"]["gpio"], pull_up=True, bounce_time=None)
        super().start()

    def read_pressed(self):
        return self.button.is_pressed


class MockHook(_PollingHook):
    """Keyboard-driven switch: u = pick up, t = tap, h = hang up, q = quit."""

    def __init__(self, cfg, events, interactive=True, resume_offhook=False):
        super().__init__(cfg, events, resume_offhook)
        self.pressed = True
        self.interactive = interactive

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
        print("mock hook: u=pick up  t=tap(send)  h=hang up  q=quit", flush=True)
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
