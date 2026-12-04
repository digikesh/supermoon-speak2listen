#!/bin/bash
# One-command install on the Pi. Run from the deployed app dir:
#   cd ~/speak2listen && sudo ./scripts/install.sh            (boots to console)
#   sudo ./scripts/install.sh --keep-desktop                   (leave the desktop on)
set -euo pipefail

APP_USER="${APP_USER:-ctxt}"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DATA_DIR="$APP_HOME/speak2listen-data"
KEEP_DESKTOP=0
[ "${1:-}" = "--keep-desktop" ] && KEEP_DESKTOP=1

[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }
[ "$APP_DIR" = "$APP_HOME/speak2listen" ] || echo "note: app is at $APP_DIR (service expects $APP_HOME/speak2listen)"

echo "== packages"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq sox ffmpeg alsa-utils espeak-ng python3-gpiozero python3-lgpio python3-numpy >/dev/null
# the Silero speech check (s2l/speech.py). PyPI's onnxruntime, NOT Debian's
# python3-onnxruntime: Debian's build dies with "Illegal instruction" on the Pi 4 CPU
sudo -u "$APP_USER" pip3 install --user --break-system-packages --no-warn-script-location -q onnxruntime

echo "== groups"
usermod -aG gpio,audio "$APP_USER"

echo "== data dir + config"
sudo -u "$APP_USER" mkdir -p "$DATA_DIR"
if [ ! -f "$DATA_DIR/config.toml" ]; then
    sudo -u "$APP_USER" cp "$APP_DIR/config.toml" "$DATA_DIR/config.toml"
    echo "   config: $DATA_DIR/config.toml (edit this one; deploys never overwrite it)"
else
    echo "   config kept: $DATA_DIR/config.toml"
fi

echo "== assets (tones, void bed, greeting)"
sudo -u "$APP_USER" env PYTHONPATH="$APP_DIR" python3 -m s2l --config "$DATA_DIR/config.toml" --build-assets

echo "== tests"
sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -q" || {
    echo "tests failed: not enabling the service"; exit 1; }

echo "== audio: keep PipeWire off the USB card (the service talks to ALSA directly)"
systemctl --global mask pipewire.socket pipewire-pulse.socket pipewire.service \
    pipewire-pulse.service wireplumber.service >/dev/null 2>&1 || true

echo "== journald cap (SD card)"
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=200M\n' > /etc/systemd/journald.conf.d/speak2listen.conf
systemctl restart systemd-journald

echo "== admin commands"
ln -sf "$APP_DIR/scripts/s2l-admin" /usr/local/bin/s2l-admin
ln -sf "$APP_DIR/scripts/s2l-levels.sh" /usr/local/bin/s2l-levels
ln -sf "$APP_DIR/scripts/s2l-try.sh" /usr/local/bin/s2l-try

echo "== service"
sed "s#/home/ctxt#$APP_HOME#g; s#User=ctxt#User=$APP_USER#" \
    "$APP_DIR/systemd/speak2listen.service" > /etc/systemd/system/speak2listen.service
systemctl daemon-reload
systemctl enable speak2listen.service
systemctl restart speak2listen.service

if [ "$KEEP_DESKTOP" -eq 0 ]; then
    echo "== boot to console (undo: sudo systemctl set-default graphical.target)"
    systemctl set-default multi-user.target
fi

echo
echo "done. logs: journalctl -u speak2listen -f"
echo "next: plug in the USB audio adapter, run 's2l-levels' to set mic/speaker levels."
