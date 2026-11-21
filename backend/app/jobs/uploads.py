"""Local video library: uploaded files are kept as library items and published
in batches; every published item becomes one ``kind="upload"`` job.

Items hang off one hidden source row (platform "upload") so the rest of the
pipeline -- titles from its content tags, the media worker, reservations --
works unchanged.  The source is never enabled, so the scheduler and recorder
ignore it and live jobs never pick its material.  Retention leaves library
files alone (cleanup.py); they go away when the user deletes them or, if
``uploads.delete_after_publish`` is on, after their video was published.
"""
from __future__ import annotations

import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store
from ..core.geometry import LayoutError, resolve_layout
from ..db import utcnow
from ..models import (Channel, Exclusion, Job, LiveSource, MediaFile, Publication, RangeReservation,
                      RecordingSession, Template, TemplateVersion)
from . import states as S

UPLOAD_PLATFORM = "upload"
UPLOAD_ROOM = "local"
PRIVACY = ("scheduled", "public", "private")
FULL, SHORTS = "full", "shorts"          # RecordingSession.upload_mode
SHORTS_SECONDS = (5, 180)                # YouTube Shorts may be up to 3 minutes
MERGING = "merging"                      # RecordingSession.status while it is being merged (merges.py)
GONE = ("deleted", MERGING)              # not available for publishing / Shorts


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


def upload_source_id(db: Session) -> int | None:
    return db.scalar(select(LiveSource.id).where(LiveSource.platform == UPLOAD_PLATFORM,
                                                 LiveSource.room_id == UPLOAD_ROOM))


def effective_channel(db: Session) -> Channel | None:
    """The channel uploads go to: the one chosen on the upload page, or -- when none is
    chosen -- the only enabled, authorised channel (the common single-channel setup)."""
    cfg = settings_store.get(db, "uploads")
    if cfg.get("channel_id"):
        return db.get(Channel, cfg["channel_id"])
    usable = db.scalars(select(Channel).where(Channel.enabled.is_(True), Channel.auth_status == "ok")).all()
    return usable[0] if len(usable) == 1 else None


def usable_template(db: Session, tid: int | None) -> Template | None:
    t = db.get(Template, tid) if tid else None
    return t if t is not None and not t.archived and t.current_version_id else None


def default_template(db: Session) -> Template | None:
    """The library's default template (uploads.template_id)."""
    return usable_template(db, settings_store.get(db, "uploads").get("template_id"))


def item_template(db: Session, sess: RecordingSession) -> tuple[Template | None, str]:
    """Template a library video is published with in "per video" mode:
    its own one, else the library default.  -> (template, "item" | "default" | "")"""
    own = usable_template(db, sess.upload_template_id)
    if own is not None:
        return own, "item"
    d = default_template(db)
    return (d, "default") if d is not None else (None, "")


def check_target(db: Session, use_template: bool, template_id: int | None,
                 channel_id: int | None = None) -> tuple[Channel, int | None]:
    """Channel and (fixed) template version an upload would be published with."""
    ch = db.get(Channel, channel_id) if channel_id else effective_channel(db)
    if ch is None or not ch.enabled:
        raise UploadError("请先选择发布频道（频道需已授权并启用）")
    if not use_template:
        return ch, None
    tpl = usable_template(db, template_id) or (default_template(db) if not template_id else None)
    if tpl is None:
        raise UploadError("选择了“使用模板”，但没有可用的模板；请先选择模板或关闭“使用模板”")
    return ch, tpl.current_version_id


def add_library_item(db: Session, path: Path, duration_us: int, filename: str) -> RecordingSession:
    """Register an already stored, probed file in the library (nothing is published yet)."""
    src = upload_source(db)
    now = utcnow()
    sess = RecordingSession(source_id=src.id, live_key=f"upload-{uuid.uuid4().hex[:10]}", started_at=now,
                            ended_at=now, status="ended", run_count=1, is_upload=True, title=filename[:250])
    db.add(sess)
    db.flush()
    db.add(MediaFile(source_id=src.id, session_id=sess.id, run_no=0, seq=0, path=str(path), session_offset_us=0,
                     duration_us=duration_us, status="closed", closed_at=now, vad_status="skipped"))
    db.flush()
    apply_default_intro(db, sess.id, duration_us)
    return sess


