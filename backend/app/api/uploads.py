"""本地素材库：上传视频进素材库，再批量选择发布（可选模板、去人声、发布方式、每天几点几条）。"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..core.geometry import LayoutError, resolve_layout
from ..db import get_db, utcnow
from ..jobs import states as S
from ..jobs import uploads as U
from ..jobs.system import disk_free_gb
from ..media.ffmpeg import FFmpegError, ffprobe, run_ffmpeg
from ..models import Channel, Job, LibraryDownload, LibraryMerge, MediaFile, RecordingSession, Template, TemplateVersion, User
from . import serializers as ser
from .deps import APIError, audit, current_user
from .files import frame_png_response

router = APIRouter(prefix="/api/v1/uploads", tags=["uploads"])
US = 1_000_000
VIDEO_EXT = (".mp4", ".mkv", ".ts", ".flv", ".mov", ".m4v", ".webm", ".avi")
_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
# room left after an upload for rendering (about one hour of video: parts + final, see handlers.render)
UPLOAD_HEADROOM_GB = 6


def _check_disk(db: Session, incoming_bytes: int) -> None:
    """Refuse an upload that would leave too little disk for rendering: a full disk
    stops every render (and with it every publication) until space is freed."""
    floor = float(settings_store.get(db, "disk").get("min_free_gb", 10)) + UPLOAD_HEADROOM_GB
    free = disk_free_gb()
    after = free - incoming_bytes / 1024 ** 3
    if after < floor:
        raise APIError(507, "disk_full",
                       f"服务器磁盘空间不足：剩余 {free:.1f} GB，上传后需至少保留 {floor:.0f} GB 用于合成视频。"
                       "请先在素材库删除一些视频（已发布的会自动删除）")


def _templates(db: Session) -> list[dict]:
    out = []
    for t in db.scalars(select(Template).where(Template.archived.is_(False)).order_by(Template.id)):
        if t.current_version_id:
            spec = db.get(TemplateVersion, t.current_version_id).spec or {}
            cv = spec.get("canvas") or {}
            out.append({"id": t.id, "name": t.name, "width": cv.get("width"), "height": cv.get("height")})
    return out


def _editable(db: Session, sid: int) -> RecordingSession:
    """A library video that can be changed (not deleted, not locked by a merge)."""
    sess = db.get(RecordingSession, sid)
    if sess is None or not sess.is_upload or sess.status == "deleted":
        raise APIError(404, "not_found", "视频不存在")
    if sess.status == U.MERGING:
        raise APIError(409, "merging", "这个视频正在合并，合并完成后会被删除；如需修改请先取消合并")
    return sess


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
    shorts_made = U.item_short_counts(db)
    items = []
    for s in sessions:
        mf, jl = media.get(s.id), jobs.get(s.id, [])
        j = U.live_job(jl)
        up = ((j.config_snapshot or {}).get("upload") or {}) if j else {}
        tpl, tsrc = U.item_template(db, s)
        state = "merging" if s.status == U.MERGING else _item_state(mf, j)
        items.append({
            "id": s.id, "filename": s.title, "created_at": ser.iso(s.started_at),
            "duration_s": round((mf.duration_us or 0) / US, 1) if mf else None,
            "width": mf.width if mf else None, "height": mf.height if mf else None,
            "size": mf.size if mf else None, "file_ok": bool(mf and mf.status == "ok"),
            "file_deleted": bool(mf is None or mf.status == "deleted"),
            "state": state, "job": ser.job(j) if j else None,
            "template_id": s.upload_template_id if tsrc == "item" else None,
            "template_name": tpl.name if tpl else None, "template_source": tsrc,
            "intro_s": U.intro_seconds(db, s.id),
            "mode": s.upload_mode or U.FULL,
            "shorts": {**U.shorts_options(db, s), "made": shorts_made.get(s.id, 0)} if s.upload_mode == U.SHORTS else None,
            "publish": {k: up.get(k) for k in ("use_template", "template_mode", "remove_speech", "privacy", "per_day",
                                                 "publish_slots")} if j else None,
            "attempts": len(jl)})
    return items


def _overview(db: Session) -> dict:
    cfg = settings_store.get(db, "uploads")
    channels = [{"id": c.id, "title": c.title, "enabled": c.enabled, "auth_status": c.auth_status,
                 "publish_mode": c.publish_mode}
                for c in db.scalars(select(Channel).order_by(Channel.id))
                if c.tokens_enc or c.id == cfg.get("channel_id")]      # not the unbound ones
    ch = U.effective_channel(db)
    dt = U.default_template(db)
    src = U.upload_source_id(db)
    shorts = [ser.job(j) for j in db.scalars(select(Job).where(Job.source_id == src, Job.kind == "short")
                                               .order_by(Job.id.desc()).limit(10))] if src else []
    return {"settings": cfg, "channels": channels, "templates": _templates(db), "items": _library(db),
            "library_shorts": settings_store.get(db, "library_shorts"), "library_shorts_jobs": shorts,
            "downloads": _downloads(db), "merges": _merges(db),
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
    _check_disk(db, file.size or 0)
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
    # clicked by hand: not counted in the automatic daily publishing limit
    opts = {**body.model_dump(exclude={"ids"}), "template_mode": mode, "manual": True}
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
    clip_seconds: float = Field(18, ge=U.SHORTS_SECONDS[0], le=U.SHORTS_SECONDS[1])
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


class ItemModeIn(BaseModel):
    mode: str = Field(pattern="^(full|shorts)$")
    seconds: float | None = Field(None, ge=U.SHORTS_SECONDS[0], le=U.SHORTS_SECONDS[1])
    template_id: int | None = None       # None: the library Shorts template
    max: int = Field(0, ge=0, le=1000)   # 0: until the video's material is used up
    remove_speech: bool = True


@router.put("/{sid}/mode")
def set_item_mode(sid: int, body: ItemModeIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Publish a library video as a whole, or only cut Shorts from it (own length / template / count)."""
    sess = _editable(db, sid)
    if body.mode == U.SHORTS:
        j = U.live_job(U.item_jobs(db, [sid]).get(sid, []))
        if j is not None and not (j.stage in S.TERMINAL_STAGES and j.hold is None):
            raise APIError(409, "queued", "这个视频已经在完整视频的发布队列里；要改成只发 Shorts，请先取消发布")
        try:
            U.check_shorts_template(db, sess, body.template_id or settings_store.get(db, "library_shorts").get("template_id"))
        except U.UploadError as e:
            raise APIError(422, "template", str(e))
        prev = sess.upload_shorts or {}
        sess.upload_shorts = {"seconds": body.seconds, "template_id": body.template_id, "max": body.max,
                              "remove_speech": body.remove_speech,
                              # a longer limit or new options give a finished video another chance
                              "exhausted": bool(prev.get("exhausted")) and prev.get("seconds") == body.seconds
                              and prev.get("remove_speech") == body.remove_speech}
    sess.upload_mode = body.mode
    audit(db, u, "upload", sid, "set_mode", body.model_dump())
    db.commit()
    return _overview(db)


