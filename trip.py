"""
"Make a trip": picks songs from the ones already on this computer so that they
last as long as the drive, in an order that suits it (lively first, calmer
later, lullabies at the end).
"""
from __future__ import annotations

import array
import math
import os
import random
import subprocess
import sys
import unicodedata
from pathlib import Path

RATE = 8000
FRAME = 160            # 20 ms
LISTEN_SECONDS = 60    # how much of each song is listened to

STYLES = ("wind_down", "lively", "calm", "mix")
CALM_WORDS = ("νανουρισμ", "νανι", "lullab", "bedtime", "sleep", "κοιμησ", "υπνε", "music box")
STORY_WORDS = ("παραμυθ", "fairy tale", "story", "stories")


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text or "") if unicodedata.category(c) != "Mn").lower()


def listen(ffmpeg: str, path: Path, duration: float) -> list[float]:
    """Listen to a minute from the middle of a song and describe how busy it
    is: [beats per second, sharpness, fullness]. Loudness itself says nothing,
    because the app already makes all songs equally loud."""
    start = max(0.0, duration / 2 - LISTEN_SECONDS / 2)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    r = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{start:.1f}", "-t", str(LISTEN_SECONDS),
                        "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
                       capture_output=True, creationflags=flags, timeout=60)
    pcm = array.array("h")
    pcm.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    if sys.byteorder == "big":
        pcm.byteswap()
    if len(pcm) < FRAME * 100:
        raise ValueError("too short")
    level, sharp_num, sharp_den = [], 0, 0
    for i in range(0, len(pcm) - FRAME, FRAME):
        f = pcm[i:i + FRAME]
        e = sum(x * x for x in f)
        sharp_den += e
        sharp_num += sum((b - a) * (b - a) for a, b in zip(f, f[1:]))
        level.append(10 * math.log10(e / FRAME + 1))
    # Beats: sudden rises in level, at least 0.12 s apart.
    beats, last = 0.0, -10
    for i in range(2, len(level)):
        rise = level[i] - level[i - 2]
        if rise > 4 and level[i] > 30 and i - last >= 6:
            beats += 1
            last = i
    s = sorted(level)
    fullness = s[len(s) // 3] - s[int(len(s) * .95)]   # close to 0: sound all the time; very negative: many gaps
    sharpness = 10 * math.log10((sharp_num + 1) / (sharp_den + 1))
    return [round(beats / (len(level) * FRAME / RATE), 3), round(sharpness, 2), round(fullness, 2)]


def rate_energy(songs: list[dict]) -> None:
    """Give every song an "energy" from 0 (calmest of these songs) to 1 (liveliest)."""
    known = [s for s in songs if s.get("sound")]
    if known:
        parts = []
        for k in range(3):
            vals = [s["sound"][k] for s in known]
            mean = sum(vals) / len(vals)
            sd = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals)) or 1.0
            parts.append((mean, sd))
        weights = (1.0, 1.0, 0.8)
        for s in known:
            s["raw"] = sum(w * max(-2.5, min(2.5, (v - m) / sd)) for w, v, (m, sd) in zip(weights, s["sound"], parts))
        order = sorted(known, key=lambda s: s["raw"])
        for i, s in enumerate(order):
            s["energy"] = (i + 0.5) / len(order)
    for s in songs:
        s.pop("raw", None)
        s.setdefault("energy", 0.5)
        words = _plain(s["path"])
        # The name often says it better than the sound.
        if any(w in words for w in CALM_WORDS):
            s["energy"] *= 0.15
        elif any(w in words for w in STORY_WORDS):
            s["energy"] = 0.15 + 0.04 * s["energy"]   # just before the lullabies


def plan(songs: list[dict], seconds: float, style: str, rng: random.Random | None = None) -> list[dict]:
    """Choose songs lasting about `seconds` and put them in order."""
    rng = rng or random.Random()
    rate_energy(songs)
    pool = [s for s in songs if s["dur"] <= max(seconds * 0.5, 360)] or list(songs)
    by_energy = sorted(pool, key=lambda s: s["energy"])
    if style in ("lively", "calm"):
        # Prefer the right end of the range, widening until there is enough music.
        if style == "lively":
            by_energy.reverse()
            by_energy = [s for s in by_energy if s["energy"] >= .2] or by_energy  # no lullabies or stories here
        chosen, total = [], 0.0
        for s in by_energy:
            chosen.append(s)
            total += s["dur"]
            if total >= seconds * 1.2:
                break
        pool = chosen
    rng.shuffle(pool)

    picked, total = [], 0.0
    for s in pool:
        if total + s["dur"] <= seconds + 45:
            picked.append(s)
            total += s["dur"]
    # Fill the last gap with the song that fits best.
    rest = [s for s in pool if s not in picked]
    if rest and total < seconds - 60:
        best = min(rest, key=lambda s: abs(total + s["dur"] - seconds))
        if abs(total + best["dur"] - seconds) < abs(total - seconds):
            picked.append(best)

    if style == "wind_down":
        # Liveliest first, calmest last, with a little variety along the way.
        picked.sort(key=lambda s: -s["energy"] + rng.uniform(-.08, .08))
    elif style == "calm":
        picked.sort(key=lambda s: -s["energy"] + rng.uniform(-.2, .2))
    else:
        rng.shuffle(picked)
    return picked
