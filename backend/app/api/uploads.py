"""本地素材库：上传视频进素材库，再批量选择发布（可选模板、去人声、发布方式、每天几点几条）。"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..core.geometry import LayoutError, resolve_layout
from ..db import get_db
from ..jobs import states as S
from ..jobs import uploads as U
from ..media.ffmpeg import FFmpegError, ffprobe, run_ffmpeg
from ..models import Channel, Job, MediaFile, RecordingSession, Template, TemplateVersion, User
from . import serializers as ser
from .deps import APIError, audit, current_user
from .files import frame_png_response

router = APIRouter(prefix="/api/v1/uploads", tags=["uploads"])
US = 1_000_000
VIDEO_EXT = (".mp4", ".mkv", ".ts", ".flv", ".mov", ".m4v", ".webm", ".avi")
_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def _templates(db: Session) -> list[dict]:
    out = []
    for t in db.scalars(select(Template).where(Template.archived.is_(False)).order_by(Template.id)):
        if t.current_version_id:
            spec = db.get(TemplateVersion, t.current_version_id).spec or {}
            cv = spec.get("canvas") or {}
            out.append({"id": t.id, "name": t.name, "width": cv.get("width"), "height": cv.get("height")})
    return out


def _item_state(mf: MediaFile | None, job: Job | None) -> str:
    if job is not None:
        if job.stage in S.TERMINAL_STAGES and job.hold is None:
            return "published" if job.stage == S.PUBLISHED else "uploaded_private"
        if job.hold in (S.BLOCKED, S.FAILED, S.UNKNOWN_REMOTE_RESULT):
            return "problem"
        return "publishing"
    if mf is None or mf.status == "deleted":
        return "missing"
    return {"closed": "checking", "bad": "bad"}.get(mf.status, "idle")


def _library(db: Session) -> list[dict]:
    src = U.upload_source_id(db)
    if src is None:
        return []
    sessions = db.scalars(select(RecordingSession).where(RecordingSession.source_id == src,
                                                         RecordingSession.status != "deleted")
                          .order_by(RecordingSession.id.desc()).limit(500)).all()
    media = {f.session_id: f for f in db.scalars(select(MediaFile).where(
        MediaFile.session_id.in_([s.id for s in sessions] or [0])).order_by(MediaFile.seq.desc()))}
    jobs = U.item_jobs(db, [s.id for s in sessions])
    items = []
    for s in sessions:
        mf, jl = media.get(s.id), jobs.get(s.id, [])
        j = U.live_job(jl)
        up = ((j.config_snapshot or {}).get("upload") or {}) if j else {}
        tpl, tsrc = U.item_template(db, s)
        items.append({
            "id": s.id, "filename": s.title, "created_at": ser.iso(s.started_at),
            "duration_s": round((mf.duration_us or 0) / US, 1) if mf else None,
            "width": mf.width if mf else None, "height": mf.height if mf else None,
            "size": mf.size if mf else None, "file_ok": bool(mf and mf.status == "ok"),
            "file_deleted": bool(mf is None or mf.status == "deleted"),
            "state": _item_state(mf, j), "job": ser.job(j) if j else None,
            "template_id": s.upload_template_id if tsrc == "item" else None,
            "template_name": tpl.name if tpl else None, "template_source": tsrc,
            "publish": {k: up.get(k) for k in ("use_template", "template_mode", "remove_speech", "privacy", "per_day",
                                                 "publish_slots")} if j else None,
            "attempts": len(jl)})
    return items


def _overview(db: Session) -> dict:
    cfg = settings_store.get(db, "uploads")
    channels = [{"id": c.id, "title": c.title, "enabled": c.enabled, "auth_status": c.auth_status,
                 "publish_mode": c.publish_mode}
                for c in db.scalars(select(Channel).order_by(Channel.id))]
    ch = U.effective_channel(db)
    dt = U.default_template(db)
    src = U.upload_source_id(db)
    shorts = [ser.job(j) for j in db.scalars(select(Job).where(Job.source_id == src, Job.kind == "short")
                                               .order_by(Job.id.desc()).limit(10))] if src else []
    return {"settings": cfg, "channels": channels, "templates": _templates(db), "items": _library(db),
            "library_shorts": settings_store.get(db, "library_shorts"), "library_shorts_jobs": shorts,
            "auto_run": bool(settings_store.get(db, "auto_run")),
            "default_template": {"id": dt.id, "name": dt.name} if dt else None,
            "effective_channel_id": ch.id if ch is not None and ch.enabled else None,
            "channel_auto": bool(ch is not None and not cfg.get("channel_id")),
            "channel_mode": ch.publish_mode if ch is not None else None,
            "auto_publication": bool(settings_store.get(db, "auto_publication")),
            "ai_ready": bool(settings_store.get(db, "ai_text").get("enabled")
                             and settings_store.get_secret(db, "ai_text_key"))}


@router.get("")
def overview(db: Session = Depends(get_db), u: User = Depends(current_user)):
    return _overview(db)


@router.put("/settings")
def put_settings(value: dict, db: Session = Depends(get_db), u: User = Depends(current_user)):
    allowed = set(settings_store.DEFAULTS["uploads"])
    unknown = set(value) - allowed
    if unknown:
        raise APIError(422, "invalid", f"未知设置项：{', '.join(sorted(unknown))}")
    if value.get("channel_id") is not None and db.get(Channel, int(value["channel_id"])) is None:
        raise APIError(422, "invalid", "频道不存在")
    if value.get("template_id") is not None and db.get(Template, int(value["template_id"])) is None:
        raise APIError(422, "invalid", "模板不存在")
    if "template_mode" in value and value["template_mode"] not in ("item", "fixed", "none"):
        raise APIError(422, "invalid", "模板方式只能是 item / fixed / none")
    if "privacy" in value and value["privacy"] not in U.PRIVACY:
        raise APIError(422, "invalid", "发布方式只能是 scheduled / public / private")
    if "title_mode" in value and value["title_mode"] not in ("ai", "filename"):
        raise APIError(422, "invalid", "标题方式只能是 ai 或 filename")
    if "per_day" in value and not 0 < int(value["per_day"]) <= 20:
        raise APIError(422, "invalid", "每天发布数量必须在 1–20 之间")
    if "publish_slots" in value:
        sl = value["publish_slots"]
        if not isinstance(sl, list) or not sl or any(not _HHMM.fullmatch(str(x)) for x in sl):
            raise APIError(422, "invalid", "发布时间格式应为 HH:MM，至少填一个")
        value["publish_slots"] = sorted(set(sl))
    for k, lo, hi in (("min_piece_seconds", 0.5, 600), ("min_total_seconds", 1, 6 * 3600)):
        if k in value and not lo <= float(value[k]) <= hi:
            raise APIError(422, "invalid", f"{k} 必须在 {lo}–{hi} 之间")
    settings_store.replace(db, "uploads", value)      # None clears the channel / template
    U.upload_source(db)
    audit(db, u, "settings", "uploads", "update", value)
    db.commit()
    return _overview(db)


@router.post("")
async def upload_video(file: UploadFile = File(...), db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Store one video in the local library (publishing is a separate, batch step)."""
    name = Path(file.filename or "video").name
    ext = Path(name).suffix.lower()
    if ext not in VIDEO_EXT:
        raise APIError(422, "bad_type", "只支持 " + " / ".join(e[1:] for e in VIDEO_EXT) + " 视频")
    d = get_settings().recordings_dir / "local_uploads"
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"up_{uuid.uuid4().hex[:12]}{ext}"
    tmp = dest.with_suffix(ext + ".partial")
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = await file.read(8 * 1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        info = ffprobe(tmp, timeout=180)
    except FFmpegError as e:
        tmp.unlink(missing_ok=True)
        raise APIError(422, "bad_media", f"无法读取视频：{e}")
    except BaseException:          # includes the browser cancelling the upload
        tmp.unlink(missing_ok=True)
        raise
    if not info.has_video or not info.has_audio or info.duration_us < 2 * US:
        tmp.unlink(missing_ok=True)
        raise APIError(422, "bad_media", "视频必须同时包含画面和声音，且长于 2 秒")
    tmp.rename(dest)
    sess = U.add_library_item(db, dest, info.duration_us, name)
    audit(db, u, "upload", sess.id, "upload_video", {"file": name, "duration_s": round(info.duration_us / US, 1)})
    db.commit()
    return {"ok": True, "id": sess.id, "duration_s": round(info.duration_us / US, 1),
            "width": info.width, "height": info.height}


class PublishIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)
    channel_id: int | None = None
    template_mode: str | None = Field(None, pattern="^(item|fixed|none)$")   # see jobs.uploads.publish_item
    use_template: bool = False
    template_id: int | None = None
    remove_speech: bool = False
    title_mode: str = Field("ai", pattern="^(ai|filename)$")
    privacy: str = Field("scheduled", pattern="^(scheduled|public|private)$")
    per_day: int = Field(1, ge=1, le=20)
    publish_slots: list[str] = ["20:00"]