class ItemTemplateIn(BaseModel):
    template_id: int | None = None      # None: use the library default


@router.put("/{sid}/template")
def set_item_template(sid: int, body: ItemTemplateIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Choose the template one library video is published with (per-video mode)."""
    sess = _editable(db, sid)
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
    sess = _editable(db, sid)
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
def frame(sid: int, at_s: float | None = None, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """A full-size frame for the template editor (same contract as /sources/{id}/latest-frame).
    ``at_s`` picks the second (the editor's frame slider); the same file is used by the
    template previews."""
    from .files import pick_frame_at
    mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sid, MediaFile.status == "ok")
                   .order_by(MediaFile.id.desc()).limit(1))
    if mf is None:
        raise APIError(404, "no_media", "视频还在检查中或文件不存在")
    return frame_png_response(mf.path, pick_frame_at(mf.duration_us, at_s), mf.width, mf.height, mf.duration_us)


# ------------------------------------------------------- resumable uploads ---
# The browser sends a file in pieces (PUT .../chunk?offset=N), so an upload can be
# paused and resumed -- even after a page reload -- from the bytes already stored.
CHUNK_MAX = 64 * 1024 * 1024


def _partial_dir() -> Path:
    d = get_settings().recordings_dir / "local_uploads" / "partial"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _partial(uid: str) -> tuple[Path, Path, dict]:
    if not re.fullmatch(r"[0-9a-f]{24}", uid):
        raise APIError(404, "not_found", "上传不存在")
    meta_p, data_p = _partial_dir() / f"{uid}.json", _partial_dir() / f"{uid}.part"
    if not meta_p.exists():
        raise APIError(404, "not_found", "上传不存在或已过期，请重新上传")
    return meta_p, data_p, json.loads(meta_p.read_text())


class ChunkedIn(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(gt=0, le=200 * 1024 ** 3)


@router.get("/chunked")
def chunked_list(u: User = Depends(current_user)):
    """Unfinished uploads (to resume one, select the same file again)."""
    out = []
    for m in sorted(_partial_dir().glob("*.json")):
        meta = json.loads(m.read_text())
        part = m.with_suffix(".part")
        out.append({**meta, "id": m.stem, "received": part.stat().st_size if part.exists() else 0})
    return {"items": out}


@router.post("/chunked")
def chunked_start(body: ChunkedIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    name = Path(body.filename).name
    if Path(name).suffix.lower() not in VIDEO_EXT:
        raise APIError(422, "bad_type", "只支持 " + " / ".join(e[1:] for e in VIDEO_EXT) + " 视频")
    for m in _partial_dir().glob("*.json"):     # same file again: resume it
        meta = json.loads(m.read_text())
        if meta["filename"] == name and meta["size"] == body.size:
            part = m.with_suffix(".part")
            received = part.stat().st_size if part.exists() else 0
            _check_disk(db, body.size - received)
            return {"id": m.stem, "received": received}
    src = U.upload_source_id(db)
    if src is not None and db.scalar(
            select(MediaFile.id).join(RecordingSession, RecordingSession.id == MediaFile.session_id)
            .where(MediaFile.source_id == src, MediaFile.status != "deleted", MediaFile.size == body.size,
                   RecordingSession.title == name[:250]).limit(1)):
        raise APIError(409, "duplicate", "素材库里已经有这个视频（文件名和大小都相同），已跳过")
    _check_disk(db, body.size)
    uid = uuid.uuid4().hex[:24]
    (_partial_dir() / f"{uid}.json").write_text(json.dumps({"filename": name, "size": body.size,
                                                            "created_at": utcnow().isoformat()}))
    (_partial_dir() / f"{uid}.part").touch()
    return {"id": uid, "received": 0}


@router.put("/chunked/{uid}")
async def chunked_put(uid: str, offset: int, request: Request, u: User = Depends(current_user)):
    meta_p, data_p, meta = _partial(uid)
    have = data_p.stat().st_size
    if offset != have:
        raise APIError(409, "offset", f"服务器已收到 {have} 字节", retryable=True)
    got = 0
    with open(data_p, "ab") as f:
        async for chunk in request.stream():
            got += len(chunk)
            if got > CHUNK_MAX or have + got > meta["size"]:
                f.truncate(have)
                raise APIError(413, "too_large", "分片过大")
            f.write(chunk)
    return {"received": have + got}


@router.post("/chunked/{uid}/finish")
def chunked_finish(uid: str, db: Session = Depends(get_db), u: User = Depends(current_user)):
    meta_p, data_p, meta = _partial(uid)
    if data_p.stat().st_size != meta["size"]:
        raise APIError(409, "incomplete", "文件还没有传完")
    name = meta["filename"]
    ext = Path(name).suffix.lower()
    dest = get_settings().recordings_dir / "local_uploads" / f"up_{uuid.uuid4().hex[:12]}{ext}"
    try:
        info = ffprobe(data_p, timeout=180)
    except FFmpegError as e:
        data_p.unlink(missing_ok=True)
        meta_p.unlink(missing_ok=True)
        raise APIError(422, "bad_media", f"无法读取视频：{e}")
    if not info.has_video or not info.has_audio or info.duration_us < 2 * US:
        data_p.unlink(missing_ok=True)
        meta_p.unlink(missing_ok=True)
        raise APIError(422, "bad_media", "视频必须同时包含画面和声音，且长于 2 秒")
    data_p.rename(dest)
    meta_p.unlink(missing_ok=True)
    sess = U.add_library_item(db, dest, info.duration_us, name)
    audit(db, u, "upload", sess.id, "upload_video", {"file": name, "duration_s": round(info.duration_us / US, 1)})
    db.commit()
    return {"ok": True, "id": sess.id, "duration_s": round(info.duration_us / US, 1),
            "width": info.width, "height": info.height}


@router.delete("/chunked/{uid}")
def chunked_cancel(uid: str, u: User = Depends(current_user)):
    meta_p, data_p, _ = _partial(uid)
    data_p.unlink(missing_ok=True)
    meta_p.unlink(missing_ok=True)
    return {"ok": True}


# -------------------------------------------------------- link downloads ---
class DownloadIn(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=50)


def _downloads(db: Session) -> list[dict]:
    rows = db.scalars(select(LibraryDownload).order_by(LibraryDownload.id.desc()).limit(30)).all()
    return [{"id": r.id, "url": r.url, "status": r.status, "progress": r.progress, "title": r.title,
             "downloaded_bytes": r.downloaded_bytes, "total_bytes": r.total_bytes, "error": r.error,
             "item_id": r.session_id, "created_at": ser.iso(r.created_at)} for r in rows]


@router.post("/downloads")
def add_downloads(body: DownloadIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Download videos from links into the library (one at a time, in the background)."""
    from ..jobs.downloads import check_url
    bad, added = [], 0
    for raw in body.urls:
        raw = raw.strip()
        if not raw:
            continue
        try:
            db.add(LibraryDownload(url=check_url(raw)[:2000], status="queued"))
            added += 1
        except ValueError as e:
            bad.append(f"{raw[:80]}：{e}")
    if not added and bad:
        raise APIError(422, "bad_url", "；".join(bad[:3]))
    audit(db, u, "upload", "downloads", "add", {"count": added})
    db.commit()
    return {"added": added, "rejected": bad, **_overview(db)}


@router.post("/downloads/{did}/cancel")
def cancel_download(did: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    r = db.get(LibraryDownload, did)
    if r is None:
        raise APIError(404, "not_found", "下载任务不存在")
    if r.status in ("queued", "downloading"):
        r.status = "canceled"
    db.commit()
    return _overview(db)


@router.post("/downloads/{did}/retry")
def retry_download(did: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    r = db.get(LibraryDownload, did)
    if r is None:
        raise APIError(404, "not_found", "下载任务不存在")
    if r.status in ("failed", "canceled"):
        r.status, r.error, r.progress = "queued", None, 0.0
    db.commit()
    return _overview(db)


@router.delete("/downloads/{did}")
def remove_download(did: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    r = db.get(LibraryDownload, did)
    if r is not None and r.status not in ("queued", "downloading"):
        db.delete(r)
        db.commit()
    return _overview(db)


# ------------------------------------------------------------------ merge ---
class MergeIn(BaseModel):
    ids: list[int] = Field(min_length=2, max_length=50)     # in playing order
    title: str = Field("", max_length=240)


def _merges(db: Session) -> list[dict]:
    rows = db.scalars(select(LibraryMerge).order_by(LibraryMerge.id.desc()).limit(20)).all()
    return [{"id": r.id, "title": r.title, "names": r.names or [], "count": len(r.item_ids or []),
             "status": r.status, "progress": r.progress, "error": r.error, "item_id": r.session_id,
             "created_at": ser.iso(r.created_at)} for r in rows]


@router.post("/merge")
def merge(body: MergeIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Join the selected library videos (in this order) into one new library video;
    the selected videos are deleted once it is done."""
    from ..jobs import merges as M
    try:
        m = M.request_merge(db, body.ids, body.title)
    except M.MergeError as e:
        raise APIError(422, "cannot_merge", str(e))
    audit(db, u, "upload", ",".join(map(str, body.ids)), "merge", {"title": m.title, "merge_id": m.id})
    db.commit()
    return {"merge_id": m.id, **_overview(db)}


def _merge_row(db: Session, mid: int) -> LibraryMerge:
    m = db.get(LibraryMerge, mid)
    if m is None:
        raise APIError(404, "not_found", "合并任务不存在")
    return m


@router.post("/merges/{mid}/cancel")
def cancel_merge(mid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    from ..jobs import merges as M
    M.cancel(db, _merge_row(db, mid))
    db.commit()
    return _overview(db)


@router.post("/merges/{mid}/retry")
def retry_merge(mid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    from ..jobs import merges as M
    m = _merge_row(db, mid)
    if m.status not in ("failed", "canceled"):
        raise APIError(409, "busy", "只有失败或已取消的合并可以重试")
    try:
        M.retry(db, m)
    except M.MergeError as e:
        raise APIError(422, "cannot_merge", str(e))
    db.commit()
    return _overview(db)


@router.delete("/merges/{mid}")
def remove_merge(mid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    m = db.get(LibraryMerge, mid)
    if m is not None and m.status not in ("queued", "merging"):
        db.delete(m)
        db.commit()
    return _overview(db)


# ------------------------------------------------------------- trim intro ---
class TrimIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)
    seconds: float = Field(ge=0, le=3600)


@router.post("/trim")
def trim_intro(body: TrimIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Cut the first N seconds of the selected library videos (0 = keep the whole video)."""
    skipped = []
    for sid in body.ids:
        sess = db.get(RecordingSession, sid)
        if sess is None or not sess.is_upload or sess.status == "deleted":
            continue
        if sess.status == U.MERGING:
            skipped.append(f"{sess.title}：正在合并")
            continue
        j = U.live_job(U.item_jobs(db, [sid]).get(sid, []))
        mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sid).limit(1))
        if j is not None:
            skipped.append(f"{sess.title}：已在发布队列或已发布")
            continue
        if mf is not None and mf.duration_us and body.seconds * US >= mf.duration_us - 2 * US:
            skipped.append(f"{sess.title}：视频只有 {mf.duration_us / US:.0f} 秒")
            continue
        U.set_intro(db, sid, body.seconds)
    audit(db, u, "upload", ",".join(map(str, body.ids)), "trim_intro", {"seconds": body.seconds})
    db.commit()
    return {"skipped": skipped, **_overview(db)}
