#!/bin/bash
# Set and check handset levels on the USB audio adapter.
#   s2l-levels             open alsamixer on the USB card, then save levels (persist across reboot)
#   s2l-levels test        record 5 s of speech, show levels, play it back
#   s2l-levels close-test  10 s speaking quietly into the handset, then 30 s with the handset
#                          on the pedal and people talking nearby -> suggests [hook] close_db
#   s2l-levels echo-test   plays a noise burst in the earpiece and measures how much of it the
#                          mic picks up -> [echo] coupling_db. Run it in the worst positions
#                          (at the ear, face down on the shelf, earpiece against the mouthpiece)
#                          and keep the worst (highest) value.
set -euo pipefail
APP="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
CARD="$(awk '$3=="USB-Audio"{gsub(/[\[\]]/,"",$2); print $2; exit}' /proc/asound/cards 2>/dev/null || true)"
[ -n "$CARD" ] || { echo "no USB audio card found (is the adapter plugged in?)"; exit 1; }
DEV="plughw:CARD=$CARD,DEV=0"
MODE="${1:-}"

if [ -z "$MODE" ]; then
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
T="$(mktemp -d)"
trap 'rm -rf "$T"; sudo systemctl start speak2listen 2>/dev/null || true' EXIT

# Shared helper: voice-band level (300-3400 Hz) of a wav, per 32 ms chunk.
levels() {
PYTHONPATH="$APP" python3 - "$@" <<'EOF'
import sys, wave
import numpy as np
from s2l.speech import band_db
def load(p):
    with wave.open(p) as w:
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768
        rate = w.getframerate()
    return x[::rate // 16000] if rate % 16000 == 0 else x, min(rate, 16000)
mode, *files = sys.argv[1:]
def chunks(p, skip_s=0.3):
    x, _ = load(p)
    x = x[int(skip_s * 16000):]
    return np.array([band_db(x[i:i + 512]) for i in range(0, len(x) - 512, 512)])
if mode == "test":
    c = chunks(files[0]); x, _ = load(files[0])
    peak = 20 * np.log10(max(np.abs(x).max(), 1e-9))
    voiced = c[c > np.percentile(c, 20) + 10]
    speech = np.median(voiced) if len(voiced) else -99
    print(f"speech {speech:.0f} dB  floor {np.percentile(c, 10):.0f} dB  peak {peak:.0f} dBFS")
    print("  -> CLIPPING: lower mic capture" if peak > -1 else
          "  -> quiet: raise mic capture" if speech < -42 else "  -> level looks fine")
elif mode == "close":
    near, room = chunks(files[0]), chunks(files[1])
    a = np.percentile(near[near > np.percentile(near, 30)], 25)  # quiet speech at the handset
    b = np.percentile(room, 95)                                    # loud room, handset resting
    print(f"quiet speech at the handset: {a:.1f} dB   loud room, handset on pedal: {b:.1f} dB")
    if a - b < 3:
        print("  -> they overlap: turn the mic capture down and run again")
    else:
        print(f"  -> set [hook] close_db = {(a + b) / 2:.1f}  in ~/speak2listen-data/config.toml")
elif mode == "echo":
    played_db = float(files[1])
    c = chunks(files[0], skip_s=0.5)
    heard = np.percentile(c, 90)
    print(f"burst played at {played_db:.0f} dBFS, mic heard {heard:.1f} dB")
    print(f"  -> coupling for this position: {heard - played_db:.1f} dB")
    print("     keep the worst (highest) of all positions as [echo] coupling_db")
EOF
}

case "$MODE" in
test)
    echo "speak into the handset for 5 s (after the click)..."
    arecord -q -D "$DEV" -f S16_LE -c 1 -r 48000 -d 5 "$T/raw.wav"
    levels test "$T/raw.wav"
    echo "playing it back..."
    aplay -q -D "$DEV" "$T/raw.wav"
    ;;
close-test)
    echo "1/2: hold the handset as a visitor would and speak QUIETLY for 10 s (after the click)..."
    arecord -q -D "$DEV" -f S16_LE -c 1 -r 48000 -d 10 "$T/near.wav"
    read -rp "2/2: rest the handset on the pedal, have people talk loudly nearby, then Enter..." _
    arecord -q -D "$DEV" -f S16_LE -c 1 -r 48000 -d 30 "$T/room.wav"
    levels close "$T/near.wav" "$T/room.wav"
    ;;
echo-test)
    PLAYED_DB=-20
    sox -n -r 48000 -c 1 -b 16 "$T/burst.wav" synth 4 pinknoise sinc 300-3000 norm $PLAYED_DB fade 0.05 4 0.05
    read -rp "put the handset in the position to test, then Enter (a 4 s hiss plays)..." _
    arecord -q -D "$DEV" -f S16_LE -c 1 -r 48000 -d 5 "$T/mic.wav" &
    sleep 0.3
    aplay -q -D "$DEV" "$T/burst.wav"
    wait
    levels echo "$T/mic.wav" "$PLAYED_DB"
    ;;
*)
    echo "usage: s2l-levels [test|close-test|echo-test]"; exit 1 ;;
esac
