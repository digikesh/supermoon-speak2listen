"""Optional white interior light on a MOSFET (GPIO12 / pin 32 by default)."""
import logging

log = logging.getLogger("s2l.light")


class NullLight:
    def set(self, state):
        pass

    def close(self):
        pass


class Light:
    def __init__(self, cfg):
        from gpiozero import PWMLED
        self.cfg = cfg["light"]
        # software PWM via lgpio: run it fast enough not to flicker at low levels
        self.led = PWMLED(self.cfg["gpio"], frequency=400)
        self.set("idle")

    def set(self, state):
        c = self.cfg
        try:
            if state == "wait":
                self.led.blink(on_time=0, off_time=0, fade_in_time=1.5, fade_out_time=1.5)
            else:
                level = {"idle": c["idle"], "offhook": c["offhook"],
                         "recording": c["recording"], "playback": c["playback"]}.get(state)
                if level is not None:
                    self.led.value = level
        except Exception as e:  # a light must never take the phone down
            log.warning("light: %s", e)

    def close(self):
        try:
            self.led.close()
        except Exception:
            pass


def make_light(cfg, mock=False):
    if mock or not cfg["light"]["enabled"]:
        return NullLight()
    try:
        return Light(cfg)
    except Exception as e:
        log.warning("light disabled: %s", e)
        return NullLight()
