# Speak to Listen

Phone-booth artwork for **supermoon, December 2026** (Kesh / @creativetech.wtf).

A visitor picks up the handset and speaks a message to someone they've been meaning to reach out to, then taps the hook to send it into the void. The void sometimes passes them a stranger's message. Otherwise they hear their own echo fade. Then they speak again, or hang up.

This repo is the Raspberry Pi 4B software, plus the wiring and audio guide.
- Design, wiring and decisions: **[docs/design.md](docs/design.md)**.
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
s2l-levels test                    # record 5 s, check level, hear the processed result
s2l-levels calibrate               # 6 s of room silence -> noise profile (redo on site)
s2l-admin stats                    # messages, seeds, plays, free space
s2l-admin seed add mymessage.wav   # add a seed message
s2l-admin remove <id>              # take a message out of the pool (kept in removed/)
nano ~/speak2listen-data/config.toml && sudo systemctl restart speak2listen
```

**Test without hardware** (any Linux with sox, e.g. WSL):
```bash
python3 -m unittest                                   # 26 tests
python3 -m s2l --mock --mic-file some_take.wav        # u = pick up, t = tap, h = hang up, q = quit
```

## Hardware at a glance

| Part | Connection |
|---|---|
| Hook switch (Cherry MX) | Pin 11 (GPIO17) and pin 9 (GND), internal pull-up. Pressed while the handset is on the cradle. |
| Handset | USB audio adapter. Check the plug (TRRS CTIA vs OMTP) and the mic type first; see design §5.3. |
| White light (optional) | 5 V COB strip through an AO3400 MOSFET on pin 32 (GPIO12), GND pin 34 |

## Layout

| Path | What |
|---|---|
| `s2l/` | Runtime: hook classifier, audio I/O, voice detection, sox processing, storage, call engine |
| `tests/` | Unit and end-to-end tests (mock audio, real sox) |
| `prompts/` | Kesh's recorded voice prompts (intro, outro, hold hint), built into the booth's assets at startup |
| `scripts/` | `install.sh`, `deploy.ps1`, `s2l-admin`, `s2l-levels.sh` |
| `systemd/` | Service unit |
| `config.toml` | Defaults. The live copy is `~/speak2listen-data/config.toml` on the Pi. |