def item_jobs(db: Session, session_ids: list[int] | None = None) -> dict[int, list[Job]]:
    """Upload jobs per library item (newest first)."""
    out: dict[int, list[Job]] = {}
    for j in db.scalars(select(Job).where(Job.kind == "upload").order_by(Job.id.desc())):
        sid = ((j.config_snapshot or {}).get("upload") or {}).get("session_id")
        if sid is not None and (session_ids is None or sid in session_ids):
            out.setdefault(int(sid), []).append(j)
    return out


def live_job(jobs: list[Job]) -> Job | None:
    """The job that still owns an item: running, waiting, or already published."""
    for j in jobs:
        if j.hold == S.CANCELED:
            continue
        if j.hold == S.FAILED and j.stage not in S.TERMINAL_STAGES:
            continue
        return j
    return None


def publish_item(db: Session, sess: RecordingSession, opts: dict) -> Job:
    """Queue one library item for publishing with the batch options.

    opts: channel_id, template_mode ("item": the video's own template, else the
    library default | "fixed": template_id for every video | "none": original
    frame; older callers pass use_template / template_id instead), remove_speech,
    title_mode ("ai" | "filename"), privacy ("scheduled" | "public" | "private"),
    per_day, publish_slots.  The whole file is reserved for the job."""
    if sess.status == MERGING:
        raise UploadError("这个视频正在合并，合并完成后会删除；请发布合并后的新视频")
    if (sess.upload_mode or FULL) == SHORTS:
        raise UploadError("这个视频设置为“只发 Shorts”，不发布完整视频；要发完整视频请先把发布方式改回“完整视频”")
    if live_job(item_jobs(db, [sess.id]).get(sess.id, [])) is not None:
        raise UploadError("这个视频已经在发布队列里或已发布")
    mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sess.id).order_by(MediaFile.seq).limit(1))
    if mf is None or mf.status in ("deleted", "bad"):
        raise UploadError("视频文件不存在或无法读取")
    apply_default_intro(db, sess.id, mf.duration_us)
    remove_speech = bool(opts.get("remove_speech"))
    mode = opts.get("template_mode") or ("fixed" if opts.get("use_template") else "none")
    if mode == "item":
        tpl, _ = item_template(db, sess)
        if tpl is None:
            raise UploadError("这个视频没有单独设置模板，也还没有默认模板；请先“做模板”或设置默认模板，"
                              "或选择“不用模板”")
        ch, _ = check_target(db, False, None, opts.get("channel_id"))
        tv_id = tpl.current_version_id
    else:
        ch, tv_id = check_target(db, mode == "fixed", opts.get("template_id"), opts.get("channel_id"))
    use_template = tv_id is not None
    if tv_id and mf.width and mf.height:
        # refuse now rather than fail at render time with a template made for another frame shape
        try:
            resolve_layout(db.get(TemplateVersion, tv_id).spec, mf.width, mf.height)
        except LayoutError as e:
            raise UploadError(f"{e}：请在素材库点这个视频的“做模板”调整模板（或新建一个）后再发布")
    privacy = opts.get("privacy") if opts.get("privacy") in PRIVACY else "scheduled"
    if remove_speech and mf.vad_status == "skipped":
        mf.vad_status = "pending"          # the media worker analyses it now
    src = upload_source(db)
    cfg = settings_store.get(db, "uploads")
    all_settings = settings_store.get_all(db)
    title = Path(sess.title or "").stem if opts.get("title_mode") == "filename" else (opts.get("title") or "")
    snap = {k: all_settings[k] for k in ("pipeline", "encode", "qc", "vad", "title")}
    snap["source"] = {"content_tags_ja": src.content_tags_ja, "content_tags_en": src.content_tags_en}
    snap["manual"] = bool(opts.get("manual"))   # "发布所选": outside the automatic daily limit
    snap["upload"] = {"session_id": sess.id, "filename": sess.title, "title": title.strip()[:100],
                      "title_mode": opts.get("title_mode") or cfg.get("title_mode", "ai"),
                      "use_template": use_template, "template_mode": mode, "remove_speech": remove_speech,
                      "privacy": privacy,
                      "per_day": max(1, min(20, int(opts.get("per_day") or cfg.get("per_day", 1)))),
                      "publish_slots": list(opts.get("publish_slots") or cfg.get("publish_slots") or ["20:00"]),
                      "min_piece_seconds": cfg.get("min_piece_seconds", 3),
                      "min_total_seconds": cfg.get("min_total_seconds", 30)}
    job = Job(source_id=src.id, channel_id=ch.id, kind="upload", stage=S.WAITING_MATERIAL, template_version_id=tv_id,
              config_snapshot=snap, output={}, priority=80)
    db.add(job)
    db.flush()
    db.add(RangeReservation(job_id=job.id, source_id=src.id, session_id=sess.id, start_us=0,
                            end_us=int(mf.duration_us or 0), timeline_order=0, state="reserved"))
    db.flush()
    return job


