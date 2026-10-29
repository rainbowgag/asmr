"""Template JSON schema (plan section 13, "模板 JSON 最小字段")."""
from __future__ import annotations

import math
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

SCHEMA_VERSION = 1
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _finite(*vals: float) -> None:
    for v in vals:
        if not math.isfinite(v):
            raise ValueError("coordinates must be finite numbers")


class Canvas(BaseModel):
    width: int = 1920
    height: int = 1080

    @model_validator(mode="after")
    def _chk(self):
        if not (16 <= self.width <= 7680 and 16 <= self.height <= 4320):
            raise ValueError("canvas size out of range")
        self.width -= self.width % 2
        self.height -= self.height % 2
        return self


class Background(BaseModel):
    asset_id: int | None = None
    fit: Literal["cover", "contain"] = "cover"
    color: str = "#000000"

    @field_validator("color")
    @classmethod
    def _color(cls, v: str) -> str:
        if not _COLOR.match(v):
            raise ValueError("color must look like #RRGGBB")
        return v.lower()


class CropRect(BaseModel):
    x: float
    y: float
    w: float
    h: float

    @model_validator(mode="after")
    def _chk(self):
        _finite(self.x, self.y, self.w, self.h)
        if self.w <= 0 or self.h <= 0:
            raise ValueError("crop must have positive size")
        return self


class Video(BaseModel):
    source_width: int
    source_height: int
    crop_source_px: CropRect
    x: float
    y: float
    width: float
    height: float
    keep_aspect: bool = True

    @model_validator(mode="after")
    def _chk(self):
        _finite(self.x, self.y, self.width, self.height)
        if self.source_width <= 0 or self.source_height <= 0:
            raise ValueError("source size must be positive")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("video box must have positive size")
        # A crop that sticks out of the frame is pulled back inside instead of
        # being refused (zooming in by hand often overshoots the edge).
        c = self.crop_source_px
        sw, sh = float(self.source_width), float(self.source_height)
        c.w = min(c.w, sw)
        c.h = min(c.h, sh)
        c.x = min(max(c.x, 0.0), sw - c.w)
        c.y = min(max(c.y, 0.0), sh - c.h)
        if self.keep_aspect:
            a_crop = c.w / c.h
            a_box = self.width / self.height
            if abs(a_crop - a_box) / a_crop > 0.02:
                # keep the box height and centre, follow the crop's shape
                cx = self.x + self.width / 2
                self.width = round(self.height * a_crop, 1)
                self.x = round(cx - self.width / 2, 1)
        return self


class StickerRect(BaseModel):
    x: float
    y: float
    w: float
    h: float

    @model_validator(mode="after")
    def _chk(self):
        _finite(self.x, self.y, self.w, self.h)
        if self.w <= 0 or self.h <= 0:
            raise ValueError("sticker size must be positive")
        return self


class Sticker(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    asset_id: int
    binding: Literal["canvas", "video"] = "canvas"
    rect: StickerRect
    opacity: float = Field(1.0, ge=0.0, le=1.0)
    z_index: int = Field(20, ge=20, le=10000)
    visible: bool = True
    locked: bool = False


class AudioPolicy(BaseModel):
    boundary_fade_ms: int = Field(20, ge=0, le=30)
    keep_stereo: bool = True


class Bgm(BaseModel):
    """Background music: looped to the video length and cut at the end."""
    asset_id: int
    volume: float = Field(0.3, ge=0.0, le=2.0)      # music level relative to the original audio
    fade_out_s: float = Field(3.0, ge=0.0, le=15.0)


class Outro(BaseModel):
    """Video appended to the end of every video made with this template (used for Shorts)."""
    asset_id: int


class Thumbnail(BaseModel):
    prompt: str = ""
    frame_source: Literal["video_crop", "composite"] = "video_crop"
    text_style: dict = Field(default_factory=lambda: {
        "position": "left", "font_size": 96, "color": "#ffffff", "stroke": "#000000", "stroke_width": 6
    })


class TemplateSpec(BaseModel):
    schema_version: int = SCHEMA_VERSION
    canvas: Canvas = Field(default_factory=Canvas)
    background: Background = Field(default_factory=Background)
    video: Video
    stickers: list[Sticker] = Field(default_factory=list, max_length=50)
    audio_policy: AudioPolicy = Field(default_factory=AudioPolicy)
    thumbnail: Thumbnail = Field(default_factory=Thumbnail)
    bgm: Bgm | None = None
    outro: Outro | None = None

    @model_validator(mode="after")
    def _chk(self):
        ids = [s.id for s in self.stickers]
        if len(ids) != len(set(ids)):
            raise ValueError("sticker ids must be unique")
        if self.video.width > self.canvas.width * 4 or self.video.height > self.canvas.height * 4:
            raise ValueError("video box unreasonably large")
        return self

    def asset_ids(self) -> set[int]:
        ids = {s.asset_id for s in self.stickers}
        if self.background.asset_id:
            ids.add(self.background.asset_id)
        if self.bgm:
            ids.add(self.bgm.asset_id)
        if self.outro:
            ids.add(self.outro.asset_id)
        return ids


def default_template(src_w: int = 1080, src_h: int = 1920, portrait: bool = False) -> dict:
    """Landscape (1920x1080, long videos): the live stream centred, full height.
    Portrait (1080x1920, Shorts): the live stream fills the canvas height."""
    cw, ch = (1080, 1920) if portrait else (1920, 1080)
    box_h = ch
    box_w = round(src_w / src_h * box_h)
    box_w -= box_w % 2
    spec = TemplateSpec(
        canvas=Canvas(width=cw, height=ch),
        video=Video(source_width=src_w, source_height=src_h,
                    crop_source_px=CropRect(x=0, y=0, w=src_w, h=src_h),
                    x=(cw - box_w) / 2, y=0, width=box_w, height=box_h),
    )
    return spec.model_dump()
