"""Deployment diagnostics and benchmark (plan section 5, 部署前基准测试).

Reports measured numbers only; never assumes the VPS can transcode in real time.
Usage on the server:  docker compose exec worker python -m app.run diagnose [--bench 600]
"""
from __future__ import annotations

import json
import os
import platform
import resource
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import get_settings
from .jobs import system as sysinfo


def _cmd(args: list[str], timeout=20) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"


def _tcp(host: str, port: int = 443, timeout: float = 5) -> dict:
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return {"ok": True, "ms": round((time.monotonic() - t0) * 1000)}
    except OSError as e:
        return {"ok": False, "error": type(e).__name__}


def disk_write_speed(path: Path, mb: int = 256) -> dict:
    f = path / f".speedtest_{os.getpid()}"
    buf = os.urandom(1024 * 1024)
    t0 = time.monotonic()
    try:
        with open(f, "wb") as fh:
            for _ in range(mb):
                fh.write(buf)
            fh.flush()
            os.fsync(fh.fileno())
        dt = time.monotonic() - t0
        t1 = time.monotonic()
        with open(f, "rb") as fh:
            while fh.read(8 * 1024 * 1024):
                pass
        rt = time.monotonic() - t1
        return {"write_mb_s": round(mb / dt, 1), "read_mb_s_cached": round(mb / rt, 1)}
    finally:
        f.unlink(missing_ok=True)


def collect() -> dict:
    s = get_settings()
    enc = _cmd([s.ffmpeg_bin, "-hide_banner", "-encoders"])
    return {
        "time": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu": {"count": sysinfo.cpu_count(), "model": _cmd(["sh", "-c", "grep -m1 'model name' /proc/cpuinfo | cut -d: -f2"]),
                "load": sysinfo.load_avg()},
        "memory": sysinfo.memory(),
        "disk": sysinfo.disk_usage(),
        "ffmpeg": _cmd([s.ffmpeg_bin, "-version"]).splitlines()[0] if shutil.which(s.ffmpeg_bin) else "missing",
        "encoders": {k: (k in enc) for k in ("libx264", "aac", "h264_nvenc", "h264_qsv", "h264_vaapi")},
        "network": {h: _tcp(h) for h in ("www.googleapis.com", "oauth2.googleapis.com", "live.douyin.com",
                                          "api.live.bilibili.com", "mp.huya.com", "api.openai.com")},
        "data_dir_write": disk_write_speed(s.data_dir) if s.data_dir.exists() else None,
    }


def bench_render(seconds: int = 600) -> dict:
    """Composite a synthetic portrait source onto 1920x1080 with the production encoder."""
    s = get_settings()
    from .media.render import EncodeParams
    from .settings_store import DEFAULTS
    enc = EncodeParams.from_settings(DEFAULTS["encode"])
    d = Path(tempfile.mkdtemp(prefix="bench_", dir=str(s.previews_dir)))
    src = d / "src.ts"
    try:
        subprocess.run([s.ffmpeg_bin, "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc2=size=1080x1920:rate=30:duration={seconds}", "-f", "lavfi", "-i",
                        f"anoisesrc=color=pink:amplitude=0.05:sample_rate=48000:duration={seconds}",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-f", "mpegts", str(src)],
                       check=True, timeout=seconds * 3)
        out = d / "out.mp4"
        args = [s.ffmpeg_bin, "-v", "error", "-y", "-i", str(src), "-f", "lavfi", "-i",
                f"color=c=0x283c50:s=1920x1080:r=30:d={seconds}",
                "-filter_complex",
                "[0:v]scale=608:1080,setsar=1[v];[1:v][v]overlay=656:0:shortest=1,format=yuv420p[o]",
                "-map", "[o]", "-map", "0:a", "-c:v", "libx264", "-preset", enc.preset, "-crf", str(enc.crf),
                "-g", str(enc.gop), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", enc.audio_bitrate, str(out)]
        t0 = time.monotonic()
        p = subprocess.Popen(args)
        peak = 0
        while p.poll() is None:
            time.sleep(1)
            try:
                with open(f"/proc/{p.pid}/status") as fh:
                    for ln in fh:
                        if ln.startswith("VmRSS"):
                            peak = max(peak, int(ln.split()[1]) // 1024)
            except OSError:
                pass
        dt = time.monotonic() - t0
        size = out.stat().st_size if out.exists() else 0
        # VAD speed on the same audio
        from .media.vad import VadConfig, analyze_file
        t1 = time.monotonic()
        analyze_file(src, 0, VadConfig(), duration_us=min(seconds, 300) * 1_000_000)
        vad_dt = time.monotonic() - t1
        return {
            "seconds": seconds, "elapsed_s": round(dt, 1),
            "speed_x": round(seconds / dt, 2),
            "hours_per_1h_video": round(3600 / (seconds / dt) / 3600, 2),
            "peak_rss_mb": peak, "output_mb": round(size / 1024 ** 2, 1),
            "output_mbps": round(size * 8 / seconds / 1e6, 2),
            "vad_speed_x": round(min(seconds, 300) / vad_dt, 1),
            "note": "speed_x = 成片时长 ÷ 耗时；>1 表示快于实时",
        }
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main() -> None:
    args = sys.argv[2:]
    report = collect()
    if "--bench" in args:
        i = args.index("--bench")
        secs = int(args[i + 1]) if i + 1 < len(args) else 600
        report["benchmark"] = bench_render(secs)
    out = get_settings().data_dir / "diagnostics.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report, ensure_ascii=False, indent=2))
