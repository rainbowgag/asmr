"""Videos downloaded from a link into the local library.

The worker's "download" thread takes one queued row at a time, fetches it with
yt-dlp (video sites and plain file links alike), checks it like an upload and
adds it to the library.  Progress is written back every couple of seconds; a
row set to "canceled" stops the download at the next progress update.
"""
from __future__ import annotations

import logging
import shutil
import time
import uuid
from pathlib import Path

from sqlalchemy import select

from ..config import get_settings
from ..db import session_scope, utcnow
from ..media.ffmpeg import FFmpegError, ffprobe, run_ffmpeg
from ..models import LibraryDownload
from ..security import UnsafeURL, check_public_url
from . import uploads as U
from .system import disk_free_gb

log = logging.getLogger("download")
US = 1_000_000
MIN_FREE_GB = 10


class Cancelled(Exception):
    pass


def check_url(url: str) -> str:
    url = url.strip()
    try:
        check_public_url(url, allowed_schemes=("http", "https"))
    except UnsafeURL as e:
        raise ValueError(f"链接不可用：{e}")
    return url


def _fetch(row_id: int, url: str, dest_dir: Path) -> tuple[Path, str]:
    import yt_dlp
    stem = f"dl_{uuid.uuid4().hex[:12]}"
    last = {"t": 0.0}

    def hook(d: dict) -> None:
        now = time.time()
        if d.get("status") != "downloading" or now - last["t"] < 2:
            return
        last["t"] = now
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        got = d.get("downloaded_bytes")
        with session_scope() as db:
            r = db.get(LibraryDownload, row_id)
            if r.status == "canceled":
                raise Cancelled()
            r.downloaded_bytes, r.total_bytes = got, total
            r.progress = round(min(0.99, got / total), 4) if got and total else r.progress
            r.updated_at = utcnow()

    opts = {
        # H.264 + AAC first (bilibili and YouTube also offer HEVC / AV1 / Opus); anything else is
        # converted afterwards, so the library always gets a standard MP4
        "outtmpl": str(dest_dir / f"{stem}.%(ext)s"), "format": FORMAT, "merge_output_format": "mp4",
        "noplaylist": True, "quiet": True, "no_warnings": True, "noprogress": True, "progress_hooks": [hook],
        "retries": 3, "fragment_retries": 5, "socket_timeout": 30,
        # in 10 MB ranges: bilibili's CDN answers a whole-file request from servers with
        # "HTTP Error 567" but serves byte ranges
        "http_chunk_size": 10 * 1024 * 1024,
    }
    # yt-dlp takes ffmpeg_location as a path: a bare "ffmpeg" made it report ffmpeg as missing and
    # every site that serves picture and sound separately (bilibili) failed at the merge
    ff = shutil.which(get_settings().ffmpeg_bin)
    if ff:
        opts["ffmpeg_location"] = ff
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = sorted(dest_dir.glob(f"{stem}.*"), key=lambda p: p.stat().st_size, reverse=True)
    files = [f for f in files if not f.name.endswith((".part", ".ytdl"))]
    if not files:
        raise RuntimeError("下载完成但没有找到视频文件")
    title = str((info or {}).get("title") or files[0].stem)[:200]
    return files[0], title


FORMAT = ("bv*[vcodec^=avc1]+ba[acodec^=mp4a]/bv*[vcodec^=avc1]+ba/b[vcodec^=avc1]/"
          "bv*[vcodec^=avc]+ba/bv*+ba/b")


def to_standard_mp4(path: Path) -> Path:
    """H.264 video + AAC audio in an MP4 file.  Copied when the streams already are,
    re-encoded otherwise (HEVC / AV1 / VP9 video, Opus audio, FLV / MKV / WebM files)."""
    info = ffprobe(path, timeout=180)
    if path.suffix.lower() == ".mp4" and info.vcodec == "h264" and info.acodec == "aac":
        return path
    out = path.with_name(path.stem + "_std.mp4")
    partial = out.with_suffix(".mp4.partial")
    v = ["-c:v", "copy"] if info.vcodec == "h264" else         ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    a = ["-c:a", "copy"] if info.acodec == "aac" else ["-c:a", "aac", "-b:a", "192k"]
    run_ffmpeg(["-i", str(path), "-map", "0:v:0", "-map", "0:a:0", *v, *a, "-movflags", "+faststart",
                "-f", "mp4", str(partial)], total_us=info.duration_us)
    partial.replace(out)
    path.unlink(missing_ok=True)
    return out


def run_one() -> bool:
    """Download the next queued link.  Returns True if one was handled."""
    with session_scope() as db:
        row = db.scalars(select(LibraryDownload).where(LibraryDownload.status == "queued")
                         .order_by(LibraryDownload.id).limit(1).with_for_update(skip_locked=True)).first()
        if row is None:
            return False
        if disk_free_gb() < MIN_FREE_GB:
            row.error = f"磁盘剩余不足 {MIN_FREE_GB} GB，等待空间"
            return False
        row.status, row.error, row.updated_at = "downloading", None, utcnow()
        rid, url = row.id, row.url
    dest_dir = get_settings().recordings_dir / "local_uploads"
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = None
    try:
        path, title = _fetch(rid, url, dest_dir)
        path = to_standard_mp4(path)
        info = ffprobe(path, timeout=180)
        if not info.has_video or not info.has_audio or info.duration_us < 2 * US:
            raise RuntimeError("下载到的文件不是同时有画面和声音的视频")
        with session_scope() as db:
            r = db.get(LibraryDownload, rid)
            if r.status == "canceled":
                raise Cancelled()
            sess = U.add_library_item(db, path, info.duration_us, f"{title}{path.suffix}")
            r.status, r.progress, r.title, r.session_id, r.updated_at = "done", 1.0, title, sess.id, utcnow()
        log.info("download %s done: %s", rid, title)
    except Cancelled:
        if path is not None:
            path.unlink(missing_ok=True)
        log.info("download %s canceled", rid)
    except Exception as e:  # noqa: BLE001 - every failure is shown on the row
        if path is not None:
            path.unlink(missing_ok=True)
        msg = str(e).replace("\x1b[0;31m", "").replace("\x1b[0m", "")
        if isinstance(e, FFmpegError):
            msg = f"无法读取下载的视频：{msg}"
        with session_scope() as db:
            r = db.get(LibraryDownload, rid)
            if r.status != "canceled":
                r.status, r.error, r.updated_at = "failed", msg[:500], utcnow()
        log.warning("download %s failed: %s", rid, msg[:200])
    for leftover in dest_dir.glob("dl_*.part"):
        if time.time() - leftover.stat().st_mtime > 6 * 3600:
            leftover.unlink(missing_ok=True)
    return True
