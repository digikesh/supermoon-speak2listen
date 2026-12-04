"""LED service logic: glides, caps, dithering, heartbeat, and the client over UDP."""
import socket
import threading
import time
import unittest

from s2l import leds


def cfg(**over):
    s = dict(leds.DEFAULTS)
    s.update(driver="null", **over)
    return s


def mean(frame, ch):
    return sum(p[ch] for p in frame) / len(frame)


class TestGlide(unittest.TestCase):
    def run_glide(self, s, start, target, ramp):
        fps = s["fps"]
        L = leds.Leds(s, 0.0)
        L._start(0.0, start, 0.0)          # sit at the start level
        L.handle({"level": target, "ramp_s": ramp}, 1.0)
        return [L.tick(1.0 + i / fps) for i in range(int(ramp * fps) + 2)]

    def check_smooth(self, frames, falling):
        for ch in range(3):
            means = [mean(f, ch) for f in frames]
            for a, b in zip(means, means[1:]):
                step = a - b if falling else b - a
                self.assertGreaterEqual(step, -1e-9, "glide not monotonic")
                self.assertLessEqual(abs(b - a), 1.0, "step larger than one count per frame")

    def test_every_stage_glide_is_smooth(self):
        s = cfg()
        levels = [1.0] + s["stage_levels"]
        for a, b in zip(levels, levels[1:]):
            ramp = s["final_glide_s"] if b == 0 else s["glide_s"]
            if a != b:
                self.check_smooth(self.run_glide(s, a, b, ramp), falling=True)
        self.check_smooth(self.run_glide(s, 0.0, 1.0, s["reset_glide_s"]), falling=False)

    def test_new_target_mid_glide_never_jumps(self):
        s = cfg()
        L = leds.Leds(s, 0.0)
        L.handle({"level": 1.0, "ramp_s": 0}, 0.0)
        L.handle({"level": 0.0, "ramp_s": 8}, 1.0)
        before = L.level(5.0)
        L.handle({"level": 1.0, "ramp_s": 8}, 5.0)
        self.assertAlmostEqual(L.level(5.0), before)
        self.assertAlmostEqual(L.level(13.0), 1.0)

    def test_repeated_target_does_not_restart(self):
        L = leds.Leds(cfg(), 0.0)
        L.handle({"level": 0.5, "ramp_s": 8}, 1.0)
        L.handle({"level": 0.5, "ramp_s": 8}, 5.0)    # heartbeat carrying the same target
        self.assertAlmostEqual(L.level(9.0), 0.5)


class TestCaps(unittest.TestCase):
    def test_current_never_exceeds_max_ma(self):
        for max_ma, bright, colour in [(900, 0.4, [255, 147, 41]), (300, 1.0, [255, 255, 255]),
                                        (900, 1.0, [255, 255, 255]), (60, 1.0, [255, 0, 0])]:
            s = cfg(max_ma=max_ma, max_brightness=bright, colour=colour)
            strip = leds.Strip(s)
            for i in range(101):
                self.assertLessEqual(leds.estimate_ma(strip.frame(i / 100)), max_ma)

    def test_brightness_cap(self):
        strip = leds.Strip(cfg(max_brightness=0.4))
        self.assertLessEqual(max(max(p) for p in strip.frame(1.0)), round(255 * 0.4) + 1)
        self.assertEqual(max(max(p) for p in strip.frame(0.0)), 0)

    def test_dither_averages_to_target(self):
        strip = leds.Strip(cfg())
        n = strip.count
        for level in (0.03, 0.1, 0.28, 0.5, 0.75, 1.0):
            want = strip.channel_values(level)
            frames = [strip.frame(level) for _ in range(200)]
            for ch in range(3):
                self.assertLessEqual(abs(mean(frames[0], ch) - want[ch]), 0.5 / n + 1e-9)
                # over time every LED, not just the strip, sits at the target
                led0 = sum(f[0][ch] for f in frames) / len(frames)
                self.assertLess(abs(led0 - want[ch]), 0.25)
            for f in frames[:5]:     # LEDs differ by at most one count
                for ch in range(3):
                    vals = [p[ch] for p in f]
                    self.assertLessEqual(max(vals) - min(vals), 1)


class TestHeartbeat(unittest.TestCase):
    def test_loss_returns_to_idle(self):
        s = cfg()
        L = leds.Leds(s, 0.0)
        L.handle({"level": 0.0, "ramp_s": 0}, 10.0)
        for t in range(11, 25):
            L.tick(float(t))
            L.handle({"level": 0.0, "ramp_s": 0}, float(t))  # heartbeats keep it dark
        self.assertEqual(L.current, 0.0)
        t = 24 + s["heartbeat_timeout_s"] + 0.1
        L.tick(t)
        L.tick(t + s["reset_glide_s"])
        self.assertAlmostEqual(L.current, 1.0)

    def test_starts_at_idle(self):
        s = cfg()
        L = leds.Leds(s, 0.0)
        L.tick(s["reset_glide_s"])
        self.assertAlmostEqual(L.current, 1.0)


class TestSpiEncode(unittest.TestCase):
    def test_bits(self):
        d = leds.SpiDriver.__new__(leds.SpiDriver)
        d.order = "GRB"
        out = d.encode([(0xFF, 0x00, 0x80)])
        body = int.from_bytes(out[1:1 + 9], "big")
        bits = format(body, "072b")
        g, r, b = bits[:24], bits[24:48], bits[48:]
        self.assertEqual(g, "100" * 8)
        self.assertEqual(r, "110" * 8)
        self.assertEqual(b, "110" + "100" * 7)


class TestClient(unittest.TestCase):
    def test_absent_service_is_quiet(self):
        c = leds.LedClient({"leds": {"port": 1}})
        c.level(0.5, 8.0)
        c.idle()
        c.heartbeat()
        c.close()

    def test_disabled(self):
        c = leds.LedClient({"leds": {"enabled": False}})
        c.level(0.5, 8.0)
        c.heartbeat()

    def test_end_to_end(self):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        s = cfg(port=port, reset_glide_s=0.2)
        drv = leds.NullDriver(s)
        stop = []
        th = threading.Thread(target=leds.serve, args=(s, drv), kwargs={"stop": lambda: bool(stop)})
        th.start()
        try:
            time.sleep(0.1)
            c = leds.LedClient({"leds": {"port": port, "reset_glide_s": 0.2}})
            c.level(0.0, 0.1)
            time.sleep(0.4)
            self.assertEqual(max(max(p) for p in drv.last), 0)
            c.idle()
            time.sleep(0.5)
            self.assertGreater(min(min(p[:2]) for p in drv.last), 0)
            c.close()
        finally:
            stop.append(1)
            th.join(2)
        self.assertGreater(drv.frames, 20)
        self.assertFalse(th.is_alive())


if __name__ == "__main__":
    unittest.main()
