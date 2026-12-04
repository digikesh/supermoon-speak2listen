"""The booth light: an addressable LED strip (WS2812B-type, 30 LEDs) behind the signage.

Two halves:

- The LED service, `python -m s2l.leds`, run by systemd (s2l-leds.service). It owns the
  strip, does all the timing (50 frames a second, ease-in-out glides) and runs as root
  for the PWM driver, so the booth service itself stays unprivileged and an LED fault
  can never touch the audio.
- `LedClient`, used by the booth engine. It sends tiny JSON datagrams to the service on
  localhost UDP: {"level": 0..1, "ramp_s": seconds}. Every message also counts as a
  heartbeat. If the service is not running the client just logs once and carries on.

Fail-safe: no message from the booth for `heartbeat_timeout_s` and the light glides back
to idle (full brightness). The signage must never be left unreadable in the dark.

Levels are *perceived* brightness, 0..1 of `max_brightness`. A gamma curve maps them to
8-bit values, and the fraction left over is spread across the strip (some LEDs one count
higher than others, reshuffled every frame) so the fade has no visible steps.
"""
import argparse
import json
import logging
import math
import random
import socket
import time

log = logging.getLogger("s2l.leds")

DEFAULTS = {
    "enabled": True,
    "driver": "pwm",            # "pwm" (GPIO18, root) | "spi" (GPIO10, spi group) | "null"
    "count": 28,
    "order": "GRB",             # wire order of the colour bytes; "GRBW" etc. with pixel_bytes = 4
    "pixel_bytes": 3,
    "colour": [255, 90, 15],    # warm white (bench-approved); a 4th value drives the W die of an RGBW strip
    "max_brightness": 0.235,     # 60/255
    "max_ma": 900,
    "stage_levels": [1.0, 1.0, 1.0, 1.0, 0.75, 0.50, 0.28, 0.10, 0.0],
    "glide_s": 8.0,
    "final_glide_s": 12.0,
    "reset_glide_s": 6.0,
    "gamma": 2.2,
    "fps": 50,
    "gpio": 18,                 # PWM data pin (pin 12)
    "port": 7745,               # localhost UDP port the service listens on
    "heartbeat_s": 5.0,         # the client sends at most this often when nothing changes
    "heartbeat_timeout_s": 15.0,
}

MA_PER_CHANNEL = 20.0   # estimated mA for one colour channel at 255
MA_PER_LED_IDLE = 1.0


def settings(cfg):
    """The [leds] section of a full config, over the defaults above."""
    s = dict(DEFAULTS)
    s.update((cfg or {}).get("leds", {}))
    return s


def ease(t):
    """Ease-in-out from 0 to 1 (a half cosine)."""
    t = min(1.0, max(0.0, t))
    return 0.5 - 0.5 * math.cos(math.pi * t)


def estimate_ma(pixels):
    """Estimated strip current for one frame: 20 mA per channel at full, plus 1 mA per LED."""
    return sum(sum(p) for p in pixels) * MA_PER_CHANNEL / 255 + MA_PER_LED_IDLE * len(pixels)


class Strip:
    """Turns a perceived level into one frame of pixel values: gamma, caps, dithering."""

    def __init__(self, s, rng=None):
        self.count = int(s["count"])
        self.colour = [min(255, max(0, int(c))) for c in s["colour"]][:max(3, int(s["pixel_bytes"]))]
        self.gamma = float(s["gamma"])
        self.rng = rng or random.Random()
        # the two hard limits: brightness cap, then the current ceiling at full level
        cap = min(1.0, max(0.0, float(s["max_brightness"])))
        full_ma = self.count * sum(self.colour) * cap * MA_PER_CHANNEL / 255
        budget = float(s["max_ma"]) - MA_PER_LED_IDLE * self.count - 1.0  # 1 mA for rounding
        if full_ma > 0 and full_ma > budget:
            cap *= max(0.0, budget) / full_ma
        self.cap = cap

    def channel_values(self, level):
        """Target value per channel (float, 0..255) for a perceived level 0..1."""
        lin = min(1.0, max(0.0, level)) ** self.gamma * self.cap
        return [c * lin for c in self.colour]

    def frame(self, level):
        """One frame: each channel's total across the strip is the rounded exact total,
        with the leftover +1 counts on LEDs picked at random this frame."""
        n = self.count
        order = list(range(n))
        self.rng.shuffle(order)
        lit = [[0] * len(self.colour) for _ in range(n)]
        for ch, v in enumerate(self.channel_values(level)):
            total = int(round(v * n))
            base, extra = divmod(total, n)
            for rank, i in enumerate(order):
                lit[i][ch] = base + (1 if rank < extra else 0)
        return [tuple(p) for p in lit]