@router.post("/publish")
def publish(body: PublishIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Publish the selected library videos: one job each, with these batch options."""
    if not body.publish_slots or any(not _HHMM.fullmatch(x) for x in body.publish_slots):
        raise APIError(422, "invalid", "发布时间格式应为 HH:MM，至少填一个")
    mode = body.template_mode or ("fixed" if body.use_template else "none")
    try:
        U.check_target(db, mode == "fixed", body.template_id, body.channel_id)
    except U.UploadError as e:
        raise APIError(422, "not_ready", str(e))
    opts = {**body.model_dump(exclude={"ids"}), "template_mode": mode}
    opts["publish_slots"] = sorted(set(body.publish_slots))
    results = []
    for sid in body.ids:
        sess = db.get(RecordingSession, sid)
        if sess is None or not sess.is_upload or sess.status == "deleted":
            results.append({"id": sid, "ok": False, "error": "视频不存在"})
            continue
        try:
            with db.begin_nested():
                job = U.publish_item(db, sess, opts)
            results.append({"id": sid, "ok": True, "job_id": job.id})
        except U.UploadError as e:
            results.append({"id": sid, "ok": False, "error": str(e), "filename": sess.title})
    audit(db, u, "upload", ",".join(str(r["id"]) for r in results if r["ok"]), "publish", opts)
    db.commit()
    return {"results": results, "queued": sum(r["ok"] for r in results), **_overview(db)}


class LibraryShortsIn(BaseModel):
    enabled: bool = False
    per_day: int = Field(2, ge=1, le=10)
    clip_seconds: float = Field(18, ge=5, le=60)
    template_id: int | None = None
    channel_id: int | None = None
    publish_slots: list[str] = ["12:00", "18:00"]
    remove_speech: bool = True


@router.put("/shorts")
def set_library_shorts(body: LibraryShortsIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Daily Shorts cut from library videos."""
    if not body.publish_slots or any(not _HHMM.fullmatch(x) for x in body.publish_slots):
        raise APIError(422, "invalid", "发布时间格式应为 HH:MM，至少填一个")
    if body.template_id is not None and U.usable_template(db, body.template_id) is None:
        raise APIError(422, "invalid", "模板不存在")
    if body.channel_id is not None and db.get(Channel, body.channel_id) is None:
        raise APIError(422, "invalid", "频道不存在")
    if body.enabled and body.template_id is None:
        raise APIError(422, "invalid", "请先选择 Shorts 模板（竖屏）")
    value = {**body.model_dump(), "publish_slots": sorted(set(body.publish_slots))}
    settings_store.replace(db, "library_shorts", value)
    audit(db, u, "settings", "library_shorts", "update", value)
    db.commit()
    return _overview(db)


class ItemTemplateIn(BaseModel):
    template_id: int | None = None      # None: use the library default


@router.put("/{sid}/template")
def set_item_template(sid: int, body: ItemTemplateIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Choose the template one library video is published with (per-video mode)."""
    sess = db.get(RecordingSession, sid)
    if sess is None or not sess.is_upload or sess.status == "deleted":
        raise APIError(404, "not_found", "视频不存在")
    if body.template_id is not None:
        tpl = U.usable_template(db, body.template_id)
        if tpl is None:
            raise APIError(422, "invalid", "模板不存在")
        mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sid, MediaFile.status == "ok").limit(1))
        if mf is not None and mf.width and mf.height:
            try:
                resolve_layout(db.get(TemplateVersion, tpl.current_version_id).spec, mf.width, mf.height)
            except LayoutError as e:
                raise APIError(422, "layout", f"{e}：可以点“做模板”按这个视频新建或调整")
    sess.upload_template_id = body.template_id
    audit(db, u, "upload", sid, "set_template", {"template_id": body.template_id})
    db.commit()
    return _overview(db)


@router.post("/{sid}/cancel")
def cancel_publish(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Take a video out of the publishing queue; it stays in the library."""
    try:
        j = U.cancel_item_job(db, sid)
    except U.UploadError as e:
        raise APIError(409, "cannot_cancel", str(e))
    if j is None:
        raise APIError(404, "not_queued", "这个视频不在发布队列里")
    audit(db, u, "job", j.id, "cancel_upload_publish", {"item": sid})
    db.commit()
    return _overview(db)


@router.delete("/{sid}")
def remove(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Delete a library video (and its file).  A queued publish is cancelled first;
    once uploading to YouTube has started it has to be handled in the job instead."""
    sess = db.get(RecordingSession, sid)
    if sess is None or not sess.is_upload or sess.status == "deleted":
        raise APIError(404, "not_found", "视频不存在")
    j = U.live_job(U.item_jobs(db, [sid]).get(sid, []))
    if j is not None and not (j.stage in S.TERMINAL_STAGES and j.hold is None):
        try:
            U.cancel_item_job(db, sid)
        except U.UploadError as e:
            raise APIError(409, "cannot_delete", str(e))
    U.delete_item_files(db, sid)
    sess.status = "deleted"
    audit(db, u, "upload", sid, "delete", {"file": sess.title})
    db.commit()
    return _overview(db)


@router.get("/{sid}/thumb.jpg")
def thumb(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sid, MediaFile.status == "ok").limit(1))
    if mf is None or not Path(mf.path).exists():
        raise APIError(404, "no_media", "视频文件不存在")
    out = Path(mf.path + ".jpg")
    if not out.exists():
        at = min(5.0, (mf.duration_us or 0) / US / 2)
        try:
            run_ffmpeg(["-ss", f"{at:.2f}", "-i", mf.path, "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5",
                        "-update", "1", "-y", str(out)], timeout=60)
        except FFmpegError as e:
            raise APIError(500, "frame_failed", f"截图失败：{e}")
    return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/{sid}/frame")
def frame(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """A full-size frame for the template editor (same contract as /sources/{id}/latest-frame)."""
    mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sid, MediaFile.status == "ok").limit(1))
    if mf is None:
        raise APIError(404, "no_media", "视频还在检查中或文件不存在")
    return frame_png_response(mf.path, min(10 * US, (mf.duration_us or 0) // 2), mf.width, mf.height)