def cancel_item_job(db: Session, sess_id: int) -> Job | None:
    """Take an item out of the publishing queue (only before anything reached YouTube)."""
    j = live_job(item_jobs(db, [sess_id]).get(sess_id, []))
    if j is None:
        return None
    if db.scalar(select(Publication).where(Publication.job_id == j.id)) is not None:
        raise UploadError("视频已开始上传到 YouTube，不能取消；可以到任务详情处理")
    if j.lease_owner:
        raise UploadError("任务正在处理中（合成或检测），请稍后再取消")
    j.hold = S.CANCELED
    for r in db.scalars(select(RangeReservation).where(RangeReservation.job_id == j.id)):
        r.state = "released"
    return j


def delete_item_files(db: Session, sess_id: int) -> int:
    n = 0
    for f in db.scalars(select(MediaFile).where(MediaFile.session_id == sess_id, MediaFile.status != "deleted")):
        Path(f.path).unlink(missing_ok=True)
        Path(f.path + ".jpg").unlink(missing_ok=True)     # library thumbnail
        f.status, f.deleted_at = "deleted", utcnow()
        n += 1
    return n


def create_upload_job(db: Session, path: Path, duration_us: int, filename: str, *, use_template: bool,
                      template_id: int | None, remove_speech: bool, title: str = "", **opts) -> Job:
    """Add a file to the library and queue it right away (used by tests and scripts)."""
    check_target(db, use_template, template_id, opts.get("channel_id"))
    sess = add_library_item(db, path, duration_us, filename)
    return publish_item(db, sess, {"use_template": use_template, "template_id": template_id,
                                   "remove_speech": remove_speech, "title": title, **opts})


def shorts_options(db: Session, sess: RecordingSession) -> dict:
    """A Shorts-only video's options, filled in from the library Shorts settings."""
    ls = settings_store.get(db, "library_shorts")
    o = sess.upload_shorts or {}
    return {"seconds": float(o.get("seconds") or ls.get("clip_seconds", 18)),
            "template_id": o.get("template_id") or ls.get("template_id"),
            "max": int(o.get("max") or 0),
            "remove_speech": bool(o.get("remove_speech", ls.get("remove_speech", True))),
            "exhausted": bool(o.get("exhausted"))}


def item_short_counts(db: Session) -> dict[int, int]:
    """Shorts made (or being made) per Shorts-only library video."""
    out: dict[int, int] = {}
    for j in db.scalars(select(Job).where(Job.kind == "short", (Job.hold.is_(None)) | (Job.hold != S.CANCELED))):
        sid = ((j.config_snapshot or {}).get("library_item") or {}).get("session_id")
        if sid is not None:
            out[int(sid)] = out.get(int(sid), 0) + 1
    return out


def check_shorts_template(db: Session, sess: RecordingSession, template_id: int | None) -> Template:
    """The (portrait) Shorts template a video is cut with; it must fit the video's frame shape."""
    tpl = usable_template(db, template_id)
    if tpl is None:
        raise UploadError("请选择 Shorts 模板（竖屏），或先在素材库 Shorts 设置里选默认 Shorts 模板")
    mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sess.id).order_by(MediaFile.seq).limit(1))
    if mf is not None and mf.width and mf.height:
        try:
            resolve_layout(db.get(TemplateVersion, tpl.current_version_id).spec, mf.width, mf.height)
        except LayoutError as e:
            raise UploadError(f"Shorts 模板“{tpl.name}”和这个视频的画面比例不一致（{e}）；请选别的模板，"
                              "或用这个视频新建一个竖屏模板")
    return tpl


