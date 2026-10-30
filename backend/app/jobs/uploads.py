"""Local video uploads: every uploaded file becomes one ``kind="upload"`` job.

Uploads hang off one hidden source row (platform "upload") so the rest of the
pipeline -- titles from its content tags, the media worker, reservations,
retention -- works unchanged.  The source is never enabled, so the scheduler
and recorder ignore it and live jobs never pick its material.
"""
from __future__ import annotations

import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store
from ..db import utcnow
from ..models import Channel, Job, LiveSource, MediaFile, RangeReservation, RecordingSession, Template
from . import states as S

UPLOAD_PLATFORM = "upload"
UPLOAD_ROOM = "local"


class UploadError(ValueError):
    pass


def upload_source(db: Session) -> LiveSource:
    """The hidden source all uploads belong to (created on first use), synced with the upload settings."""
    cfg = settings_store.get(db, "uploads")
    src = db.scalar(select(LiveSource).where(LiveSource.platform == UPLOAD_PLATFORM,
                                             LiveSource.room_id == UPLOAD_ROOM))
    if src is None:
        src = LiveSource(platform=UPLOAD_PLATFORM, room_id=UPLOAD_ROOM, url="local://upload", display_name="本地上传",
                         adapter="upload", enabled=False, state="OFFLINE")
        db.add(src)
    ch = effective_channel(db)
    src.channel_id = ch.id if ch is not None else None
    src.content_tags_ja = list(cfg.get("content_tags_ja") or [])
    src.content_tags_en = list(cfg.get("content_tags_en") or [])
    src.description = cfg.get("description") or ""
    db.flush()
    return src


def effective_channel(db: Session) -> Channel | None:
    """The channel uploads go to: the one chosen on the upload page, or -- when none is
    chosen -- the only enabled, authorised channel (the common single-channel setup)."""
    cfg = settings_store.get(db, "uploads")
    if cfg.get("channel_id"):
        return db.get(Channel, cfg["channel_id"])
    usable = db.scalars(select(Channel).where(Channel.enabled.is_(True), Channel.auth_status == "ok")).all()
    return usable[0] if len(usable) == 1 else None


def check_target(db: Session, use_template: bool, template_id: int | None) -> tuple[Channel, int | None]:
    """Channel and template version an upload would be published with."""
    cfg = settings_store.get(db, "uploads")
    ch = effective_channel(db)
    if ch is None or not ch.enabled:
        raise UploadError("请先在“本地上传”页面选择发布频道（频道需已授权并启用）")
    if not use_template:
        return ch, None
    tpl = db.get(Template, template_id or cfg.get("template_id") or 0)
    if tpl is None or tpl.archived or not tpl.current_version_id:
        raise UploadError("选择了“使用模板”，但没有可用的模板；请先选择模板或关闭“使用模板”")
    return ch, tpl.current_version_id


def create_upload_job(db: Session, path: Path, duration_us: int, filename: str, *, use_template: bool,
                      template_id: int | None, remove_speech: bool, title: str = "") -> Job:
    """Register an already stored, probed file and queue its job.

    The whole file is reserved for the job at once, so retention never deletes
    it while the job waits for its publishing day."""
    ch, tv_id = check_target(db, use_template, template_id)
    src = upload_source(db)
    cfg = settings_store.get(db, "uploads")
    all_settings = settings_store.get_all(db)
    now = utcnow()
    sess = RecordingSession(source_id=src.id, live_key=f"upload-{uuid.uuid4().hex[:10]}", started_at=now,
                            ended_at=now, status="ended", run_count=1, is_upload=True, title=filename[:250])
    db.add(sess)
    db.flush()
    db.add(MediaFile(source_id=src.id, session_id=sess.id, run_no=0, seq=0, path=str(path), session_offset_us=0,
                     duration_us=duration_us, status="closed", closed_at=now,
                     vad_status="pending" if remove_speech else "skipped"))
    snap = {k: all_settings[k] for k in ("pipeline", "encode", "qc", "vad", "title")}
    snap["source"] = {"content_tags_ja": src.content_tags_ja, "content_tags_en": src.content_tags_en}
    snap["upload"] = {"session_id": sess.id, "filename": filename, "title": title.strip()[:100],
                      "title_mode": cfg.get("title_mode", "ai"), "use_template": use_template,
                      "remove_speech": remove_speech, "min_piece_seconds": cfg.get("min_piece_seconds", 3),
                      "min_total_seconds": cfg.get("min_total_seconds", 30)}
    job = Job(source_id=src.id, channel_id=ch.id, kind="upload", stage=S.WAITING_MATERIAL, template_version_id=tv_id,
              config_snapshot=snap, output={}, priority=80)
    db.add(job)
    db.flush()
    db.add(RangeReservation(job_id=job.id, source_id=src.id, session_id=sess.id, start_us=0, end_us=duration_us,
                            timeline_order=0, state="reserved"))
    db.flush()
    return job
