"""Authenticated file streaming with HTTP Range support."""
from __future__ import annotations

import mimetypes
import os
import re
import uuid
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from ..config import get_settings
from ..media.frames import extract_frame
from .deps import APIError

_RANGE = re.compile(r"bytes=(\d*)-(\d*)")


def ranged_file(path: str | Path, mime: str | None = None, request: Request | None = None):
    p = Path(path)
    if not p.exists():
        raise APIError(404, "not_found", "文件不存在")
    # FileResponse in Starlette >= 0.38 implements Range/If-Range itself
    return FileResponse(p, media_type=mime or mimetypes.guess_type(p.name)[0] or "application/octet-stream",
                        headers={"Cache-Control": "private, max-age=0", "Accept-Ranges": "bytes"})


def safe_child(base: Path, name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,200}", name) or name.startswith("."):
        raise APIError(404, "not_found", "文件不存在")
    p = (base / name).resolve()
    if base.resolve() not in p.parents:
        raise APIError(404, "not_found", "文件不存在")
    return p


def pick_frame_at(duration_us: int | None, at_s: float | None) -> int:
    """Where to grab a preview frame: the requested second (template editor's frame slider),
    clamped inside the file, or 10 s in (half way for shorter files)."""
    dur = int(duration_us or 0)
    if at_s is None:
        return min(10 * 1_000_000, dur // 2)
    return max(0, min(int(at_s * 1_000_000), dur - 500_000))


def frame_png_response(media_path: str, at_us: int, w: int | None, h: int | None,
                       duration_us: int | None = None):
    out = get_settings().previews_dir / f"frame_{uuid.uuid4().hex[:10]}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        extract_frame(media_path, max(0, at_us), out)
    except Exception as e:  # noqa: BLE001
        raise APIError(500, "frame_failed", f"截帧失败：{e}")
    data = out.read_bytes()
    out.unlink(missing_ok=True)
    return Response(content=data, media_type="image/png",
                    headers={"X-Source-Width": str(w or ""), "X-Source-Height": str(h or ""),
                             "X-Duration-S": f"{(duration_us or 0) / 1_000_000:.1f}",
                             "X-At-S": f"{max(0, at_us) / 1_000_000:.1f}",
                             "Cache-Control": "no-store"})
