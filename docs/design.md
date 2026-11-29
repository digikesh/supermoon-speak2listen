# Speak to Listen: software and wiring design

**Status:** v0.1, 20261130. Built and installed ahead of Kesh's approval, at his request (he said "build what has to be done"). Every decision that is Kesh's is a config value with a proposed default (§11). Nothing here is final until he confirms it. The review findings and how they were resolved are in §12.

**Source of truth for concept and flow:** `Documents\Projects\20261123 Supermoon Phone Booth\01_Docs\Speak_to_Listen_Handoff_20261129.md` (§3 flow, §6 open decisions). Lessons from the earlier AHG-SWF-2026 booth, which was used as a reference only and never edited, are in §6.

---

## 1. Scope

| In | Out |
|---|---|
| Handset (mic and speaker) through a USB audio adapter | Dial, knob, any other control |
| One hook switch (Cherry MX) on GPIO | RGB crossbar strip (left alone) |
| One white interior light on GPIO through a MOSFET (optional) | Network or cloud anything; storage stays on the Pi |
| Record, process, store, select, play back | AI moderation, transcription |
| Autostart, crash recovery, safe storage, SSH admin | Projector, PiPod, counters, tallies |

## 2. Platform

- **Pi:** Raspberry Pi 4B (8 GB), hostname `Cortext-00`, user `ctxt`. It keeps the **current Raspberry Pi OS install** (Debian 13 trixie, 64-bit, desktop image), decided 20261130, and **boots to console** (`multi-user.target`).
  - To restore the Cortext kiosk: `sudo systemctl set-default graphical.target`, then `systemctl --global unmask pipewire.socket pipewire-pulse.socket wireplumber.service`, then follow `~/CORTEXT-KIOSK-README.md`.
- **Runtime:** Python 3.13 (stdlib only), `gpiozero` + `lgpio`, `sox`, `alsa-utils` (`arecord`/`aplay`) and `espeak-ng` (placeholder greeting only). No pip and no virtualenv.
- **Layout on the Pi:**

| Path | What |
|---|---|
| `~/speak2listen/` | Code, replaced on every deploy |
| `~/speak2listen-data/config.toml` | **The live config.** Created once by `install.sh`; deploys never overwrite it. |
| `~/speak2listen-data/{messages,raw,seeds,tmp,state,removed,assets}/` | Data |

- **Process:** one systemd service, `speak2listen.service`, running as `ctxt` with `SupplementaryGroups=gpio audio`, `Restart=always` and `Nice=-5`.
- **PipeWire** is masked globally. The service talks to ALSA `plughw` directly, so nothing else may hold the USB card.

## 3. Interaction state machine

```
                  pick up (released ≥ 80 ms)
 [IDLE] ──────────────────────────────────► [GREETING]  once per call
   ▲                                             ▼
   │ hang-up from ANY state:            capture opens, then [tone_ready] = "speak now"
   │ audio stops, unsent take deleted            ▼
   │                                      [RECORDING] ◄───────────────────────────────┐
   │                  tap (confirmed) ──────┤ max 60 s, no tap → auto-send (never stored)│
   │                                             ▼                                     │
   │                                      [tone_sent]  two short pips                  │
   │                                             ▼                                     │
   │                                      [VOID_WAIT] ambience 4–8 s; processing       │
   │                                       runs detached meanwhile                     │
   │                                  ┌──────────┴──────────┐                          │
   │                    valid + tapped + p_reply        otherwise                      │
   │                                  ▼                     ▼                          │
   │                       [REPLY] stranger's message  [ECHO] own take,                │
   │                        over the void bed          echoing and fading              │
   │                                  └──────────┬──────────┘                          │
   │                                             └─────────────────────────────────────┘
   │                                    straight back to tone_ready + RECORDING, no greeting
   └─ off-hook with no valid message for 180 s, or 2 untapped auto-sends in a row
      → [PARKED]: quiet bed only, until hang-up
```

