"""Template coordinate conversion shared by the renderer and the web editor.

The web editor has a line-for-line port of this module in
``frontend/js/geometry.js``; both are checked against the same vectors in
``backend/tests/geometry_vectors.json``.  Change both together.

Coordinate systems
  * canvas px: final output pixels, origin top-left (1920x1080 by default)
  * source px: pixels of the original recording (for the crop rectangle)
  * video-normalised (u, v, w, h): fractions of the displayed video box, used
    by stickers bound to the video ("binding": "video")
"""
from __future__ import annotations

from dataclasses import dataclass
import math


class LayoutError(ValueError):
    """Template cannot be applied to the given source (needs user action)."""


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    w: float
    h: float

    @property
    def x2(self) -> float:
        return self.x + self.w

    @property
    def y2(self) -> float:
        return self.y + self.h

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


@dataclass(frozen=True)
class IRect:
    """Integer rectangle ready for FFmpeg."""
    x: int
    y: int
    w: int
    h: int

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


def even(v: float) -> int:
    """Round to the nearest even integer, minimum 2 (libx264 + yuv420p)."""
    n = int(math.floor(v / 2.0 + 0.5)) * 2
    return max(2, n)


def rnd(v: float) -> int:
    return int(math.floor(v + 0.5))


def migrate_crop(crop: Rect, tpl_src_w: int, tpl_src_h: int, src_w: int, src_h: int,
                 tolerance: float = 0.01, adapt: bool = False) -> Rect:
    """Map a crop drawn on a ``tpl_src_w x tpl_src_h`` source onto a new size.

    Same aspect ratio (within ``tolerance``): scale proportionally.
    Different aspect ratio: raise LayoutError (the user must re-check the crop), or with
    ``adapt`` (live recordings, whose picture the broadcaster may change at any time) keep
    the crop's shape -- so the output is never stretched -- at the same size relative to the
    picture height where it fits (smaller where it does not), centred on the same relative
    point and moved inside the picture.
    """
    if tpl_src_w <= 0 or tpl_src_h <= 0 or src_w <= 0 or src_h <= 0:
        raise LayoutError("invalid source size")
    if tpl_src_w == src_w and tpl_src_h == src_h:
        return crop
    a1 = tpl_src_w / tpl_src_h
    a2 = src_w / src_h
    if abs(a1 - a2) / a1 > tolerance and adapt:
        if crop.w <= 0 or crop.h <= 0:
            raise LayoutError("crop rectangle is empty")
        sy = src_h / tpl_src_h
        s = min(sy, src_w / crop.w, src_h / crop.h)
        w, h = crop.w * s, crop.h * s
        cx = (crop.x + crop.w / 2) * src_w / tpl_src_w
        cy = (crop.y + crop.h / 2) * sy
        x = max(0.0, min(cx - w / 2, src_w - w))
        y = max(0.0, min(cy - h / 2, src_h - h))
        return Rect(x, y, w, h)
    if abs(a1 - a2) / a1 > tolerance:
        raise LayoutError(
            f"模板是按 {tpl_src_w}×{tpl_src_h} 的画面做的，这个素材是 {src_w}×{src_h}，画面比例不同，需要按新画面重新调整模板"
        )
    sx, sy = src_w / tpl_src_w, src_h / tpl_src_h
    return Rect(crop.x * sx, crop.y * sy, crop.w * sx, crop.h * sy)


def clamp_crop(crop: Rect, src_w: int, src_h: int) -> IRect:
    """Integer, even-sized crop rectangle fully inside the source frame."""
    x = max(0, min(rnd(crop.x), src_w - 2))
    y = max(0, min(rnd(crop.y), src_h - 2))
    w = min(even(crop.w), src_w - x)
    h = min(even(crop.h), src_h - y)
    w -= w % 2
    h -= h % 2
    if w < 2 or h < 2:
        raise LayoutError("crop rectangle is empty")
    return IRect(x, y, w, h)


def video_sticker_to_canvas(video_box: Rect, u: float, v: float, w: float, h: float) -> Rect:
    """Normalised video-bound sticker -> canvas rectangle (before clipping)."""
    return Rect(video_box.x + u * video_box.w,
                video_box.y + v * video_box.h,
                w * video_box.w,
                h * video_box.h)


def canvas_to_video_sticker(video_box: Rect, r: Rect) -> tuple[float, float, float, float]:
    """Inverse of :func:`video_sticker_to_canvas`."""
    if video_box.w <= 0 or video_box.h <= 0:
        raise LayoutError("video box is empty")
    return ((r.x - video_box.x) / video_box.w,
            (r.y - video_box.y) / video_box.h,
            r.w / video_box.w,
            r.h / video_box.h)


def display_to_canvas(px: float, py: float, display_w: float, canvas_w: int = 1920) -> tuple[float, float]:
    """Browser display coordinates -> canvas pixels (uniform scale)."""
    s = canvas_w / display_w
    return px * s, py * s


def intersect(a: Rect, b: Rect) -> Rect | None:
    x1, y1 = max(a.x, b.x), max(a.y, b.y)
    x2, y2 = min(a.x2, b.x2), min(a.y2, b.y2)
    if x2 <= x1 or y2 <= y1:
        return None
    return Rect(x1, y1, x2 - x1, y2 - y1)


@dataclass(frozen=True)
class StickerPlacement:
    """Concrete overlay instruction for one sticker."""
    asset_id: int
    # scaled full-sticker size (canvas px)
    scale_w: int
    scale_h: int
    # crop applied after scaling (to clip to the video box); None = no crop
    crop: IRect | None
    # final top-left position on canvas
    x: int
    y: int
    opacity: float
    z: int


