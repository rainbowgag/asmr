"""Frame extraction and scoring for thumbnails."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

from .ffmpeg import run_ffmpeg


@dataclass
class FrameCandidate:
    path: str
    media_id: int
    file_time_us: int
    session_id: int
    session_time_us: int
    output_time_us: int
    brightness: float
    sharpness: float
    ok: bool
    reason: str = ""


def extract_frame(media_path: str, at_us: int, out_png: Path, crop: dict | None = None) -> None:
    vf = []
    if crop:
        vf.append(f"crop={crop['w']}:{crop['h']}:{crop['x']}:{crop['y']}")
    partial = out_png.with_suffix(".partial.png")
    args = ["-ss", f"{at_us / 1e6:.3f}", "-i", media_path, "-frames:v", "1"]
    if vf:
        args += ["-vf", ",".join(vf)]
    args += ["-update", "1", str(partial)]
    run_ffmpeg(args, timeout=60)
    os.replace(partial, out_png)


def score_image(path: str | Path) -> tuple[float, float]:
    """(mean brightness 0-255, Laplacian variance) on a downscaled grey image."""
    im = Image.open(path).convert("L")
    im.thumbnail((640, 640))
    a = np.asarray(im, dtype=np.float32)
    lap = (-4 * a[1:-1, 1:-1] + a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:])
    return float(a.mean()), float(lap.var())


def candidate_times(parts: list[dict], n: int) -> list[tuple[dict, int, int]]:
    """Evenly spread ``n`` positions over the concatenated output.

    Returns (part, offset inside the part in us, output time in us).
    """
    total = sum(p["duration_us"] for p in parts)
    out = []
    for k in range(n):
        t = int(total * (k + 0.5) / n)
        acc = 0
        for p in parts:
            if acc + p["duration_us"] > t:
                out.append((p, t - acc, t))
                break
            acc += p["duration_us"]
    return out


def collect_frames(parts: list[dict], n: int, out_dir: Path, crop,
                   min_brightness: float = 18.0, min_sharpness: float = 20.0) -> list[FrameCandidate]:
    """``crop``: one crop dict for every part, ``None``, or a function part -> crop (parts
    recorded at different resolutions need different crops)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    res: list[FrameCandidate] = []
    for i, (p, off, t_out) in enumerate(candidate_times(parts, n)):
        png = out_dir / f"frame_{i}.png"
        file_t = p["file_start_us"] + off
        try:
            extract_frame(p["media_path"], file_t, png, crop(p) if callable(crop) else crop)
            b, s = score_image(png)
            ok = b >= min_brightness and s >= min_sharpness
            reason = "" if ok else ("too_dark" if b < min_brightness else "blurry")
        except Exception as e:  # undecodable frame
            b = s = 0.0
            ok, reason = False, f"decode_error: {str(e)[:120]}"
        res.append(FrameCandidate(str(png), p["media_id"], file_t, p["session_id"],
                                  p["session_start_us"] + off, t_out, b, s, ok, reason))
    return res


def rank_frames(frames: list[FrameCandidate]) -> list[FrameCandidate]:
    """Usable frames, best first: frames that pass the brightness/sharpness check (sharpest
    first), then the rest that could at least be decoded.  Cover attempts walk this list."""
    pool = [f for f in frames if f.ok or (Path(f.path).exists() and f.brightness > 0)]
    return sorted(pool, key=lambda f: (f.ok, f.sharpness), reverse=True)


def best_frame(frames: list[FrameCandidate]) -> FrameCandidate | None:
    good = [f for f in frames if f.ok]
    pool = good or [f for f in frames if Path(f.path).exists() and f.brightness > 0]
    if not pool:
        return None
    return max(pool, key=lambda f: (f.ok, f.sharpness))
