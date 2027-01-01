"""One FFmpeg recording run: start_record / stop_record / list_closed_segments.

FFmpeg's segment muxer writes ~15-minute MPEG-TS files (robust to abrupt
termination) and appends a CSV line to ``segments.csv`` each time a file is
*closed*.  That line is our file-close signal; files still being written are
never handed to analysis.
"""
from __future__ import annotations

import csv
import io
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from ..config import get_settings
from ..media.ffmpeg import ffprobe


@dataclass
class ClosedSegment:
    seq: int
    path: Path
    start_us: int     # offset inside this run
    end_us: int


class RecordingProcess:
    def __init__(self, run_dir: Path, stream_url: str, headers: dict, segment_seconds: int = 900):
        self.run_dir = run_dir
        self.stream_url = stream_url
        self.headers = headers
        self.segment_seconds = segment_seconds
        self.proc: subprocess.Popen | None = None
        self.started_at = 0.0
        self._seen: set[str] = set()
        self.log_path = run_dir / "ffmpeg.log"

    @property
    def list_path(self) -> Path:
        return self.run_dir / "segments.csv"

    def build_args(self) -> list[str]:
        s = get_settings()
        hdr = "".join(f"{k}: {v}\r\n" for k, v in self.headers.items() if k.lower() != "user-agent")
        ua = self.headers.get("User-Agent") or self.headers.get("user-agent")
        args = [s.ffmpeg_bin, "-hide_banner", "-nostdin", "-loglevel", "warning"]
        if self.stream_url.startswith("http"):
            args += ["-rw_timeout", "20000000"]
            # Never let FFmpeg reconnect inside an FLV stream: the new connection may count time from
            # another origin, and FFmpeg then drops everything ("invalid dropping") or cuts a file at
            # every key frame.  It exits instead and the recorder starts a clean run within seconds.
            if not urlparse(self.stream_url).path.lower().endswith(".flv"):
                args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
            if ua:
                args += ["-user_agent", ua]
            if hdr:
                args += ["-headers", hdr]
        args += ["-fflags", "+genpts+discardcorrupt", "-i", self.stream_url,
                 "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
                 "-f", "segment", "-segment_time", str(self.segment_seconds),
                 "-segment_format", "mpegts", "-reset_timestamps", "1",
                 "-segment_list", str(self.list_path), "-segment_list_type", "csv",
                 "-segment_list_flags", "+live",
                 str(self.run_dir / "seg_%05d.ts")]
        return args

    def start_record(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(self.build_args(), stdout=subprocess.DEVNULL, stderr=log,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
        log.close()
        self.started_at = time.time()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def returncode(self) -> int | None:
        return self.proc.poll() if self.proc else None

    def stop_record(self, timeout: float = 20.0) -> None:
        """Ask FFmpeg to finish cleanly (closes the current segment)."""
        if not self.alive():
            return
        assert self.proc is not None
        try:
            os.killpg(self.proc.pid, signal.SIGINT)
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait(timeout=5)
        except ProcessLookupError:
            pass

    def list_closed_segments(self) -> list[ClosedSegment]:
        """New closed segments since the last call."""
        out: list[ClosedSegment] = []
        if not self.list_path.exists():
            return out
        text = self.list_path.read_text(errors="replace")
        for row in csv.reader(io.StringIO(text)):
            if len(row) < 3 or row[0] in self._seen:
                continue
            name = row[0]
            try:
                a, b = float(row[1]), float(row[2])
            except ValueError:
                continue
            p = self.run_dir / name
            if not p.exists():
                continue
            self._seen.add(name)
            seq = int(Path(name).stem.split("_")[-1])
            out.append(ClosedSegment(seq, p, int(a * 1e6), int(b * 1e6)))
        return out

    def recover_unlisted(self, last_end_us: int) -> list[ClosedSegment]:
        """After a crash, files the list never mentioned: keep them if ffprobe can read them."""
        out = []
        cursor = last_end_us
        for p in sorted(self.run_dir.glob("seg_*.ts")):
            if p.name in self._seen:
                continue
            try:
                info = ffprobe(p, timeout=60)
            except Exception:
                continue
            if info.duration_us < 1_000_000:
                continue
            self._seen.add(p.name)
            seq = int(p.stem.split("_")[-1])
            out.append(ClosedSegment(seq, p, cursor, cursor + info.duration_us))
            cursor += info.duration_us
        return out

    def stderr_tail(self, n: int = 2000) -> str:
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - n))
                return f.read().decode(errors="replace")
        except OSError:
            return ""
