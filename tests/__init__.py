# The fake "speech" in tests is a tone, which the real speech model rightly rejects:
# tests run on the level check only, except where a test turns the model back on.
import os

os.environ.setdefault("S2L_SPEECH", "off")
