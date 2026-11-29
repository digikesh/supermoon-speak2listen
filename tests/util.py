import array
import math
import random
import wave


def write_wav(path, segments, rate=48000, noise_db=-65.0, seed=1):
    """segments: list of (seconds, level_dbfs or None). None = noise only.
    Speech is faked as a 3-partial tone with syllable-rate amplitude movement."""
    rng = random.Random(seed)
    noise_amp = 32768 * 10 ** (noise_db / 20) * math.sqrt(3)
    out = array.array("h")
    t = 0
    for secs, level in segments:
        n = int(secs * rate)
        amp = 0 if level is None else 32768 * 10 ** (level / 20) * math.sqrt(2) / 1.2
        for i in range(n):
            x = (t + i) / rate
            s = rng.uniform(-noise_amp, noise_amp)
            if amp:
                env = 0.7 + 0.3 * math.sin(2 * math.pi * 4 * x)
                s += amp * env * (math.sin(2 * math.pi * 180 * x) * 0.7
                                  + math.sin(2 * math.pi * 360 * x) * 0.3
                                  + math.sin(2 * math.pi * 720 * x) * 0.15)
            out.append(max(-32768, min(32767, int(s))))
        t += n
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(out.tobytes())
    return path