class Leds:
    """The service's state: target, glide and heartbeat. Pure logic with an injected clock."""

    def __init__(self, s, now):
        self.s = s
        self.strip = Strip(s)
        self.current = 0.0
        self.last_msg = None            # no booth heard yet: idle
        self.g_from = self.g_to = 0.0   # dark at power-on...
        self.g_t0, self.g_dur = now, 0.0
        self._start(now, 1.0, float(s["reset_glide_s"]))   # ...then glide up to idle max

    def _start(self, now, target, ramp_s):
        """Begin a glide from wherever the light is now: it never jumps."""
        self.g_from = self.level(now)
        self.g_to = min(1.0, max(0.0, target))
        self.g_t0 = now
        self.g_dur = max(0.0, ramp_s)

    def level(self, now):
        """Perceived level at time `now` on the current glide."""
        if self.g_dur <= 0:
            return self.g_to
        return self.g_from + (self.g_to - self.g_from) * ease((now - self.g_t0) / self.g_dur)

    def handle(self, msg, now):
        """A message from the booth. A repeated target only refreshes the heartbeat,
        so a heartbeat that carries the current level never restarts a glide."""
        self.last_msg = now
        if "level" in msg:
            target = min(1.0, max(0.0, float(msg["level"])))
            if abs(target - self.g_to) > 1e-6:
                log.info("level %.2f over %.1fs", target, float(msg.get("ramp_s", 0)))
                self._start(now, target, float(msg.get("ramp_s", 0)))

    def tick(self, now):
        """Advance to `now` and return the frame to show."""
        timeout = float(self.s["heartbeat_timeout_s"])
        if self.last_msg is not None and now - self.last_msg > timeout and self.g_to != 1.0:
            log.warning("no heartbeat for %.0fs: back to idle", timeout)
            self._start(now, 1.0, float(self.s["reset_glide_s"]))
        self.current = self.level(now)
        return self.strip.frame(self.current)


# ---------- drivers: show(pixels) and close() ----------

class NullDriver:
    """Logs level changes only. For tests and laptops."""

    def __init__(self, s):
        self.last = None
        self.frames = 0

    def show(self, pixels):
        self.frames += 1
        self.last = pixels
        ma = round(estimate_ma(pixels) / 10) * 10
        if ma != getattr(self, "_ma", None):
            self._ma = ma
            log.debug("null strip: ~%d mA", ma)

    def close(self):
        pass


class PwmDriver:
    """rpi_ws281x on GPIO18 (PWM, DMA). Needs root for /dev/mem."""

    def __init__(self, s):
        import rpi_ws281x as ws   # imported here: only the Pi has it
        kind = ("SK6812_STRIP_" if int(s["pixel_bytes"]) == 4 else "WS2811_STRIP_") + s["order"].upper()
        self.ws = ws
        self.strip = ws.PixelStrip(int(s["count"]), int(s["gpio"]), 800000, 10, False, 255, 0,
                                   getattr(ws, kind))
        self.strip.begin()

    def show(self, pixels):
        for i, p in enumerate(pixels):
            self.strip.setPixelColor(i, self.ws.Color(*p))
        self.strip.show()

    def close(self):
        self.show([(0,) * 4] * self.strip.numPixels())