**Rules:**
- **Hang-up works in every state.** Audio stops within about 50 ms, and an unsent take is deleted ("the pride that hangs up"). A take that was already **sent** is still stored, because processing runs detached.
- **Taps only count in RECORDING**, and only taps whose press started after `tone_ready` finished. Taps anywhere else are ignored, so a nervous double tap can't skip the stranger's message.
- **"Speak now" uses one tone everywhere.** `tone_ready` (880 Hz with a 1320 Hz partial, 0.22 s) plays at the start of every recording. `tone_sent` is two short 1568 Hz pips. There's no 425 Hz anywhere, because 425 Hz is Singapore's dial and busy tone and reads as "line dead".
- **Capture opens before the tone plays,** so arecord's 100–300 ms start-up never costs the first syllable. The tone itself is excluded from analysis.
- **Max length 60 s with no tap:** the take auto-sends but is **never stored**, and gets the echo. A handset left off the hook therefore can't record the room into the pool (PDPA). Two untapped auto-sends in a row park the phone.
- **Crash restart mid-call:** if the service restarts (not a reboot) while the handset is off, the call resumes at `tone_ready` with no greeting. A `/run/speak2listen/started` marker tells a restart apart from a boot.
- **Boot with the handset off:** the phone ignores it until there's a full hang-up, so a dangling handset doesn't start talking to an empty room.

## 4. Hook switch: one switch, three meanings

The switch is **pressed while the handset rests on the cradle**. All values are in `config.toml [hook]`.

| Event | Rule |
|---|---|
| Debounce | 20 ms on every edge. Polled every 5 ms. |
| **Pick-up** | Released and stays released ≥ `pickup_ms = 80`. A knock on the cradle isn't a pick-up. |
| **Send tap** | Off-hook: a press of ≥ `min_tap_ms = 40` and < `hangup_ms = 1200`, after which the switch **stays released for `tap_confirm_ms = 350`**. A re-press inside that window counts as the *same* press continuing. So a handset rocking on the cradle as it's set down, or someone changing their mind mid-hang-up, never sends the take. |
| **Hang-up** | Off-hook: pressed for ≥ 1.2 s, counted from the first press. It fires while the switch is still held. |

**Why one 1.2 s threshold rather than "under 1 s / over 1.5 s":** a gap between the two would be a dead zone, which feels like a broken phone. A deliberate tap is 100–300 ms, and a resting handset holds the switch indefinitely.

**Cost of the confirm window:** the send pips start about 0.35 s after the tap is released. That's deliberate.

The service logs a warning if the switch has read off-hook for over an hour. A broken wire reads exactly like a lifted handset.

## 5. Wiring

### 5.1 Hook switch to Pi

| Switch leg | Pi 4B physical pin | Signal |
|---|---|---|
| Leg 1 | **Pin 11** | **GPIO17**: input, internal pull-up |
| Leg 2 | **Pin 9** | **GND** |

- **Pull-up:** use the internal one (about 50 kΩ) via `gpiozero.Button(17, pull_up=True)`. No resistor is needed for a run under 30 cm.
  - Pressed (on-hook) reads LOW, released reads HIGH. Verified on the Pi on 20261130: GPIO17 reads through gpiozero/lgpio as `ctxt`.
  - If the run gets long or false triggers show up, add 10 kΩ from GPIO17 to 3V3 (pin 1) and 100 nF from GPIO17 to GND, at the header.
- **Connector:** pins 9 and 11 sit next to each other in the **odd-numbered column**. That's the inner column, away from the board edge. One **2-pin 90° dupont housing** covers both.
  - A 1×2 housing can still slide one pitch along the column (onto 7/9 or 11/13). Put a marker dot on the pin 11 end and check it.
  - A slip onto 7/9 would read GPIO4; onto 11/13 it would short nothing. Neither is harmful, but the phone won't work.
