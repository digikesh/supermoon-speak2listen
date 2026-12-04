# the fake "speech" in tests is a tone, which the real speech model rightly rejects:
# tests run on the level check only, except tests/test_speech.py
import os

os.environ.setdefault("S2L_SPEECH", "off")

# most call-flow tests were written for a first note that starts by itself after the
# intro; tests/test_first_press.py covers first_needs_press = true (the booth default)
from s2l import config as _config  # noqa: E402

_config.DEFAULTS["void"]["first_needs_press"] = False
_config.DEFAULTS["void"]["voices_after_s"] = 0.0   # tests/test_wait_voices.py covers the voices
_config.DEFAULTS["hook"]["reset_ms"] = 0   # old 1.2 s hang-up; tests/test_hold_reset.py covers 5 s
