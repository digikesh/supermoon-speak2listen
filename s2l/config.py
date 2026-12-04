"""Config loading: TOML file merged over built-in defaults."""
import copy
import os
import tomllib
from pathlib import Path

DEFAULTS = {
    "paths": {"data_dir": "~/speak2listen-data"},
    "hook": {"gpio": 17, "debounce_ms": 20, "pickup_ms": 80, "min_tap_ms": 40,
             "hangup_ms": 1200, "reset_ms": 5000, "offhook_at_start": "call", "tap_confirm_ms": 350, "hangup_settle_ms": 400,
             "poll_ms": 5, "spam_presses": 4, "tap_quiet_ms": 800,
             "min_take_ms": 1000,
             "thock_min_gap_ms": 60, "thock_max_overlap": 3},
    "audio": {"capture_device": "auto", "playback_device": "auto", "record_rate": 48000,
              "store_rate": 24000, "postroll_ms": 250,
              "out_highpass_hz": 180, "out_lowpass_hz": 0, "out_dip_hz": 1625,
              "out_dip_q": 0.3, "out_dip_db": -8.0, "out_body_hz": 1530, "out_body_q": 1.0,
              "out_body_db": -3.5, "mixer": True, "mixer_buffer": 256, "mixer_lead_ms": 20},
    "message": {"min_voiced_s": 1.0, "min_length_s": 0.0, "max_s": 540, "pad_before_s": 0.4, "pad_after_s": 0.7,
                "target_rms_db": -16.0, "peak_ceiling_db": -1.0,
                "highpass_hz": 200, "lowpass_hz": 4000, "noise_reduction": 0.15,
                "level": True, "level_max_gain_db": 24.0, "level_window_s": 1.0,
                "vad_min_db": -66.0,
                "speech_check": True, "speech_threshold": 0.5, "min_speech_s": 0.5, "speech_from_start": True, "max_pause_s": 3.0, "pause_keep_s": 0.75, "comment_max_s": 6.0, "long_min_s": 60.0,
                "end_silence_s": 8.0, "no_voice_s": 30.0},
    "void": {"pickup_lead_s": 3.0, "hold_window_before_s": 3.0, "hold_window_after_s": 5.0,
             "hold_listen_s": 1.0, "hold_release_timeout_s": 12.0, "hold_through_intro": True, "first_needs_press": True, "voices_after_s": 7.0, "hold_needs_talking": False, "reply_probability": 1.0, "wait_min_s": 4.0, "wait_max_s": 8.0,
             "bed_level_db": -18.0, "wait_level_db": -10.0, "idle_park_s": 180,
             "fresh_exclude_s": 900, "recent_exclude": 3,
             "worker_max_wait_s": 90.0, "silence_nudge_s": 15.0, "silence_nudge_db": -55.0,
             "silence_voiced_s": 0.3, "note_wait_s": 15.0, "park_nudge_every_s": 45.0, "long_press_s": 2.0},
    "mix": {"voice_db": -21.9, "cue_db": -28.0, "bed_db": -37.0, "under_db": -41.0,
            "park_db": -43.0, "peak_db": -1.0, "ambience_db": -40.0, "ambience_rec_db": -50.0,
            "ambience_duck_db": -8.0, "paddle_db": -22.0, "echo_db": -24.0, "echo_fade_db": -14.0,
            "message_db": -25.0, "message_max_db": -23.0},
    "scape": {"bed_db": -43.0, "drone_db": -47.0, "note_db": -45.0, "growl_db": -44.0,
              "twig_db": -42.0, "crow_db": -45.0, "murmur_db": -48.0, "crackle_db": -47.0,
              "relay_db": -46.0},
    # the stranger's note as a party line (AHG soundscape): phrases from other notes join in
    "party": {"on": True, "others": 2, "size_weights": [2, 5, 3], "shape_weights": [3, 4, 2],
              "offset_min_s": 0.3, "offset_max_s": 1.6, "gain_db": -1.4, "interject": 0.2,
              "far_lowpass_hz": 2800},
    "voice": {"highpass_hz": 140, "lowpass_hz": 5500, "glue": True, "shimmer": 0.25,
              "reverb": 38, "echo_reverb": 65, "reverb_damping": 60, "room": 70,
              "reverb_predelay_ms": 28, "reverb_wet_db": -7.0, "tail_s": 1.2},
    "sound": {"enabled": True, "cues": True, "variant": "keeper", "overrides": {},
              "tones": "drone", "paddles": True, "ambience": True, "ambience_s": 180},
    "storage": {"min_free_mb": 2048, "max_messages": 5000, "raw_max_mb": 4096,
                "message_format": "ogg", "raw_format": "opus", "keep_raw": True},
    "status": {"enabled": True, "host": "0.0.0.0", "port": 8080},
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
