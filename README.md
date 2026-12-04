# Speak to Listen

Phone-booth artwork for **supermoon, December 2026** (Kesh / @creativetech.wtf).

**v3: the loss of energy through talking.** A visitor picks up the handset, thinks of someone they have not reached out to for a while, presses the yellow pedal once and talks. Something on the line listens ("mm-hmm", "go on"), more and more quietly, while the light behind the phone fades. In the dark they hear a faint, late copy of their own voice and, far behind it, the blurred murmur of earlier callers. Nothing tells them it is over. They hang up, and the light comes back.

This repo is the Raspberry Pi 4B software, plus the wiring and audio guide. v0.2 (notes and strangers' replies) is the git tag `v0.2`.
- The v3 brief (flow, listener, voice lines, LEDs, echo, murmur, analytics): `Documents\Projects61123 Supermoon Phone Booth_Docs61204_v3_brief.md`. Voice lines to record: its section 8.
- How the code does it, and wiring: **[docs/design.md](docs/design.md)**.
- Concept, CAD and prints live in `Documents\Projects\20261123 Supermoon Phone Booth\`.

## Quick start

**From the PC (PowerShell), deploy and install:**
```powershell
.\scripts\deploy.ps1 -Install      # first time: packages, tests, service, boot to console
.\scripts\deploy.ps1               # later: copy code + restart the service
```

**On the Pi:**
```bash
journalctl -u speak2listen -f      # live log
s2l-levels                         # set mic/speaker levels (USB adapter plugged in)
s2l-admin stats                    # today's funnel (pickups, presses, stage 9, ...)
s2l-admin murmur status            # the murmur pool and beds
http://<pi>:8080/                  # status page: live state and today's numbers
nano ~/speak2listen-data/config.toml && sudo systemctl restart speak2listen
```

**Test without hardware** (any Linux with sox, e.g. WSL):
```bash
python3 -m unittest
python3 -m s2l --mock     # whole flow: u = lift, t = press, s = talk on/off,
                          # h = pedal down (10 s = hang-up), q = quit. --mic-file talk.wav
                          # plays a real recording into the mock mic while talking
```

## Hardware at a glance

| Part | Connection |
|---|---|
| Hook switch (Cherry MX) | Pin 11 (GPIO17) and pin 9 (GND), internal pull-up. Pressed while the handset is on the cradle. |
| Handset | USB audio adapter. Check the plug (TRRS CTIA vs OMTP) and the mic type first; see design §5.3. |
| LED strip (WS2812B type) | Data on GPIO18 (pin 12) through 330 Ω; own service `s2l-leds` (brief section 7) |

## Layout

| Path | What |
|---|---|
| `s2l/` | Runtime: call engine, hook, listener, speech detection, mixer, echo, murmur, LEDs, analytics |
| `tests/` | Unit and end-to-end tests (fake clock and audio; some use real sox) |
| `prompts/` | Kesh's recorded consent, intro, repeat and listener lines, built into voices at start-up |
| `scripts/` | `install.sh`, `deploy.ps1`, `s2l-admin`, `s2l-levels.sh` |
| `systemd/` | Service unit |
| `config.toml` | Defaults. The live copy is `~/speak2listen-data/config.toml` on the Pi. |