INTRO = "intro"


INTRO_NONE = "intro_none"     # the user chose "no intro cut" for this video: the default does not apply


def intro_seconds(db: Session, sess_id: int) -> float:
    e = db.scalar(select(Exclusion).where(Exclusion.session_id == sess_id, Exclusion.reason == INTRO))
    return round((e.end_us - e.start_us) / 1_000_000, 1) if e else 0.0


def set_intro(db: Session, sess_id: int, seconds: float) -> None:
    """Cut the first ``seconds`` of a library video (0: keep the whole video, also when a
    default cut is on).  Stored as an exclusion, so long-video publishing and library
    Shorts both skip it."""
    for e in db.scalars(select(Exclusion).where(Exclusion.session_id == sess_id,
                                                Exclusion.reason.in_([INTRO, INTRO_NONE]))):
        db.delete(e)
    if seconds > 0:
        db.add(Exclusion(session_id=sess_id, start_us=0, end_us=int(seconds * 1_000_000), reason=INTRO))
    else:
        db.add(Exclusion(session_id=sess_id, start_us=0, end_us=0, reason=INTRO_NONE))
    db.flush()


def apply_default_intro(db: Session, sess_id: int, duration_us: int | None) -> None:
    """uploads.auto_trim: a video without its own intro choice gets the default cut."""
    cfg = settings_store.get(db, "uploads")
    sec = float(cfg.get("trim_seconds") or 0)
    if not cfg.get("auto_trim") or sec <= 0:
        return
    if db.scalar(select(Exclusion.id).where(Exclusion.session_id == sess_id,
                                            Exclusion.reason.in_([INTRO, INTRO_NONE])).limit(1)):
        return
    if duration_us and sec * 1_000_000 >= duration_us - 2_000_000:
        return
    db.add(Exclusion(session_id=sess_id, start_us=0, end_us=int(sec * 1_000_000), reason=INTRO))
    db.flush()


NOT_UPLOADED = {S.WAITING_MATERIAL, S.PLANNED, S.RENDERING, S.QC, S.GENERATING, S.UPLOADING}


def auto_publish(db: Session) -> list[str]:
    """Queue today's share of unpublished library videos (uploads.auto_publish), but never
    more than per_day automatic videos waiting to be uploaded at a time.
    Returns a note per video that could not be queued."""
    cfg = settings_store.get(db, "uploads")
    per_day = max(1, int(cfg.get("per_day", 1)))
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from ..config import get_settings
    tz = ZoneInfo(get_settings().timezone)
    day0 = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    # videos published by hand do not use up the automatic share
    auto_jobs = [j for jobs in item_jobs(db).values() for j in jobs if not S.is_manual(j)]
    queued_today = sum(1 for j in auto_jobs if j.created_at >= day0 and j.hold != S.CANCELED)
    # automatic videos still waiting to be uploaded (from today or earlier days): only top the
    # queue up to per_day, so a day that could not upload does not leave a backlog for good.
    # Blocked / failed jobs are not counted: they wait for a human and raise an alert.
    pending = sum(1 for j in auto_jobs if j.stage in NOT_UPLOADED and j.hold in (None, S.RETRY_WAIT))
    want = per_day - max(queued_today, pending)
    if want <= 0:
        return []
    src = upload_source_id(db)
    if src is None:
        return []
    owned = {sid for sid, jobs in item_jobs(db).items() if live_job(jobs) is not None}
    opts = {k: cfg.get(k) for k in ("channel_id", "template_mode", "template_id", "remove_speech", "title_mode",
                                     "privacy", "per_day", "publish_slots")}
    opts["use_template"] = cfg.get("template_mode", "item") != "none"
    problems = []
    for sess in db.scalars(select(RecordingSession).where(RecordingSession.source_id == src,
                                                          RecordingSession.status.not_in(GONE))
                          .order_by(RecordingSession.id)):
        if want <= 0:
            break
        if sess.id in owned or (sess.upload_mode or FULL) == SHORTS:
            continue
        mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sess.id, MediaFile.status == "ok").limit(1))
        if mf is None:
            continue
        try:
            with db.begin_nested():
                publish_item(db, sess, opts)
            want -= 1
        except UploadError as e:
            problems.append(f"{sess.title}：{e}")
    return problems
