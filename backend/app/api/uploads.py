"""本地上传：批量上传视频，每个文件生成一个发布任务（可选模板、可选去人声），按每天的时间发布。"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..db import get_db, utcnow
from ..jobs import states as S
from ..jobs import uploads as U
from ..media.ffmpeg import FFmpegError, ffprobe
from ..models import (Channel, Job, MediaFile, Publication, RangeReservation, RecordingSession, Template,
                      TemplateVersion, User)
from . import serializers as ser
from .deps import APIError, audit, current_user

router = APIRouter(prefix="/api/v1/uploads", tags=["uploads"])
US = 1_000_000
VIDEO_EXT = (".mp4", ".mkv", ".ts", ".flv", ".mov", ".m4v", ".webm", ".avi")
_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def _overview(db: Session) -> dict:
    cfg = settings_store.get(db, "uploads")
    channels = [{"id": c.id, "title": c.title, "enabled": c.enabled, "auth_status": c.auth_status}
                for c in db.scalars(select(Channel).order_by(Channel.id))]
    templates = []
    for t in db.scalars(select(Template).where(Template.archived.is_(False)).order_by(Template.id)):
        if t.current_version_id:
            spec = db.get(TemplateVersion, t.current_version_id).spec or {}
            cv = spec.get("canvas") or {}
            templates.append({"id": t.id, "name": t.name, "width": cv.get("width"), "height": cv.get("height")})
    rows = db.scalars(select(Job).where(Job.kind == "upload").order_by(Job.id.desc()).limit(200)).all()
    cn = {c["id"]: c["title"] for c in channels}
    items = []
    for j in rows:
        up = (j.config_snapshot or {}).get("upload") or {}
        items.append({**ser.job(j, "本地上传", cn.get(j.channel_id, "")), "filename": up.get("filename", ""),
                      "use_template": bool(up.get("use_template")), "remove_speech": bool(up.get("remove_speech"))})
    ch = U.effective_channel(db)
    return {"settings": cfg, "channels": channels, "templates": templates, "items": items,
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
async def upload_video(file: UploadFile = File(...), use_template: bool = Form(True), remove_speech: bool = Form(False),
                       template_id: int | None = Form(None), title: str = Form(""),
                       db: Session = Depends(get_db), u: User = Depends(current_user)):
    name = Path(file.filename or "video").name
    ext = Path(name).suffix.lower()
    if ext not in VIDEO_EXT:
        raise APIError(422, "bad_type", "只支持 " + " / ".join(e[1:] for e in VIDEO_EXT) + " 视频")
    try:
        U.check_target(db, use_template, template_id)     # fail before receiving gigabytes
    except U.UploadError as e:
        raise APIError(422, "not_ready", str(e))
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
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if not info.has_video or not info.has_audio or info.duration_us < 2 * US:
        tmp.unlink(missing_ok=True)
        raise APIError(422, "bad_media", "视频必须同时包含画面和声音，且长于 2 秒")
    tmp.rename(dest)
    stem = Path(name).stem
    if not title and settings_store.get(db, "uploads").get("title_mode") == "filename":
        title = stem
    try:
        job = U.create_upload_job(db, dest, info.duration_us, name, use_template=use_template,
                                  template_id=template_id, remove_speech=remove_speech, title=title)
    except U.UploadError as e:
        dest.unlink(missing_ok=True)
        raise APIError(422, "not_ready", str(e))
    audit(db, u, "job", job.id, "upload_video", {"file": name, "duration_s": round(info.duration_us / US, 1),
                                                   "use_template": use_template, "remove_speech": remove_speech})
    db.commit()
    return {"ok": True, "job_id": job.id, "duration_s": round(info.duration_us / US, 1),
            "width": info.width, "height": info.height}


@router.delete("/{jid}")
def remove(jid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Delete an upload that has not started uploading to YouTube (cancels the job, frees the file)."""
    j = db.get(Job, jid, with_for_update=True)
    if j is None or j.kind != "upload":
        raise APIError(404, "not_found", "上传任务不存在")
    if db.scalar(select(Publication).where(Publication.job_id == jid)) is not None:
        raise APIError(409, "uploaded", "视频已开始上传到 YouTube，只能在任务详情里取消")
    if j.lease_owner:
        raise APIError(409, "running", "任务正在处理中，请稍后再删除")
    j.hold = S.CANCELED
    for r in db.scalars(select(RangeReservation).where(RangeReservation.job_id == jid)):
        r.state = "released"
    sid = ((j.config_snapshot or {}).get("upload") or {}).get("session_id")
    if sid:
        for f in db.scalars(select(MediaFile).where(MediaFile.session_id == sid, MediaFile.status != "deleted")):
            Path(f.path).unlink(missing_ok=True)
            f.status, f.deleted_at = "deleted", utcnow()
        sess = db.get(RecordingSession, sid)
        if sess is not None:
            sess.status = "ended"
    audit(db, u, "job", jid, "delete_upload", {})
    db.commit()
    return {"ok": True}
