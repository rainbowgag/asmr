"""Quality checks on the final MP4."""
from __future__ import annotations

import random
from pathlib import Path

from .ffmpeg import FFmpegError, ffprobe, run_ffmpeg
from .render import EncodeParams
from .vad import VadConfig, speech_ratio


def technical_check(path: Path, expected_us: int, enc: EncodeParams, *, tolerance_s: float = 1.0,
                    decode_check: str = "full", cancel_check=None) -> dict:
    info = ffprobe(path)
    problems: list[str] = []
    if (info.width, info.height) != (enc.width, enc.height):
        problems.append(f"resolution {info.width}x{info.height}")
    if info.vcodec != "h264":
        problems.append(f"video codec {info.vcodec}")
    if info.pix_fmt != "yuv420p":
        problems.append(f"pix_fmt {info.pix_fmt}")
    if info.sar not in (None, "1:1", "0:1"):
        problems.append(f"sar {info.sar}")
    if info.fps is None or abs(info.fps - enc.fps) > 0.05:
        problems.append(f"fps {info.fps}")
    if info.acodec != "aac":
        problems.append(f"audio codec {info.acodec}")
    if info.sample_rate != enc.audio_rate:
        problems.append(f"sample rate {info.sample_rate}")
    diff_s = abs(info.duration_us - expected_us) / 1e6
    if diff_s > tolerance_s:
        problems.append(f"duration off by {diff_s:.2f}s")

    # A/V stream duration agreement (sync guard)
    streams = info.raw.get("streams", [])
    vdur = next((float(s["duration"]) for s in streams if s.get("codec_type") == "video" and s.get("duration")), None)
    adur = next((float(s["duration"]) for s in streams if s.get("codec_type") == "audio" and s.get("duration")), None)
    av_diff_ms = abs(vdur - adur) * 1000 if vdur and adur else None
    if av_diff_ms is not None and av_diff_ms > 100:
        problems.append(f"audio/video length differ by {av_diff_ms:.0f}ms")

    decode_errors: list[str] = []
    if decode_check in ("full", "sample"):
        args = ["-v", "error"]
        if decode_check == "sample":
            # decode the first and last 60 s plus a middle window
            dur = info.duration_us / 1e6
            for start in sorted({0.0, max(0.0, dur / 2 - 30), max(0.0, dur - 60)}):
                try:
                    err = run_ffmpeg(["-v", "error", "-ss", f"{start:.3f}", "-t", "60", "-i", str(path),
                                      "-f", "null", "-"], cancel_check=cancel_check)
                    decode_errors += [l for l in err.splitlines() if l.strip()]
                except FFmpegError as e:
                    decode_errors.append(str(e))
        else:
            try:
                err = run_ffmpeg(args + ["-i", str(path), "-f", "null", "-"], cancel_check=cancel_check,
                                 total_us=info.duration_us)
                decode_errors = [l for l in err.splitlines() if l.strip()]
            except FFmpegError as e:
                decode_errors.append(str(e))
        if decode_errors:
            problems.append(f"decode errors: {len(decode_errors)}")

    return {
        "ok": not problems,
        "problems": problems,
        "duration_us": info.duration_us,
        "expected_us": expected_us,
        "av_diff_ms": av_diff_ms,
        "width": info.width, "height": info.height, "fps": info.fps,
        "vcodec": info.vcodec, "acodec": info.acodec, "sample_rate": info.sample_rate,
        "channels": info.channels,
        "size": path.stat().st_size,
        "decode_errors": decode_errors[:20],
    }


def pick_windows(total_us: int, n: int, window_us: int, seed: int) -> list[tuple[int, int]]:
    """Deterministic random sample of non-overlapping windows."""
    if total_us <= window_us:
        return [(0, total_us)]
    slots = max(1, total_us // window_us)
    rng = random.Random(seed)
    idx = sorted(rng.sample(range(slots), min(n, slots)))
    return [(i * window_us, min(total_us, (i + 1) * window_us)) for i in idx]


def residual_speech_check(path: Path, total_us: int, cfg: VadConfig, *, windows: int, window_s: int,
                          max_ratio: float, seed: int) -> dict:
    wins = pick_windows(total_us, windows, window_s * 1_000_000, seed)
    rep = speech_ratio(path, cfg, wins)
    rep["max_ratio"] = max_ratio
    rep["ok"] = rep["speech_ratio"] <= max_ratio
    # map speech hits back to output time for re-planning
    rep["hits"] = [seg for w in rep["windows"] for seg in
                   [(w["start_us"] + s, w["start_us"] + e) for (s, e) in w["segments"]]]
    for w in rep["windows"]:
        w.pop("segments", None)
    return rep
