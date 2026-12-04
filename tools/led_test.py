"""Identify the LED strip (brief section 7.2). Run on the Pi:

    sudo systemctl stop s2l-leds
    cd ~/speak2listen && sudo python3 tools/led_test.py [--order GRB] [--count 30] [--pixel-bytes 3]
    sudo systemctl start s2l-leds

Steps (Enter moves on): all off; LED 0 red; green; blue; a white dot walking the strip;
a slow fade of the whole strip from 0 to the brightness cap and back.
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from s2l import leds  # noqa: E402
from s2l.config import load  # noqa: E402


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", default=os.path.expanduser("~ctxt/speak2listen-data/config.toml"))
    p.add_argument("--driver", help="pwm | spi | null")
    p.add_argument("--order", help="colour order, e.g. GRB or RGB")
    p.add_argument("--count", type=int)
    p.add_argument("--pixel-bytes", type=int)
    a = p.parse_args()
    s = leds.settings(load(a.config))
    for key, val in (("driver", a.driver), ("order", a.order), ("count", a.count),
                     ("pixel_bytes", a.pixel_bytes)):
        if val is not None:
            s[key] = val
    n, cap = s["count"], float(s["max_brightness"])
    top = int(255 * cap)
    drv = leds.make_driver(s)
    off = [(0, 0, 0)] * n

    def step(text, pixels):
        drv.show(pixels)
        input(f"{text}  [Enter]")

    print(f"{s['driver']} driver, {n} LEDs, order {s['order']}, {s['pixel_bytes']} bytes, cap {cap:.2f}")
    try:
        step("All off. Anything lit now = not addressable, or data not reaching it.", off)
        for name, rgb in (("RED", (top, 0, 0)), ("GREEN", (0, top, 0)), ("BLUE", (0, 0, top))):
            step(f"LED 0 only, {name}. Note the colour you actually see.", [rgb] + off[1:])
        print("A white dot walks the strip (count the LEDs, watch for stray neighbours).")
        dot = top // 2   # half the cap: one LED, white
        for i in range(n):
            drv.show(off[:i] + [(dot, dot, dot)] + off[i + 1:])
            time.sleep(0.25)
        step("Dot walked.", off)
        print("Slow fade of the whole strip to the cap and back (about 10 s).")
        strip = leds.Strip(s)
        for k in range(501):
            drv.show(strip.frame(leds.ease(1 - abs(k - 250) / 250)))
            time.sleep(0.02)
        drv.show(off)
        print("Results: R,G,B in order + clean dot = GRB, done. Red/green swapped = order \"RGB\".\n"
              "Colours drift along the strip = RGBW, set pixel_bytes = 4. Nothing = power, DIN end,\n"
              "common ground, then the 3.3 V data level (level shifter). See brief 7.2.")
    finally:
        drv.close()


if __name__ == "__main__":
    main()
