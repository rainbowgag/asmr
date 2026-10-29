"""Thumbnail composition with Pillow (text overlay, fallback cover, JPEG size cap)."""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps


def cover_resize(im: Image.Image, w: int, h: int) -> Image.Image:
    return ImageOps.fit(im.convert("RGB"), (w, h), method=Image.LANCZOS, centering=(0.5, 0.5))


def _font(path: str | None, size: int) -> ImageFont.ImageFont | None:
    for p in [path, "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
              "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"]:
        if p and Path(p).exists():
            try:
                return ImageFont.truetype(p, size=size, index=0)
            except OSError:
                continue
    return None


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int, max_lines: int = 3) -> list[str]:
    lines, cur = [], ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        trial = cur + ch
        if draw.textlength(trial, font=font) > max_w and cur:
            lines.append(cur)
            cur = ch
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines[:max_lines]


def overlay_text(im: Image.Image, text: str, style: dict, font_path: str | None) -> Image.Image:
    """Short Japanese cover text on the left third, with stroke for legibility."""
    if not text:
        return im
    W, H = im.size
    size = int(style.get("font_size", 96) * W / 1280)
    font = _font(font_path, size)
    if font is None:
        return im   # no CJK font available: keep the image text-free rather than draw tofu
    im = im.copy()
    d = ImageDraw.Draw(im)
    max_w = int(W * 0.42)
    lines = _wrap(d, text, font, max_w)
    line_h = int(size * 1.2)
    total_h = line_h * len(lines)
    pos = style.get("position", "left")
    x0 = int(W * 0.05) if pos == "left" else int(W * 0.53)
    y0 = (H - total_h) // 2
    for i, ln in enumerate(lines):
        d.text((x0, y0 + i * line_h), ln, font=font, fill=style.get("color", "#ffffff"),
               stroke_width=int(style.get("stroke_width", 6) * W / 1280),
               stroke_fill=style.get("stroke", "#000000"))
    return im


def fallback_cover(frame_png: Path, background: Path | None, w: int, h: int) -> Image.Image:
    """Local cover: blurred background (or frame) + the real frame on the right."""
    frame = Image.open(frame_png).convert("RGB")
    if background and background.exists():
        bg = cover_resize(Image.open(background), w, h)
    else:
        bg = cover_resize(frame, w, h).filter(ImageFilter.GaussianBlur(24))
    bg = Image.blend(bg, Image.new("RGB", (w, h), (20, 16, 24)), 0.35)
    target_h = int(h * 0.86)
    scale = target_h / frame.height
    fw = int(frame.width * scale)
    if fw > int(w * 0.55):
        fw = int(w * 0.55)
        scale = fw / frame.width
        target_h = int(frame.height * scale)
    fr = frame.resize((fw, target_h), Image.LANCZOS)
    x = w - fw - int(w * 0.05)
    y = (h - target_h) // 2
    shadow = Image.new("RGBA", (fw + 40, target_h + 40), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle([20, 20, fw + 20, target_h + 20], fill=(0, 0, 0, 140))
    shadow = shadow.filter(ImageFilter.GaussianBlur(12))
    bg = bg.convert("RGBA")
    bg.alpha_composite(shadow, (x - 20, y - 10))
    bg = bg.convert("RGB")
    bg.paste(fr, (x, y))
    return bg


def save_jpeg_capped(im: Image.Image, out: Path, max_bytes: int) -> int:
    im = im.convert("RGB")
    for q in (92, 88, 84, 80, 75, 70, 65, 60, 50, 40):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=q, optimize=True, progressive=True)
        if buf.tell() <= max_bytes:
            out.write_bytes(buf.getvalue())
            return buf.tell()
    # shrink as a last resort
    im = im.resize((im.width * 3 // 4, im.height * 3 // 4), Image.LANCZOS)
    return save_jpeg_capped(im, out, max_bytes)


def compose_final(base_img: Image.Image, text: str, style: dict, font_path: str | None,
                  w: int, h: int, out: Path, max_bytes: int, add_text: bool = True) -> dict:
    im = cover_resize(base_img, w, h)
    if add_text:
        im = overlay_text(im, text, style, font_path)
    size = save_jpeg_capped(im, out, max_bytes)
    return {"path": str(out), "bytes": size, "width": w, "height": h}