def place_sticker(rect: Rect, clip: Rect | None, asset_id: int, opacity: float, z: int,
                  canvas_w: int, canvas_h: int) -> StickerPlacement | None:
    """Compute overlay parameters.  Returns None if nothing is visible."""
    sw, sh = max(1, rnd(rect.w)), max(1, rnd(rect.h))
    sx, sy = rnd(rect.x), rnd(rect.y)
    vis = Rect(sx, sy, sw, sh)
    canvas = Rect(0, 0, canvas_w, canvas_h)
    vis = intersect(vis, canvas)
    if vis is None:
        return None
    if clip is not None:
        clip_i = Rect(rnd(clip.x), rnd(clip.y), rnd(clip.w), rnd(clip.h))
        vis = intersect(vis, clip_i)
        if vis is None:
            return None
    vx, vy, vw, vh = rnd(vis.x), rnd(vis.y), rnd(vis.w), rnd(vis.h)
    if vw < 1 or vh < 1:
        return None
    crop = None
    if (vx, vy, vw, vh) != (sx, sy, sw, sh):
        crop = IRect(vx - sx, vy - sy, vw, vh)
    return StickerPlacement(asset_id=asset_id, scale_w=sw, scale_h=sh, crop=crop,
                            x=vx, y=vy, opacity=opacity, z=z)


@dataclass(frozen=True)
class Layout:
    canvas_w: int
    canvas_h: int
    background_asset_id: int | None
    background_fit: str
    background_color: str
    crop: IRect               # in source px
    video: IRect              # on canvas, even sized
    stickers: list[StickerPlacement]

    def as_dict(self) -> dict:
        return {
            "canvas": {"w": self.canvas_w, "h": self.canvas_h},
            "background": {"asset_id": self.background_asset_id, "fit": self.background_fit,
                           "color": self.background_color},
            "crop": self.crop.as_dict(),
            "video": self.video.as_dict(),
            "stickers": [
                {"asset_id": s.asset_id, "scale_w": s.scale_w, "scale_h": s.scale_h,
                 "crop": s.crop.as_dict() if s.crop else None, "x": s.x, "y": s.y,
                 "opacity": s.opacity, "z": s.z}
                for s in self.stickers
            ],
        }


def resolve_layout(tpl: dict, src_w: int, src_h: int, *, adapt: bool = False) -> Layout:
    """Turn a validated template dict into integer FFmpeg instructions.
    ``adapt``: fit the crop to a picture of another aspect ratio instead of refusing."""
    cw = int(tpl["canvas"]["width"])
    ch = int(tpl["canvas"]["height"])
    bg = tpl.get("background") or {}
    v = tpl["video"]
    c = v["crop_source_px"]
    crop = Rect(c["x"], c["y"], c["w"], c["h"])          # on the picture the template was made on
    # The video box may be enlarged past the canvas (zoom in) or moved partly
    # off it: only the visible part is rendered, and the crop shrinks to match.
    box = Rect(float(v["x"]), float(v["y"]), float(v["width"]), float(v["height"]))
    vis = intersect(box, Rect(0.0, 0.0, float(cw), float(ch)))
    if vis is None or vis.w < 2 or vis.h < 2:
        raise LayoutError("video box is outside the canvas")
    if (vis.x, vis.y, vis.w, vis.h) != (box.x, box.y, box.w, box.h):
        kx, ky = crop.w / box.w, crop.h / box.h
        crop = Rect(crop.x + (vis.x - box.x) * kx, crop.y + (vis.y - box.y) * ky, vis.w * kx, vis.h * ky)
    # then onto this picture (same result as before for the same aspect ratio; with ``adapt``
    # only the part actually shown has to fit a picture of another shape)
    crop = migrate_crop(crop, int(v.get("source_width") or src_w), int(v.get("source_height") or src_h),
                        src_w, src_h, adapt=adapt)
    crop_i = clamp_crop(crop, src_w, src_h)

    vx, vy = rnd(vis.x), rnd(vis.y)
    vw, vh = even(vis.w), even(vis.h)
    while vx + vw > cw:
        vw -= 2
    while vy + vh > ch:
        vh -= 2
    if vw < 2 or vh < 2:
        raise LayoutError("video box is outside the canvas")
    video_box = box if (vis.x, vis.y, vis.w, vis.h) != (box.x, box.y, box.w, box.h) else Rect(vx, vy, vw, vh)

    placements: list[StickerPlacement] = []
    stickers = sorted(tpl.get("stickers") or [], key=lambda s: (int(s.get("z_index", 20)), s.get("id", "")))
    for s in stickers:
        if not s.get("visible", True):
            continue
        r = s["rect"]
        if s.get("binding", "canvas") == "video":
            rect = video_sticker_to_canvas(video_box, r["x"], r["y"], r["w"], r["h"])
            clip = Rect(vx, vy, vw, vh)
        else:
            rect = Rect(r["x"], r["y"], r["w"], r["h"])
            clip = None
        p = place_sticker(rect, clip, int(s["asset_id"]), float(s.get("opacity", 1.0)),
                          int(s.get("z_index", 20)), cw, ch)
        if p is not None:
            placements.append(p)

    return Layout(
        canvas_w=cw, canvas_h=ch,
        background_asset_id=bg.get("asset_id"),
        background_fit=bg.get("fit", "cover"),
        background_color=bg.get("color", "#000000"),
        crop=crop_i,
        video=IRect(vx, vy, vw, vh),
        stickers=placements,
    )
