#!/bin/bash
# Set and check handset levels on the USB audio adapter.
#   s2l-levels          open alsamixer on the USB card, then save levels (persist across reboot)
#   s2l-levels test     record 5 s, show voice levels, play the processed result back
#   s2l-levels calibrate  record 6 s of ROOM SILENCE (nobody talking, handset where it lives)
#                         -> noise profile for the light noise reduction. Redo on site.
set -euo pipefail
APP="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
CARD="$(awk '$3=="USB-Audio"{gsub(/[\[\]]/,"",$2); print $2; exit}' /proc/asound/cards 2>/dev/null || true)"
[ -n "$CARD" ] || { echo "no USB audio card found (is the adapter plugged in?)"; exit 1; }
DEV="plughw:CARD=$CARD,DEV=0"

if [ "${1:-}" = "calibrate" ]; then
    sudo systemctl stop speak2listen 2>/dev/null || true
    trap 'sudo systemctl start speak2listen 2>/dev/null || true' EXIT
    T="$(mktemp -d)"
    echo "Keep the room as it will be during the show, and keep QUIET for 6 s..."
    sleep 1
    arecord -q -D "$DEV" -f S16_LE -c 1 -r 48000 -d 6 "$T/room.wav"
    PYTHONPATH="$APP" python3 - "$T/room.wav" "${S2L_CONFIG:-$HOME/speak2listen-data/config.toml}" <<'EOF'
import sys
from s2l import config, vad, process
cfg = config.load(sys.argv[2])
a = vad.analyze(sys.argv[1], start_s=0.3)
print(f"room tone: floor {a['floor_db']:.0f} dBFS, loudest {a['peak_db']:.0f} dBFS")
if a["peak_db"] - a["floor_db"] > 24:  # a voice or a bang, not steady room tone
    print("  -> something loud was in there (talking?). Profile NOT saved: run again in silence.")
    sys.exit(1)
print(f"saved {process.make_noise_profile(sys.argv[1], cfg)}")
EOF
    rm -rf "$T"
    exit 0
fi

if [ "${1:-}" != "test" ]; then
    echo "USB card: $CARD"
    echo "Start points: Mic capture ~70%, Auto Gain Control OFF, Speaker ~60-75%. F4 = capture view."
    read -rp "Enter to open alsamixer (Esc to leave)..." _
    alsamixer -c "$CARD"
    sudo alsactl store
    echo "levels saved."
    exit 0
fi

echo "stopping the booth service during the test..."
sudo systemctl stop speak2listen 2>/dev/null || true
trap 'sudo systemctl start speak2listen 2>/dev/null || true' EXIT
T="$(mktemp -d)"
echo "speak into the handset for 5 s (after the click)..."
arecord -q -D "$DEV" -f S16_LE -c 1 -r 48000 -d 5 "$T/raw.wav"
PYTHONPATH="$APP" python3 - "$T" <<'EOF'
import sys
from pathlib import Path
from s2l import config, vad, process
t = Path(sys.argv[1])
a = vad.analyze(t / "raw.wav")
print(f"raw: voiced {a['voiced_s']:.1f}s  speech {a['voiced_rms_db']:.0f} dBFS  "
      f"peak {a['peak_db']:.0f} dBFS  floor {a['floor_db']:.0f} dBFS  threshold {a['threshold_db']:.0f}")
if a["peak_db"] > -1:
    print("  -> CLIPPING: lower mic capture level")
elif a["voiced_rms_db"] < -42:
    print("  -> quiet: raise mic capture level")
elif a["floor_db"] > -50:
    print("  -> noisy floor: check Auto Gain Control is off, lower capture a little")
else:
    print("  -> level looks fine")
cfg = config.load(None)
p = process.prepare_take(t / "raw.wav", cfg, t)
print("valid message" if p["valid"] else "INVALID (under minimum voiced length)")
p["processed"].rename(t / "processed.wav")
EOF
echo "playing processed take..."
aplay -q -D "$DEV" "$T/processed.wav"
rm -rf "$T"