class SpiDriver:
    """WS2812 timing made from SPI on GPIO10 (MOSI): each data bit is sent as three SPI
    bits at 2.4 MHz, 110 for a one and 100 for a zero. Needs only the spi group."""

    def __init__(self, s):
        import spidev            # python3-spidev
        self.order = s["order"].upper()
        self.count = int(s["count"])
        self.spi = spidev.SpiDev()
        self.spi.open(0, 0)
        self.spi.max_speed_hz = 2400000
        self.spi.mode = 0

    def encode(self, pixels):
        bits = 0
        nbits = 0
        for p in pixels:
            rgbw = dict(zip("RGBW", list(p) + [0]))
            for letter in self.order:
                for b in range(7, -1, -1):
                    bits = (bits << 3) | (0b110 if (rgbw[letter] >> b) & 1 else 0b100)
                    nbits += 3
        out = bits.to_bytes(nbits // 8, "big")
        return b"\x00" + out + b"\x00" * 32    # leading low, then >80 us low to latch

    def show(self, pixels):
        self.spi.writebytes2(self.encode(pixels))

    def close(self):
        self.show([(0, 0, 0, 0)] * self.count)
        self.spi.close()


def make_driver(s):
    kind = s["driver"]
    if kind == "pwm":
        return PwmDriver(s)
    if kind == "spi":
        return SpiDriver(s)
    return NullDriver(s)


# ---------- the service ----------

def serve(s, driver, clock=time.monotonic, stop=lambda: False):
    """Listen for booth messages and draw frames until `stop()` is true."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", int(s["port"])))
    leds = Leds(s, clock())
    period = 1.0 / float(s["fps"])
    next_frame = clock()
    log.info("leds: %s driver, %d LEDs, cap %.2f, udp %d", s["driver"], leds.strip.count,
             leds.strip.cap, int(s["port"]))
    try:
        while not stop():
            sock.settimeout(max(0.0, next_frame - clock()))
            try:
                data, _ = sock.recvfrom(512)
                leds.handle(json.loads(data), clock())
            except (socket.timeout, BlockingIOError):
                pass
            except (ValueError, TypeError, AttributeError) as e:
                log.warning("bad message: %s", e)
            if clock() >= next_frame:
                driver.show(leds.tick(clock()))
                next_frame += period
                if next_frame < clock():        # fell behind: do not try to catch up
                    next_frame = clock() + period
    finally:
        sock.close()
        driver.close()


class LedClient:
    """What the booth engine uses. Never raises; if the service is missing, logs once."""

    def __init__(self, cfg):
        self.s = settings(cfg)
        self.enabled = bool(self.s["enabled"])
        self.addr = ("127.0.0.1", int(self.s["port"]))
        self.target = 1.0
        self.ramp_s = 0.0
        self.last_send = 0.0
        self._warned = False
        self.sock = None
        if self.enabled:
            try:
                self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.sock.setblocking(False)
            except OSError as e:
                self._warn(e)

    def _warn(self, e):
        if not self._warned:
            self._warned = True
            log.warning("led service unreachable (%s); carrying on without the light", e)

    def _send(self):
        self.last_send = time.monotonic()
        if self.sock is None:
            return
        try:
            self.sock.sendto(json.dumps({"level": self.target, "ramp_s": self.ramp_s}).encode(),
                             self.addr)
        except OSError as e:
            self._warn(e)

    def level(self, value, glide_s):
        """Glide to `value` (0..1 of max brightness) over `glide_s` seconds."""
        self.target = min(1.0, max(0.0, float(value)))
        self.ramp_s = max(0.0, float(glide_s))
        self._send()

    def idle(self):
        self.level(1.0, self.s["reset_glide_s"])

    def heartbeat(self):
        """Call as often as you like; sends (the current target again) every heartbeat_s."""
        if time.monotonic() - self.last_send >= float(self.s["heartbeat_s"]):
            self._send()

    def close(self):
        if self.sock is not None:
            self.sock.close()


def main(argv=None):
    p = argparse.ArgumentParser(description="Speak to Listen LED service")
    p.add_argument("--config", help="config.toml")
    p.add_argument("--mock", action="store_true", help="null driver (no hardware)")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(name)s %(levelname)s %(message)s")
    from .config import load
    s = settings(load(a.config))
    if a.mock or not s["enabled"]:
        s["driver"] = "null"
    try:
        driver = make_driver(s)
    except Exception as e:   # no library, no permission: fail visibly; systemd retries
        log.error("led driver %r failed: %s", s["driver"], e)
        raise SystemExit(1)
    import signal
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    try:
        serve(s, driver, stop=lambda: bool(stopping))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
