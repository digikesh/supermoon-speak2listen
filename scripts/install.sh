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
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq sox ffmpeg alsa-utils python3-gpiozero python3-lgpio python3-numpy \
    python3-dev gcc python3-spidev >/dev/null
# the Silero speech check (s2l/speech.py). PyPI's onnxruntime, NOT Debian's
# python3-onnxruntime: Debian's build dies with "Illegal instruction" on the Pi 4 CPU
sudo -u "$APP_USER" pip3 install --user --break-system-packages --no-warn-script-location -q onnxruntime

echo "== LED strip library (s2l-leds runs as root, so system-wide; builds from source)"
pip3 install --break-system-packages --no-warn-script-location -q rpi_ws281x \
    || echo "   WARNING: rpi_ws281x did not install; the light needs driver = \"spi\" (brief 7.3)"

echo "== optional: faster-whisper + base model (murmur check; the install carries on without it)"
if sudo -u "$APP_USER" pip3 install --user --break-system-packages --no-warn-script-location -q faster-whisper \
   && sudo -u "$APP_USER" timeout 900 python3 -c \
      "from faster_whisper import WhisperModel; WhisperModel('base', device='cpu', compute_type='int8')"; then
    echo "   faster-whisper ready"
else
    echo "   WARNING: faster-whisper not installed; set [murmur] check = \"off\" or retry later"
fi

echo "== groups"
usermod -aG gpio,audio "$APP_USER"
if getent group spi >/dev/null; then usermod -aG spi "$APP_USER"; fi

echo "== data dir + config"
sudo -u "$APP_USER" mkdir -p "$DATA_DIR"
if [ ! -f "$DATA_DIR/config.toml" ]; then
    sudo -u "$APP_USER" cp "$APP_DIR/config.toml" "$DATA_DIR/config.toml"
    echo "   config: $DATA_DIR/config.toml (edit this one; deploys never overwrite it)"
else
    echo "   config kept: $DATA_DIR/config.toml"
fi

echo "== boot config.txt for the LED strip (brief 7.3; takes effect after a reboot)"
BOOTCFG=/boot/firmware/config.txt
[ -f "$BOOTCFG" ] || BOOTCFG=/boot/config.txt
LED_DRIVER="$(sudo -u "$APP_USER" env PYTHONPATH="$APP_DIR" python3 -c \
    "from s2l import leds, config; print(leds.settings(config.load('$DATA_DIR/config.toml'))['driver'])" 2>/dev/null || echo pwm)"
# add a line once; an existing different value of the same key is switched over
set_boot() {
    local line="$1" key="${1%=*}"     # dtparam=audio=off -> dtparam=audio
    if grep -qx "$line" "$BOOTCFG"; then return; fi
    if grep -q "^${key}=" "$BOOTCFG"; then sed -i "s#^${key}=.*#${line}#" "$BOOTCFG"
    else echo "$line" >> "$BOOTCFG"; fi
    echo "   $BOOTCFG: $line"; REBOOT=1
}
REBOOT=0
if [ -f "$BOOTCFG" ]; then
    # PWM shares hardware with the on-board headphone jack; booth audio is on the USB card
    if [ "$LED_DRIVER" = "pwm" ]; then set_boot "dtparam=audio=off"; fi
    if [ "$LED_DRIVER" = "spi" ]; then set_boot "dtparam=spi=on"; set_boot "core_freq_min=500"; fi
else
    echo "   no config.txt found: add the lines by hand (brief 7.3)"
fi

echo "== assets"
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
sed "s#/home/ctxt#$APP_HOME#g" "$APP_DIR/systemd/s2l-leds.service" > /etc/systemd/system/s2l-leds.service
systemctl daemon-reload
systemctl enable speak2listen.service s2l-leds.service
systemctl restart s2l-leds.service speak2listen.service

if [ "$KEEP_DESKTOP" -eq 0 ]; then
    echo "== boot to console (undo: sudo systemctl set-default graphical.target)"
    systemctl set-default multi-user.target
fi

echo
echo "done. logs: journalctl -u speak2listen -u s2l-leds -f"
if [ "$REBOOT" -eq 1 ]; then echo "config.txt changed: reboot before the LED strip will work (sudo reboot)"; fi
echo "next: plug in the USB audio adapter, run 's2l-levels' to set mic/speaker levels."
