"""FFmpeg/ffprobe process helpers.

Commands are always passed as argument lists (never through a shell).  Each
child runs in its own process group so cancelling a job kills ffmpeg and any
helpers it spawned.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from ..config import get_settings


class FFmpegError(RuntimeError):
    def __init__(self, msg: str, stderr: str = "", returncode: int | None = None):
        super().__init__(msg)
        self.stderr = stderr
        self.returncode = returncode


class Cancelled(RuntimeError):
    pass


@dataclass
class ProbeInfo:
    duration_us: int
    width: int | None
    height: int | None
    fps: float | None
    vcodec: str | None
    pix_fmt: str | None
    sar: str | None
    acodec: str | None
    sample_rate: int | None
    channels: int | None
    start_time_us: int
    raw: dict

    @property
    def has_video(self) -> bool:
        return self.width is not None

    @property
    def has_audio(self) -> bool:
        return self.acodec is not None


def ffprobe(path: str | Path, timeout: float = 60) -> ProbeInfo:
    s = get_settings()
    cmd = [s.ffprobe_bin, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise FFmpegError(f"ffprobe timeout on {path}") from e
    if p.returncode != 0:
        raise FFmpegError(f"ffprobe failed: {p.stderr.strip()[:500]}", p.stderr, p.returncode)
    data = json.loads(p.stdout or "{}")
    fmt = data.get("format", {})
    v = next((st for st in data.get("streams", []) if st.get("codec_type") == "video"
              and not st.get("disposition", {}).get("attached_pic")), None)
    a = next((st for st in data.get("streams", []) if st.get("codec_type") == "audio"), None)
    dur = fmt.get("duration")
    if dur is None and v is not None:
        dur = v.get("duration")
    if dur is None:
        raise FFmpegError(f"ffprobe: no duration for {path}")
    fps = None
    if v is not None:
        rate = v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/0"
        try:
            n, d = rate.split("/")
            fps = float(n) / float(d) if float(d) else None
        except (ValueError, ZeroDivisionError):
            fps = None
    w, h = (v.get("width"), v.get("height")) if v else (None, None)
    if v is not None:
        rot = 0
        for sd in v.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = int(sd["rotation"])
        rot = int(v.get("tags", {}).get("rotate", rot) or rot)
        if abs(rot) % 180 == 90:
            w, h = h, w
    return ProbeInfo(
        duration_us=int(round(float(dur) * 1_000_000)),
        width=w, height=h, fps=fps,
        vcodec=v.get("codec_name") if v else None,
        pix_fmt=v.get("pix_fmt") if v else None,
        sar=v.get("sample_aspect_ratio") if v else None,
        acodec=a.get("codec_name") if a else None,
        sample_rate=int(a["sample_rate"]) if a and a.get("sample_rate") else None,
        channels=a.get("channels") if a else None,
        start_time_us=int(round(float(fmt.get("start_time", 0) or 0) * 1_000_000)),
        raw=data,
    )


def run_ffmpeg(args: Sequence[str], *, timeout: float | None = None,
               cancel_check: Callable[[], bool] | None = None,
               on_progress: Callable[[float], None] | None = None,
               total_us: int | None = None, nice: int = 10) -> str:
    """Run ffmpeg with ``-progress pipe:1``; raise FFmpegError on failure.

    Returns captured stderr (useful for decode-error checks).
    """
    s = get_settings()
    cmd = [s.ffmpeg_bin, "-hide_banner", "-nostdin", "-y", "-progress", "pipe:1", "-nostats", *args]

    def _pre():
        os.setsid()
        try:
            os.nice(nice)
        except OSError:
            pass

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            preexec_fn=_pre)
    stderr_chunks: list[str] = []

    def _drain_err():
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_chunks.append(line)
            if len(stderr_chunks) > 4000:
                del stderr_chunks[:1000]

    t = threading.Thread(target=_drain_err, daemon=True)
    t.start()
    start = time.monotonic()
    last_cancel_check = 0.0
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            now = time.monotonic()
            if on_progress and total_us and line.startswith("out_time_us="):
                try:
                    us = int(line.split("=", 1)[1])
                    on_progress(max(0.0, min(1.0, us / total_us)))
                except ValueError:
                    pass
            if cancel_check and now - last_cancel_check > 2:
                last_cancel_check = now
                if cancel_check():
                    kill_group(proc)
                    raise Cancelled("cancelled")
            if timeout and now - start > timeout:
                kill_group(proc)
                raise FFmpegError("ffmpeg timeout", "".join(stderr_chunks))
        rc = proc.wait()
    except BaseException:
        kill_group(proc)
        raise
    t.join(timeout=5)
    err = "".join(stderr_chunks)
    if rc != 0:
        tail = "\n".join(err.strip().splitlines()[-15:])
        raise FFmpegError(f"ffmpeg exited {rc}: {tail[-800:]}", err, rc)
    return err


def kill_group(proc: subprocess.Popen, grace: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=grace)


def atomic_rename(partial: Path, final: Path) -> None:
    os.replace(partial, final)


def sha256_file(path: str | Path, bufsize: int = 4 * 1024 * 1024) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def encoders() -> list[str]:
    s = get_settings()
    try:
        p = subprocess.run([s.ffmpeg_bin, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=20)
        return [ln.split()[1] for ln in p.stdout.splitlines() if ln.startswith(" V") or ln.startswith(" A")]
    except Exception:
        return []