- **Polarity:** the MX switch isn't polarised.
- **Routing (v3.3 rule):** go straight back from the switch pocket, or around the rear end of a peg. **Never above a peg.** Twist the pair loosely. The back is open, so use one deliberate colour pair (for example white and black).
- **Fit:** the MX switch and the tongue nub are confirmed to fit (Kesh, 20261130). No CAD check was done.

### 5.2 White interior light (optional)

**Recommended part:** about 10 cm of **5 V neutral-white COB LED strip** (dot-free, about 8 mm wide). Put it on the **inside top face of the shell, behind the Pi**, facing down and back.
- It lights the Pi and wiring for anyone looking through the open back and the acrylic.
- The shell's top wall hides it from a visitor's eye line in front, so there's no glare.

**Switching:** low-side N-MOSFET on **GPIO12, pin 32**.

| Strip / MOSFET | Connects to |
|---|---|
| Strip + | Pin 2 or 4 (5 V) |
| Strip − | MOSFET drain |
| MOSFET source | GND, pin 34 (next to pin 32) |
| MOSFET gate | GPIO12 through 100 Ω, plus 100 kΩ gate to source. GPIO12 also defaults to pull-down at boot, so the light stays off until the service starts. |

- **MOSFET:** **AO3400** on a SOT-23 breakout (fully on at 2.5 V gate). The IRLZ44N also works at about 100 mA, but its on-resistance is only specified at a 4–5 V gate. **Not** the IRF520.
- **Current:** a 5 V COB strip draws 5–10 W/m, so 10 cm is **100–200 mA**. **Measure yours.**
  - Pi 4B (0.6–1.0 A) + USB audio (about 0.1 A) + light (about 0.2 A) is well under the official 5.1 V 3 A supply.
  - Keep the strip under about 20 cm.
