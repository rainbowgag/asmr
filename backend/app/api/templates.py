"""Assets (backgrounds/stickers) and versioned templates with real-render previews."""
from __future__ import annotations

import hashlib
import io
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, UploadFile
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..core.geometry import LayoutError, resolve_layout
from ..core.template_schema import TemplateSpec, default_template
from ..db import get_db, utcnow
from ..media.ffmpeg import FFmpegError, ffprobe, run_ffmpeg
from ..media.render import EncodeParams, Part, build_part_args, render_preview_frame
from ..models import Asset, LiveSource, MediaFile, RecordingSession, Template, TemplateVersion, User
from . import serializers as ser
from .deps import APIError, audit, current_user
from .files import ranged_file, safe_child

router = APIRouter(prefix="/api/v1", tags=["templates"])
US = 1_000_000
MAX_IMAGE_BYTES = 20 * 1024 * 1024
ALLOWED_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}


# --------------------------------------------------------------- assets ---
@router.post("/assets")
async def upload_asset(file: UploadFile = File(...), kind: str = Form("sticker"),
                       db: Session = Depends(get_db), u: User = Depends(current_user)):
    if kind not in ("background", "sticker", "music", "outro", "cover_ref"):
        raise APIError(422, "invalid", "kind 只能是 background、sticker、music、outro 或 cover_ref")
    if kind == "music":
        return await _upload_music(file, db, u)
    if kind == "outro":
        return await _upload_outro(file, db, u)
    data = await file.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise APIError(413, "too_large", "图片不能超过 20MB")
    head = data[:512].lstrip().lower()
    if head.startswith(b"<svg") or b"<svg" in head[:200] or head.startswith(b"<?xml"):
        raise APIError(422, "bad_type", "不支持 SVG，请上传 PNG / JPG / WEBP")
    try:
        im = Image.open(io.BytesIO(data))
        im.verify()   # checks the file signature and structure
        im = Image.open(io.BytesIO(data))
        fmt = im.format
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise APIError(422, "bad_type", "无法识别的图片文件")
    if fmt not in ALLOWED_FORMATS:
        raise APIError(422, "bad_type", "只支持 PNG / JPG / WEBP")
    if im.width > 8000 or im.height > 8000 or im.width < 8 or im.height < 8:
        raise APIError(422, "bad_size", "图片尺寸需在 8 到 8000 像素之间")
    has_alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
    # normalise: always store PNG (keeps alpha, strips metadata) so FFmpeg reads it reliably
    out_im = im.convert("RGBA" if has_alpha else "RGB")
    buf = io.BytesIO()
    out_im.save(buf, "PNG", optimize=False)
    png = buf.getvalue()
    d = get_settings().assets_dir
    d.mkdir(parents=True, exist_ok=True)
    name = f"{kind}_{uuid.uuid4().hex[:16]}.png"
    (d / name).write_bytes(png)
    a = Asset(kind=kind, filename=(file.filename or name)[:255], path=str(d / name), mime="image/png",
              width=im.width, height=im.height, size=len(png), sha256=hashlib.sha256(png).hexdigest(),
              has_alpha=has_alpha)
    db.add(a)
    audit(db, u, "asset", "-", "upload", {"filename": file.filename, "kind": kind})
    db.commit()
    return ser.asset(a)


MAX_AUDIO_BYTES = 200 * 1024 * 1024
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}


async def _upload_music(file: UploadFile, db: Session, u: User):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in AUDIO_EXT:
        raise APIError(422, "bad_type", "只支持 MP3 / M4A / AAC / WAV / FLAC / OGG / OPUS 音频")
    d = get_settings().assets_dir
    d.mkdir(parents=True, exist_ok=True)
    name = f"music_{uuid.uuid4().hex[:16]}{ext}"
    dest = d / name
    h, size = hashlib.sha256(), 0
    with open(dest, "wb") as out:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_AUDIO_BYTES:
                out.close()
                dest.unlink(missing_ok=True)
                raise APIError(413, "too_large", "音频不能超过 200MB")
            h.update(chunk)
            out.write(chunk)
    try:
        info = ffprobe(dest)
    except FFmpegError:
        dest.unlink(missing_ok=True)
        raise APIError(422, "bad_type", "无法识别的音频文件")
    dur = info.duration_us / 1_000_000
    if not info.has_audio or dur < 1:
        dest.unlink(missing_ok=True)
        raise APIError(422, "bad_type", "文件里没有可用的音频（或时长不足 1 秒）")
    a = Asset(kind="music", filename=(file.filename or name)[:255], path=str(dest), mime=f"audio/{ext[1:]}",
              size=size, sha256=h.hexdigest(), has_alpha=False, duration_ms=int(dur * 1000))
    db.add(a)
    audit(db, u, "asset", "-", "upload", {"filename": file.filename, "kind": "music"})
    db.commit()
    return ser.asset(a)


VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}
MAX_OUTRO_S = 30


async def _upload_outro(file: UploadFile, db: Session, u: User):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in VIDEO_EXT:
        raise APIError(422, "bad_type", "片尾只支持 MP4 / MOV / M4V / MKV / WEBM 视频")
    d = get_settings().assets_dir
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"outro_{uuid.uuid4().hex[:16]}{ext}"
    h, size = hashlib.sha256(), 0
    with open(dest, "wb") as out:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_AUDIO_BYTES:
                out.close()
                dest.unlink(missing_ok=True)
                raise APIError(413, "too_large", "片尾视频不能超过 200MB")
            h.update(chunk)
            out.write(chunk)
    try:
        info = ffprobe(dest)
    except FFmpegError:
        dest.unlink(missing_ok=True)
        raise APIError(422, "bad_type", "无法识别的视频文件")
    dur = info.duration_us / 1_000_000
    if not info.has_video or dur < 0.5 or dur > MAX_OUTRO_S:
        dest.unlink(missing_ok=True)
        raise APIError(422, "bad_type", f"片尾需要是 0.5–{MAX_OUTRO_S} 秒的视频（当前 {dur:.1f} 秒）")
    a = Asset(kind="outro", filename=(file.filename or dest.name)[:255], path=str(dest), mime=f"video/{ext[1:]}",
              width=info.width, height=info.height, size=size, sha256=h.hexdigest(), has_alpha=False,
              duration_ms=int(dur * 1000))
    db.add(a)
    audit(db, u, "asset", "-", "upload", {"filename": file.filename, "kind": "outro"})
    db.commit()
    return ser.asset(a)


@router.get("/assets")
def list_assets(kind: str | None = None, db: Session = Depends(get_db), u: User = Depends(current_user)):
    q = select(Asset).where(Asset.deleted_at.is_(None), Asset.kind.in_(["background", "sticker", "music", "outro", "cover_ref"]))
    if kind:
        q = q.where(Asset.kind == kind)
    return {"items": [ser.asset(a) for a in db.scalars(q.order_by(Asset.id.desc()))]}


