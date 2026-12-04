#!/bin/bash
# Try the whole call without the hook switch or a mic: the keyboard is the hook and a
# synthesised voice stands in for the visitor. Audio goes to the Pi's 3.5 mm jack
# (output only) unless a USB card is given. Uses its own data dir, never the real pool.
#   s2l-try                 (keys: u + Enter = pick up, t = send, h = hang up, q = quit)
#   s2l-try --reset         (rebuild the test voices and seed)
set -euo pipefail
APP="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
TD="$HOME/s2l-try-data"
DEV="${S2L_TRY_DEVICE:-plughw:CARD=Headphones,DEV=0}"
[ "${1:-}" = "--reset" ] && rm -rf "$TD"

if [ ! -f "$TD/config.toml" ]; then
    mkdir -p "$TD"
    sed -e "s#^data_dir = .*#data_dir = \"$TD/data\"#" \
        -e 's#^wait_min_s = .*#wait_min_s = 3.0#' -e 's#^wait_max_s = .*#wait_max_s = 4.0#' \
        -e 's#^fresh_exclude_s = .*#fresh_exclude_s = 0#' -e 's#^recent_exclude = .*#recent_exclude = 0#' \
        "$APP/config.toml" > "$TD/config.toml"
    # the "visitor" (stands in for the mic) and one stranger in the void
    espeak-ng -v en-us -s 145 -w "$TD/_v.wav" \
        "Hey. It's me. I know it has been a while. I keep meaning to call you, and I never do. So, this is me, calling."
    sox "$TD/_v.wav" -r 48000 -c 1 -b 16 "$TD/visitor.wav" pad 0.6 0.8
    espeak-ng -v en-gb+f3 -s 135 -w "$TD/_s.wav" \
        "Mum. I'm sorry I didn't pick up last week. I miss you. I'll come home soon, I promise."
    sox "$TD/_s.wav" -r 48000 -c 1 -b 16 "$TD/stranger.wav" pad 0.4 0.6
    PYTHONPATH="$APP" python3 -m s2l --config "$TD/config.toml" --build-assets >/dev/null
    cp "$HOME/speak2listen-data/assets/greeting.wav" "$TD/data/assets/" 2>/dev/null || true
    "$APP/scripts/s2l-admin" --config "$TD/config.toml" seed add "$TD/stranger.wav"
    rm -f "$TD/_v.wav" "$TD/_s.wav"
fi

amixer -c "${DEV#*CARD=}" sset PCM 85% >/dev/null 2>&1 || amixer -c Headphones sset PCM 85% >/dev/null 2>&1 || true
cat <<EOF

  Speak to Listen - try-out (no switch, no mic)
  Output: $DEV
  Type a key then Enter:
    u  pick up      -> greeting, then "speak now" tone
    t  send (tap)   -> pips, the void, then a stranger (50%) or your echo
    h  hang up      (hold is simulated; takes 1.2 s like the real switch)
    q  quit
  The "visitor" speaking is a synthesised voice standing in for the mic.

EOF
exec env PYTHONPATH="$APP" python3 -m s2l --config "$TD/config.toml" --mock --play \
    --playback-device "$DEV" --mic-file "$TD/visitor.wav"