- **PWM:** gpiozero on lgpio is *software* PWM. It runs at 400 Hz to avoid visible flicker at low levels.
- **Behaviour** (`[light]`, `enabled = false` until it's wired):

| State | Brightness |
|---|---|
| Idle | 25 % |
| Off-hook | 60 % |
| Recording | 100 % |
| Void wait | slow breathing |
| Reply or echo | 80 % |

- **Simplest alternative:** wire the strip straight to 5 V and GND and leave it always on.

### 5.3 Audio

The Pi 4's 3.5 mm jack is **output only**, so a USB adapter is needed.

**First, identify the handset mic.** This decides everything else.
- **Electret** (most modern handsets and headsets): works with any USB headset adapter, which supplies the bias.
- **Carbon** (old payphones and desk phones): needs about 20 mA of DC bias that no USB adapter supplies. Swap in an electret capsule (about $2).
- **Dynamic:** works, but is quiet. Expect to run the capture level high.

Check: carbon capsules are usually a large disc that rattles slightly when shaken. Electrets are small (6–10 mm) and have 2 wires with a polarity mark.

**Plug type:** count the insulating rings on the plug.

| Rings | Type | Means |
|---|---|---|
| 1 | TS | Speaker only |
| 2 | TRS | Speaker only, or mic only; usually two separate plugs |
| 3 | **TRRS** | Headset: L, R, ground, mic |

For TRRS, the pinout is **CTIA** (sleeve = MIC; Apple and most phones since about 2012) or **OMTP** (ring 2 = MIC; older Nokia).
- Measure with a meter: the speaker reads about 8–150 Ω between its two zones. The mic reads kΩ or open.
- If the mic is on the sleeve, it's CTIA. If it's on ring 2, it's OMTP, and you need a CTIA⇄OMTP swap adapter.
- **A 3-pole TRS plug in a CTIA headset jack shorts the mic to ground.** It records silence.

**What to buy:**
- **TRRS (CTIA) handset:** a USB-A adapter with **one 4-pole headset jack** (C-Media CM108/CM119 class, driverless). Buy by the listing photo: **one jack with a headset icon.** UGREEN sells one-jack and two-jack versions under similar names, so don't buy by part number.
- **Mic and speaker on separate TRS plugs:** **Sabrent AU-MMSA** (CM108, separate mic and headphone jacks).

**Software:**
- The device is set in `[audio]`: `capture_device` and `playback_device`.
- `"auto"` takes the first card whose driver is `USB-Audio` in `/proc/asound/cards`, **by name** (`plughw:CARD=<id>,DEV=0`), never by index, because indexes reorder between boots.
- If the id is a generic one like `Device`, it's still stable with only one USB card attached.
- The service waits, polling every 5 s, until the card appears.

**Levels:**
- `s2l-levels` opens `alsamixer` on the USB card and saves the result with `alsactl store`. `alsa-restore.service` reloads it at boot, before the service starts.
- Start points: mic about 70 %, **Auto Gain Control OFF**, speaker 60–75 %.
- `s2l-levels test` records 5 s and reports the speech level, peak, noise floor and threshold with a verdict (clipping / quiet / noisy / fine), then plays back the processed take.

## 6. Audio pipeline

**What the AHG booth did that cut voices off** (from a read-only review of AHG-SWF-2026):
- Two denoisers were stacked: GTCRN at 100 % wet, then spectral subtraction using a noise profile taken from the take itself, which removed quiet speech.
- The trim threshold was relative to the peak (7 %, about −23 dB) with only 30 ms of padding.
- Every pause was rewritten to 220 ms.
- Takes were trimmed twice.
- Compression was −41 dB at 5.5:1.
- Capture stopped instantly when the key was released.

**What this build does instead:**

1. **Recording:** `arecord`, raw mono S16 at 48 kHz, no processing, no AGC. Capture opens before `tone_ready`. On a tap, capture continues for 250 ms.
2. **Analysis window** (Python, stdlib): starts after the tone and **ends at the moment the tap press started**, so the thump of the switch press isn't in the analysis. The audio is kept to press + 250 ms.
3. **Voice detection:**
   - 20 ms frames.
   - Noise floor = the lower of the 10th-percentile frame and the median of the first 240 ms.
   - **Threshold = clamp(floor + 12 dB, −55, −48) dBFS.** This is never relative to the peak. The −48 ceiling means a take that is all speech can't push the threshold above quiet speech.
   - A region needs ≥ 60 ms of voiced frames, with 300 ms hangover.
4. **Validity:** valid if voiced time ≥ `min_voiced_s = 1.0` (D2).
5. **Trim, once, edges only:** from first voiced − 0.4 s to last voiced + 0.7 s, clamped to the window. Nothing inside the message is ever removed, and pauses stay natural. If nothing is voiced, the whole window is kept.
6. **Processing, one sox pass:**
   - `highpass -2 80`;
   - `compand 0.02,0.3 6:-70,-70,-40,-40,-20,-28,0,-18 0 -90 0.05`: unity below −40 dB, about 2:1 above, so the noise between words isn't pumped up;
   - `rate 24000`;
   - then a second analysis of the result;
   - then gain = −20 dBFS minus the voiced RMS, **capped at +18 dB** and at a −1 dBFS peak;
   - then 30 ms / 150 ms edge fades.
   - **No denoiser.**
7. **Stored:** `messages/<yyyymmdd-HHMMSS>-<hex>.wav` (processed, 24 kHz) plus `raw/<same>.wav` (the original 48 kHz, kept for re-processing). Raw copies of invalid or unsent takes are deleted at once.

**Playback:**
- **Reply:** `sinc 250-3800` (phone band), 0.5 s lead-in and 1.0 s tail, with the void bed at −18 dB underneath.
- **Echo:** phone band, `echos 0.8 0.7 350 0.45 700 0.3 1050 0.18`, a 2.2 s tail, the last 40 % faded out, and the bed underneath. An invalid take still echoes whatever was captured; near-silence comes back as the void's hiss.
- **Void bed:** generated at install as 180 s of brown noise through a band-pass with a slow tremolo ("waves"), plus faint line hiss. Each wait, reply and echo uses a random slice of it with fades.
- **Greeting:**
  - `assets/greeting.wav` is built from `assets/greeting_source.wav` if Kesh supplies one; otherwise from `espeak-ng` (en-gb), as a placeholder.
  - Chain: `sinc 300-3400`, `pitch -250`, `reverb 60 50 90`, `echos`, `tremolo 6 20`, then line hiss.
  - Rebuild with `python3 -m s2l --build-assets`.
- **Output:** one `aplay` at a time, each segment pre-mixed by sox. **Known risk, to check on the real adapter:** some CM108 adapters click when the device opens. If so, the fix is one persistent playback stream fed from Python (v0.2).

## 7. Selection

- When a take is valid, tapped, and wins the `reply_probability` draw (D1, default 0.5), the void plays a stranger's message.
- Otherwise it plays the echo.
- **Eligible messages:**
  - `messages/` + `seeds/`;
  - minus everything sent or already heard in this call;
  - minus visitor messages younger than **15 min** (`fresh_exclude_s`);
  - minus the **3 newest** visitor messages (`recent_exclude`). This stops the next person in the queue hearing the person standing next to them (D12).
  - Seeds are always eligible.
- **Pick:** weighted random, with weight = 1 / (1 + plays). Fresher, less-heard messages come up more.
- **Empty pool:** echo.
- Play counts are kept in `state/plays.json`, written atomically. If that file is lost, all counts go back to 0, which is harmless.

## 8. Storage and safety

- **Power cut:** takes are written to `tmp/`. Processed output then goes through fsync, `os.replace()` into `messages/`, and an fsync of the directory. A message exists whole or not at all. `plays.json` is written the same way.
- **`tmp/` is cleared at start-up.** An interrupted take was never sent.
- **The filesystem is ext4,** and `fsck.repair=yes` is already set.
- **SD card:** use a high-endurance A1/A2 card and keep a cloned spare image. journald is capped at 200 MB.
- **Disk limits:**
  - `min_free_mb = 2048`: below that, nothing new is stored (the call still works).
  - `max_messages = 5000`.
  - `raw/` is capped at 4 GB, with the oldest raw files deleted first.
  - 110 GB is free now.
- **Admin over SSH:** `s2l-admin stats | list [--seeds] | play <id> | remove <id> | seed add <file> | export`.
  - `remove` moves the message **and its raw copy** to `removed/`. Nothing is hard-deleted.
  - `seed add` runs a recording through the same chain.

## 9. Robustness

- **systemd:**
  - `Restart=always`, `RestartSec=2`, `StartLimitIntervalSec=0` (in `[Unit]`);
  - `After=sound.target alsa-restore.service`;
  - `WorkingDirectory` and `LG_WD` set to the data dir (lgpio writes notify files there);
  - logs: `journalctl -u speak2listen -f`.
- **No USB card:** the service logs it and polls every 5 s. Verified at boot on 20261130.
- **No silent mock fallback:** if GPIO fails on the real install, the service exits and systemd retries. `--mock` is only ever explicit.
- **sox failure on a take:** the raw take is echoed and nothing is stored. A playback failure is logged and the call continues.
- **Watchdog for hangs:** none for now (D8).

## 10. Testing

- **Tests:** `python3 -m unittest` (26 tests: hook timings, VAD, storage, end-to-end call flow with real sox).
  - **Passing on 20261130,** both on the PC (WSL Ubuntu) and on the Pi (run by `install.sh` before the service is enabled).
  - They include an AHG regression: a soft phrase 30 dB under a loud one must survive, and a continuous quiet talker must be valid and not trimmed short.
- **`--mock` mode** runs on any Linux.
  - Keys: `u` = pick up, `t` = tap, `h` = hang up, `q` = quit.
  - `--mic-file take.wav` supplies the "recording"; `--play` plays through aplay.
- **Not yet tested:** real handset audio, the real switch, and the light. These need the hardware.

## 11. Decisions for Kesh (defaults applied, all in `config.toml`)

| # | Decision | Default | Why |
|---|---|---|---|
| D1 | Reply probability | 0.5, fixed | Anticipation peaks near 50 %. It keeps the "might". |
| D2 | Invalid message (under 1.0 s voiced) | Not stored; echo of whatever was captured | Answers with nothing, without lecturing. There's no extra spoken prompt. |
| D3 | Max length | 60 s. **Auto-sent takes aren't stored** (changed after review). | Stops an abandoned handset recording the room. Someone speaking 60 s without tapping loses that take. |
| D4 | Consent (PDPA) | Panel zone ②, last line: *"Messages sent are kept and may be played to other visitors. Hang up before sending and yours is gone."* | It's read before anyone speaks, and adds no audio to the flow. |
| D5 | Seeds | Empty pool until Kesh records 6–10 (`s2l-admin seed add`) | The first visitors otherwise always get the echo. Seeds must be real voices. |
| D6 | Greeting | `espeak-ng` placeholder; Kesh's own recording preferred | A human source survives heavy processing better and fits "real voices". |
| D7 | Disk full | Stop storing, keep the pool | Never silently deletes anyone. Unlikely with 110 GB free. |
| D8 | Hang watchdog | Off | Lean. Add `WatchdogSec` if a hang is ever seen. |
| D9 | Wait | Random 4–8 s | Long enough to feel the void, short enough not to lose people. |
| D10 | Moderation | None automatic; remove over SSH | Automatic filters are where AHG lost real voices. |
| D11 | After the show | Kept on the Pi; `s2l-admin export` to archive | Whether they carry over to April 2027 is Kesh's call. |
| D12 | Freshness hold-back | 15 min and the 3 newest | Privacy between people standing in the same queue. |

## 12. Review log (20261130)

Two fresh reviewers looked at the draft: one on audio and UX, one on hardware and robustness. Every finding that changes behaviour or hardware was applied.

| Finding | Resolution |
|---|---|
| A rocking handset or a hesitant hang-up counted as a send | `tap_confirm_ms = 350` and press merging (§4) |
| A handset left off recorded and stored the room | Untapped auto-sends aren't stored; 2 in a row park the phone (§3, D3) |
| VAD threshold could rise above quiet speech | Threshold clamped to −55…−48 dBFS, plus a lead-in floor (§6) |
| arecord start-up lost the first syllable | Capture opens before the tone (§3) |
| A crash restart left the visitor in silence | A `/run` marker resumes the call (§3) |
| The compand curve expanded the noise and was 5:1 at the top | New curve, gain capped at +18 dB (§6) |
| 425 Hz reads as a busy tone | 880/1320 Hz "speak now" and 1568 Hz pips (§3) |
| The next visitor would likely hear the previous one | Freshness hold-back (§7, D12) |
| Hang-up could lose a sent message; remove left the raw copy | Detached processing; remove moves raw too (§8) |
| The tap thump was in the analysed take | The analysis window ends at the press (§6) |
| PipeWire could grab the card | Masked globally (§2) |
| Silent fallback to mock on a GPIO failure | Removed (§9) |
| lgpio working dir, audio group | `WorkingDirectory`, `LG_WD`, `SupplementaryGroups` (§9) |
| ALSA card index reordering | Auto-select by `USB-Audio` name (§5.3) |
| Carbon or dynamic handset mics | Identify the mic first (§5.3) |
| Unverified product part number; TRS-in-TRRS silence | Buy by photo; warning added (§5.3) |
| Light PWM is software; MOSFET; current | 400 Hz, AO3400 preferred, measure the strip (§5.2) |
| Header column and keying wording | Corrected (§5.1) |
| SD wear, journald, `StartLimitIntervalSec` placement | Capped, moved to `[Unit]` (§8, §9) |

**Not applied, deferred to v0.2 if the hardware shows a need:** a persistent capture ring buffer and a persistent playback stream (clicks or gaps between segments), and a hang watchdog.