@router.get("/assets/{aid}/content")
def asset_content(aid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    a = db.get(Asset, aid)
    if a is None or a.deleted_at is not None:
        raise APIError(404, "not_found", "素材不存在")
    return ranged_file(a.path, a.mime)


@router.delete("/assets/{aid}")
def delete_asset(aid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    a = db.get(Asset, aid)
    if a is None or a.deleted_at is not None:
        raise APIError(404, "not_found", "素材不存在")
    # still referenced by any template version (versions are immutable and may be used by jobs)?
    for tv in db.scalars(select(TemplateVersion)):
        if aid in TemplateSpec(**tv.spec).asset_ids():
            raise APIError(409, "in_use", "素材仍被模板版本引用，不能删除")
    a.deleted_at = utcnow()
    audit(db, u, "asset", aid, "delete")
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------ templates ---
class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    spec: dict | None = None
    orientation: str = Field("landscape", pattern="^(landscape|portrait)$")   # portrait = Shorts
    upload_id: int | None = None       # size the template for this library video
    shorts: bool = False               # with upload_id: a portrait Shorts template for that video


class VersionIn(BaseModel):
    spec: dict
    note: str = Field("", max_length=255)


def _validate_spec(db: Session, spec: dict) -> dict:
    try:
        s = TemplateSpec(**spec)
    except ValidationError as e:
        raise APIError(422, "invalid_template", "模板参数不正确：" + "；".join(
            f"{'.'.join(str(x) for x in er['loc'])}: {er['msg']}" for er in e.errors()[:5]))
    for aid in s.asset_ids():
        a = db.get(Asset, aid)
        if a is None or a.deleted_at is not None:
            raise APIError(422, "asset_missing", f"素材 #{aid} 不存在")
    data = s.model_dump()
    try:
        resolve_layout(data, s.video.source_width, s.video.source_height)
    except LayoutError as e:
        raise APIError(422, "invalid_template", str(e))
    return data


def _current(db: Session, t: Template) -> tuple[dict | None, int | None]:
    if not t.current_version_id:
        return None, None
    tv = db.get(TemplateVersion, t.current_version_id)
    return (tv.spec, tv.version) if tv else (None, None)


@router.get("/templates")
def list_templates(db: Session = Depends(get_db), u: User = Depends(current_user)):
    out = []
    for t in db.scalars(select(Template).where(Template.archived.is_(False)).order_by(Template.id)):
        spec, ver = _current(db, t)
        out.append(ser.template(t, spec, ver))
    return {"items": out}


@router.post("/templates")
def create_template(body: TemplateIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    base = None
    if body.upload_id and not body.spec:
        mf = db.scalar(select(MediaFile).where(MediaFile.session_id == body.upload_id, MediaFile.status == "ok").limit(1))
        if mf is None or not mf.width or not mf.height:
            raise APIError(404, "no_media", "这个视频还在检查中或文件不存在")
        # a landscape video gets a landscape canvas, a portrait one a portrait (Shorts) canvas;
        # a Shorts template is always portrait (a landscape frame fills its height, the sides are cut)
        base = default_template(mf.width, mf.height, portrait=body.shorts or mf.height > mf.width)
    spec = _validate_spec(db, body.spec or base or default_template(portrait=body.orientation == "portrait"))
    t = Template(name=body.name)
    db.add(t)
    db.flush()
    tv = TemplateVersion(template_id=t.id, version=1, spec=spec, note="初始版本")
    db.add(tv)
    db.flush()
    t.current_version_id = tv.id
    if body.upload_id and base is not None:
        # made for this library video: it is published with this template from now on
        sess = db.get(RecordingSession, body.upload_id)
        if body.shorts:
            if not settings_store.get(db, "library_shorts").get("template_id"):
                settings_store.put(db, "library_shorts", {"template_id": t.id})
        elif sess is not None and sess.is_upload:
            sess.upload_template_id = t.id
    audit(db, u, "template", t.id, "create", {"name": body.name})
    db.commit()
    return ser.template(t, spec, 1)


@router.get("/templates/{tid}")
def get_template(tid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    t = db.get(Template, tid)
    if t is None:
        raise APIError(404, "not_found", "模板不存在")
    spec, ver = _current(db, t)
    versions = [{"id": v.id, "version": v.version, "note": v.note, "created_at": ser.iso(v.created_at)}
                for v in db.scalars(select(TemplateVersion).where(TemplateVersion.template_id == tid)
                                    .order_by(TemplateVersion.version.desc()))]
    return {**ser.template(t, spec, ver), "versions": versions}


@router.put("/templates/{tid}")
def rename_template(tid: int, body: TemplateIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    t = db.get(Template, tid)
    if t is None:
        raise APIError(404, "not_found", "模板不存在")
    t.name = body.name
    db.commit()
    spec, ver = _current(db, t)
    return ser.template(t, spec, ver)


@router.delete("/templates/{tid}")
def delete_template(tid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Archive a template.  Its versions stay so finished/running jobs keep
    their exact layout; it disappears from the editor and the source picker."""
    t = db.get(Template, tid)
    if t is None or t.archived:
        raise APIError(404, "not_found", "模板不存在")
    users = db.scalars(select(LiveSource).where((LiveSource.template_id == tid) | (LiveSource.short_template_id == tid),
                                                LiveSource.deleted_at.is_(None))).all()
    if users:
        names = "、".join((x.display_name or x.room_id) for x in users[:5])
        raise APIError(409, "in_use", f"直播源「{names}」正在使用这个模板，请先给它换一个模板再删除")
    if settings_store.get(db, "uploads").get("template_id") == tid:
        raise APIError(409, "in_use", "“本地上传”正在使用这个模板，请先在本地上传页面换一个模板再删除")
    if settings_store.get(db, "library_shorts").get("template_id") == tid:
        raise APIError(409, "in_use", "“本地视频自动做 Shorts”正在使用这个模板，请先在本地上传页面换一个模板再删除")
    t.archived = True
    audit(db, u, "template", tid, "delete", {"name": t.name})
    db.commit()
    return {"ok": True}


@router.post("/templates/{tid}/versions")
def save_version(tid: int, body: VersionIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Saving creates a new immutable version; running jobs keep the version they froze."""
    t = db.get(Template, tid, with_for_update=True)
    if t is None:
        raise APIError(404, "not_found", "模板不存在")
    spec = _validate_spec(db, body.spec)
    nxt = (db.scalar(select(func.max(TemplateVersion.version)).where(TemplateVersion.template_id == tid)) or 0) + 1
    tv = TemplateVersion(template_id=tid, version=nxt, spec=spec, note=body.note or None)
    db.add(tv)
    db.flush()
    t.current_version_id = tv.id
    audit(db, u, "template", tid, "save_version", {"version": nxt})
    db.commit()
    return ser.template(t, spec, nxt)


@router.get("/templates/{tid}/versions/{vid}")
def get_version(tid: int, vid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    tv = db.get(TemplateVersion, vid)
    if tv is None or tv.template_id != tid:
        raise APIError(404, "not_found", "版本不存在")
    return {"id": tv.id, "version": tv.version, "spec": tv.spec, "note": tv.note, "created_at": ser.iso(tv.created_at)}


@router.post("/templates/{tid}/versions/{vid}/restore")
def restore_version(tid: int, vid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    tv = db.get(TemplateVersion, vid)
    if tv is None or tv.template_id != tid:
        raise APIError(404, "not_found", "版本不存在")
    return save_version(tid, VersionIn(spec=tv.spec, note=f"恢复自 v{tv.version}"), db, u)


# -------------------------------------------------------------- previews ---
class PreviewIn(BaseModel):
    spec: dict
    source_id: int | None = None
    upload_id: int | None = None       # a local-library video (its recording session id)
    at_s: float = Field(10.0, ge=0)
    seconds: float = Field(10.0, ge=1, le=10)


def _preview_inputs(db: Session, body: PreviewIn):
    spec = _validate_spec(db, body.spec)
    q = select(MediaFile).where(MediaFile.status == "ok")
    if body.upload_id:
        q = q.where(MediaFile.session_id == body.upload_id)
    elif body.source_id:
        q = q.where(MediaFile.source_id == body.source_id)
    f = db.scalar(q.order_by(MediaFile.id.desc()).limit(1))
    if f is None:
        raise APIError(404, "no_media", "没有可用于预览的录像；请先录制或上传一段本地录像")
    try:
        layout = resolve_layout(spec, f.width, f.height)
    except LayoutError as e:
        raise APIError(422, "layout", str(e))
    ids = {layout.background_asset_id} | {s.asset_id for s in layout.stickers}
    ids.discard(None)
    paths = {i: db.get(Asset, i).path for i in ids}
    at = min(int(body.at_s * US), max(0, (f.duration_us or 0) - int(body.seconds * US) - US))
    dur = int(body.seconds * US)
    part = Part(0, 0, f.id, f.path, max(0, at), dur, f.session_id, f.session_offset_us + max(0, at), True, True,
                f.width, f.height, f.audio_channels or 2)
    enc = EncodeParams.from_settings(settings_store.get(db, "encode"))
    return spec, layout, paths, part, enc


@router.post("/templates/preview-frame")
def preview_frame(body: PreviewIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Server-side real render of one frame (checks alpha, crop, sticker placement, fonts)."""
    body.seconds = 1.0     # only the frame at at_s is needed: allow picking one near the end
    spec, layout, paths, part, enc = _preview_inputs(db, body)
    part.duration_us = 1_000_000
    out = get_settings().previews_dir / f"tplprev_{uuid.uuid4().hex[:10]}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        render_preview_frame(part, layout, paths, enc, out)
    except FFmpegError as e:
        raise APIError(500, "render_failed", f"预览渲染失败：{e}")
    return {"url": f"/api/v1/system/previews/{out.name}", "layout": layout.as_dict()}


@router.post("/templates/preview-clip")
def preview_clip(body: PreviewIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """10-second trial render with audio, using the real encoder settings."""
    spec, layout, paths, part, enc = _preview_inputs(db, body)
    out = get_settings().previews_dir / f"tplclip_{uuid.uuid4().hex[:10]}.mp4"
    fade = int((spec.get("audio_policy") or {}).get("boundary_fade_ms", 20))
    args = build_part_args(part, layout, paths, enc, fade, str(out.with_suffix(".tmp.mp4")))
    # parts carry PCM; for a browser-playable preview use AAC
    args = [a if a != "pcm_s16le" else "aac" for a in args]
    try:
        run_ffmpeg(args, timeout=300)
        out.with_suffix(".tmp.mp4").rename(out)
    except FFmpegError as e:
        raise APIError(500, "render_failed", f"试渲染失败：{e}")
    return {"url": f"/api/v1/system/previews/{out.name}"}
