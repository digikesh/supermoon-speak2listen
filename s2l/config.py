"""Config loading: TOML file merged over built-in defaults (config.toml explains each value;
the v3 brief, section 11.5, is where they come from). load(None) gives the defaults alone."""
import copy
import os
import tomllib
from pathlib import Path

DEFAULTS = {
    "paths": {"data_dir": "~/speak2listen-data"},
    "hook": {"gpio": 17, "debounce_ms": 20, "pickup_ms": 80, "min_tap_ms": 40,
             "hangup_ms": 1200, "reset_ms": 10000, "reset_max_ms": 120000,
             "reset_needs_silence": True, "close_db": -38.0, "close_min_s": 0.3,
             "offhook_at_start": "call", "tap_confirm_ms": 350, "hangup_settle_ms": 400,
             "poll_ms": 5, "spam_presses": 4, "tap_quiet_ms": 800,
             "thock_min_gap_ms": 60, "thock_max_overlap": 3},
    "flow": {"consent": True, "consent_delay_s": 1.5, "pickup_lead_s": 1.5, "intro_skip_after_s": 4.0,
             "repeat_after_s": 20.0, "no_press_timeout_s": 120, "no_speech_timeout_s": 120},
    "listener": {"voice": "session", "voices": ["low", "mid", "high", "small", "blend"],
                 "wait_min_s": 0.6, "wait_max_s": 1.6, "default_safe_s": 1.0,
                 "safe_pct": 90, "safe_margin_s": 0.15, "end_wait_min_s": 0.45,
                 "default_pause_s": 0.6, "fast_lane": True, "output_latency_ms": 80,
                 "pitch_move_st": 2.0, "pitch_low_pct": 26, "pitch_low_ms": 110,
                 "filler_extra_s": 0.6, "warmup_speech_s": 6, "min_run_s": 0.6,
                 "wide_pool_pause_s": 1.0, "oh_loud_z": 1.0, "mirror": 0.33,
                 "smart_turn": False, "min_talk_s": 1.5, "min_spacing_s": 2.0,
                 "silence_nudge_s": 7.0, "first_silence_nudge_s": 8.0, "max_silence_nudges": 2, "nudge_share": 0.3,
                 "stage_gains_db": [0, 0, 0, 0, -4, -8, -13, -22], "stage_dwell_s": 45,
                 "band_hz": [160, 3200], "reverb": 62, "speech_threshold": 0.5},
    "leds": {"enabled": True, "driver": "pwm", "count": 28, "order": "GRB", "pixel_bytes": 3,
             "colour": [255, 90, 15], "max_brightness": 0.235, "max_ma": 900,
             "stage_levels": [1.0, 1.0, 1.0, 1.0, 0.75, 0.50, 0.28, 0.10, 0.0],
             "glide_s": 8.0, "final_glide_s": 12.0, "reset_glide_s": 6.0, "gamma": 2.2},
    "echo": {"enabled": True, "delay_ms": 400, "path_latency_ms": 120, "band_hz": [300, 3000],
             "level_db": -34.0, "max_db": -28.0, "fade_in_s": 30.0, "coupling_db": -99.0,
             "loop_margin_db": 6.0, "from_stage": 3, "stage_db": [-20.0, -11.0],
             "stage_ramp_s": 6.0},
    "murmur": {"enabled": True, "level_db": -40.0, "start_after_echo_s": 10.0,
               "fade_in_s": 30.0, "from_stage": 4, "stage_db": -12.0, "stage_ramp_s": 6.0,
               "voices": 4, "lowpass_hz": 850, "reverb": 85,
               "fragment_min_s": 2.0, "fragment_max_s": 6.0, "fragments_per_session": 4,
               "min_session_speech_s": 20, "min_sessions": 3, "pool_max": 400,
               "recent_share": 0.5, "fresh_exclude_s": 900, "recent_exclude": 3,
               "bed_s": 90, "beds": 4, "check": "whisper", "check_model": "base",
               "check_tries": 4},
    "mix": {"voice_db": -21.9, "listener_db": -28.0, "ambience_db": -40.0,
            "ambience_duck_db": -8.0, "ambience_trim_db": 0.0, "paddle_db": -22.0, "peak_db": -1.0},
    "recording": {"enabled": True, "format": "opus", "min_speech_s": 1.0,
                  "sessions_max_mb": 8192, "min_free_mb": 2048},
    "audio": {"capture_device": "auto", "playback_device": "auto", "record_rate": 48000,
              "store_rate": 24000,
              "out_highpass_hz": 180, "out_lowpass_hz": 0, "out_dip_hz": 1625,
              "out_dip_q": 0.3, "out_dip_db": -8.0, "out_body_hz": 1530, "out_body_q": 1.0,
              "out_body_db": -3.5, "mixer": True, "mixer_buffer": 256, "mixer_lead_ms": 20},
    "sound": {"enabled": True, "paddles": True, "ambience": True, "ambience_s": 180},
    "scape": {"bed_db": -43.0, "drone_db": -47.0, "note_db": -45.0, "growl_db": -44.0,
              "twig_db": -42.0, "crow_db": -45.0, "crackle_db": -47.0, "relay_db": -46.0},
    "status": {"enabled": True, "host": "0.0.0.0", "port": 8080, "controls": False},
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
