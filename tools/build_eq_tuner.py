"""Build tools/eq-tuner.html: the EQ tuner page with its test clips embedded (so it opens
straight from disk, no server). Clips come from tools/clips/*.wav (24 kHz mono)."""
import base64
import json
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABELS = [  # (file, label) in display order; missing files are skipped
    ("intro.wav", "Your intro (first 16 s)"),
    ("talk.wav", "A visitor talking (test take)"),
    ("whisper.wav", "A visitor whispering (test take)"),
    ("outro.wav", "Your outro"),
    ("tone_ready.wav", "Booth tone: speak now"),
    ("tone_sent.wav", "Booth tone: sent"),
    ("void_bed.wav", "The void bed (wait level)"),
    ("sd_speak_now.wav", "Sound design: speak now"),
    ("sd_success.wav", "Sound design: received"),
    ("sd_error.wav", "Sound design: lost"),
    ("sd_void_wait.wav", "Sound design: void wait"),
    ("sd_reply_arrives.wav", "Sound design: reply arrives"),
    ("sd_paddle_down_1.wav", "Sound design: paddle down"),
    ("sd_paddle_up_1.wav", "Sound design: paddle up"),
]


def main():
    clips = []
    for fn, label in LABELS:
        p = HERE / "clips" / fn
        if not p.exists():
            continue
        with wave.open(str(p)) as w:
            dur = w.getnframes() / w.getframerate()
        clips.append({"name": fn, "label": label, "dur": f"{dur:.1f} s",
                      "b64": base64.b64encode(p.read_bytes()).decode()})
    src = (HERE / "eq-tuner.src.html").read_text(encoding="utf-8")
    out = HERE / "eq-tuner.html"
    out.write_text(src.replace("/*CLIPS*/", json.dumps(clips)), encoding="utf-8")
    print(f"{out} ({out.stat().st_size / 1e6:.1f} MB, {len(clips)} clips)")


if __name__ == "__main__":
    main()
