"""Config loading: TOML file merged over built-in defaults."""
import copy
import os
import tomllib
from pathlib import Path

DEFAULTS = {
    "paths": {"data_dir": "~/speak2listen-data"},
    "hook": {"gpio": 17, "debounce_ms": 20, "pickup_ms": 80, "min_tap_ms": 40,
             "hangup_ms": 1200, "tap_confirm_ms": 350, "poll_ms": 5},
    "audio": {"capture_device": "auto", "playback_device": "auto", "record_rate": 48000,
              "store_rate": 24000, "postroll_ms": 250},
    "message": {"min_voiced_s": 1.0, "max_s": 60, "pad_before_s": 0.4, "pad_after_s": 0.7,
                "target_rms_db": -20.0, "peak_ceiling_db": -1.0},
    "void": {"reply_probability": 0.5, "wait_min_s": 4.0, "wait_max_s": 8.0,
             "bed_level_db": -18.0, "wait_level_db": -10.0, "idle_park_s": 180,
             "fresh_exclude_s": 900, "recent_exclude": 3},
    "storage": {"min_free_mb": 2048, "max_messages": 5000, "raw_max_mb": 4096},
    "light": {"enabled": False, "gpio": 12, "idle": 0.25, "offhook": 0.6, "recording": 1.0,
              "playback": 0.8, "wait_low": 0.2, "wait_high": 0.6},
}


def load(path=None):
    cfg = copy.deepcopy(DEFAULTS)
    if path and Path(path).exists():
        with open(path, "rb") as f:
            user = tomllib.load(f)
        for section, values in user.items():
            if isinstance(values, dict):
                cfg.setdefault(section, {}).update(values)
    cfg["paths"]["data_dir"] = os.path.expanduser(cfg["paths"]["data_dir"])
    return cfg
