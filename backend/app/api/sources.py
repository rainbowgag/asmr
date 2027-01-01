from __future__ import annotations

import re
import shutil
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..core import intervals as iv
from ..db import get_db, utcnow
from ..jobs import material
from ..media.ffmpeg import FFmpegError, ffprobe, run_ffmpeg
from ..jobs import states as S
from ..models import (Channel, Job, LiveSource, MediaFile, RangeReservation, RecordingSession, SpeechInterval,
                      Template, User)
from ..notify import alerts
from ..recorder.base import BUILTIN, PLATFORM_LABEL, AdapterError, detect_platform, get_adapter, platform_for
from ..security import decrypt, encrypt, redact
from . import serializers as ser
from .deps import APIError, audit, current_user

router = APIRouter(prefix="/api/v1/sources", tags=["sources"])
US = 1_000_000
ADAPTERS = (*BUILTIN.values(), "command")


def _tags(v: list[str]) -> list[str]:
    out = []
    for t in v or []:
        t = str(t).strip()[:40]
        if t and t not in out:
            out.append(t)
    return out[:20]


class SourceIn(BaseModel):
    url: str = Field(max_length=500)
    room_id: str | None = Field(None, max_length=64)
    display_name: str = Field("", max_length=255)
    note: str = Field("", max_length=2000)
    tags: list[str] = []
    content_tags_ja: list[str] = []
    content_tags_en: list[str] = []
    description: str = Field("", max_length=2000)
    adapter: str = "douyin_web"
    adapter_config: dict = {}
    template_id: int | None = None
    short_template_id: int | None = None
    channel_id: int | None = None
    check_interval_s: int = Field(60, ge=30, le=3600)
    use_account: bool = True
    vad_threshold: float = Field(0.5, ge=0.05, le=0.95)
    qc_speech_ratio: float = Field(0.02, ge=0.0, le=0.5)
    remove_speech: bool = True

    @field_validator("adapter")
    @classmethod
    def _ad(cls, v):
        if v not in ADAPTERS:
            raise ValueError("unknown adapter")
        return v

    @field_validator("tags", "content_tags_ja", "content_tags_en")
    @classmethod
    def _t(cls, v):
        return _tags(v)


class ResolveIn(BaseModel):
    url: str = Field(max_length=500)
    adapter: str = "douyin_web"
    adapter_config: dict = {}
    cookie: str | None = Field(None, max_length=8000)
    source_id: int | None = None


def _get(db: Session, sid: int) -> LiveSource:
    s = db.get(LiveSource, sid)
    if s is None or s.deleted_at is not None:
        raise APIError(404, "not_found", "直播源不存在")
    return s


def _cookie_for(db: Session, body: ResolveIn, platform: str) -> str | None:
    from ..recorder import cookies
    if body.cookie:
        return cookies.normalize_cookie(body.cookie)
    if body.source_id:
        s = db.get(LiveSource, body.source_id)
        if s and s.cookie_enc and s.platform == platform:
            return decrypt(s.cookie_enc)
    if platform != "douyin":
        return None                       # the shared login below is a Douyin one
    acc = cookies.get_account(db)
    if acc.cookie_enc and acc.status != "invalid":
        return decrypt(acc.cookie_enc)
    return cookies.anonymous_cookie()


@router.get("")
def list_sources(db: Session = Depends(get_db), u: User = Depends(current_user)):
    rows = db.scalars(select(LiveSource).where(LiveSource.deleted_at.is_(None), LiveSource.platform != "upload")
                      .order_by(LiveSource.id)).all()
    return {"items": [ser.source(s) for s in rows]}


@router.post("/resolve")
def resolve(body: ResolveIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Resolve a link (or room id) to a stable room id and current live status; nothing is saved."""
    if body.adapter not in ADAPTERS:
        raise APIError(422, "invalid", "未知适配器")
    adapter = body.adapter
    if adapter != "command":              # the link itself tells the platform; a bare number does not
        adapter = BUILTIN.get(detect_platform(body.url) or "", adapter)
    platform = platform_for(adapter, body.url)
    ad = get_adapter(adapter, body.adapter_config)
    cookie = _cookie_for(db, body, platform)
    try:
        info = ad.resolve_room(body.url, cookie)
        st = ad.get_live_status(info.room_id, cookie) if info.room_id else None
    except AdapterError as e:
        raise APIError(400, f"adapter_{e.kind}", str(e))
    exists = db.scalar(select(LiveSource.id).where(LiveSource.platform == platform,
                                                LiveSource.room_id == info.room_id)) if info.room_id else None
    return {"platform": platform, "platform_label": PLATFORM_LABEL[platform], "adapter": adapter,
            "room_id": info.room_id, "display_name": info.display_name, "url": info.url,
            "candidates": info.candidates, "status": st.public() if st else None, "existing_source_id": exists}


@router.post("")
def create_source(body: SourceIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    platform = platform_for(body.adapter, body.url)
    if body.adapter != "command" and detect_platform(body.url) not in (None, platform):
        raise APIError(422, "platform_mismatch", "链接和所选的直播平台不一致，请重新点击“解析”")
    room = body.room_id
    if not room and platform == "douyin":
        m = re.search(r"live\.douyin\.com/(\d+)", body.url)
        if not m and body.url.strip().isdigit():
            room = body.url.strip()
        elif m:
            room = m.group(1)
    if not room:
        raise APIError(422, "room_required", "请先点击“解析”获得房间号；名称搜索有多个候选时请先选定一个")
    _check_refs(db, body.template_id, body.channel_id)
    _check_refs(db, body.short_template_id, None)
    s = LiveSource(platform=platform, room_id=room, url=body.url.strip()[:500],
                   display_name=body.display_name, note=body.note, tags=body.tags,
                   content_tags_ja=body.content_tags_ja, content_tags_en=body.content_tags_en,
                   description=body.description, adapter=body.adapter, adapter_config=body.adapter_config,
                   template_id=body.template_id, short_template_id=body.short_template_id,
                   channel_id=body.channel_id, check_interval_s=body.check_interval_s,
                   use_account=body.use_account,
                   vad_threshold=body.vad_threshold, qc_speech_ratio=body.qc_speech_ratio,
                   remove_speech=body.remove_speech,
                   enabled=False, state="OFFLINE")
    db.add(s)
    try:
        db.flush()
    except IntegrityError:
        raise APIError(409, "duplicate", "该直播间已存在")
    audit(db, u, "source", s.id, "create", body.model_dump())
    db.commit()
    return ser.source(s)


def _check_refs(db: Session, template_id, channel_id):
    if template_id is not None and (db.get(Template, template_id) is None or db.get(Template, template_id).archived):
        raise APIError(422, "invalid", "模板不存在")
    if channel_id is not None and db.get(Channel, channel_id) is None:
        raise APIError(422, "invalid", "频道不存在")


@router.get("/{sid}")
def get_source(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    return ser.source(_get(db, sid))


@router.put("/{sid}")
def update_source(sid: int, body: SourceIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    s = _get(db, sid)
    if body.adapter != "command" and body.adapter != BUILTIN.get(s.platform):
        raise APIError(422, "platform_mismatch", "不能更换直播平台，请新建直播源")
    _check_refs(db, body.template_id, body.channel_id)
    _check_refs(db, body.short_template_id, None)
    data = body.model_dump(exclude={"room_id", "url"})
    for k, v in data.items():
        setattr(s, k, v)
    if body.room_id and body.room_id != s.room_id:
        has_media = db.scalar(select(MediaFile.id).where(MediaFile.source_id == s.id).limit(1))
        if has_media:
            raise APIError(409, "room_locked", "已有录像的直播源不能更换房间号，请新建直播源")
        s.room_id = body.room_id
    s.url = body.url.strip()[:500]
    audit(db, u, "source", s.id, "update", data)
    db.commit()
    return ser.source(s)


@router.delete("/{sid}")
def delete_source(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Delete a source and its recordings.  Finished jobs / published titles are
    kept for history (the row is soft-deleted), unfinished waiting jobs are
    canceled; a source that is recording or rendering must be stopped first."""
    s = _get(db, sid)
    if s.state == "RECORDING":
        raise APIError(409, "recording", "正在录制，请先点“停用”，等录制停止（约半分钟）后再删除")
    busy = db.scalars(select(Job).where(Job.source_id == sid, Job.stage.not_in(list(S.TERMINAL_STAGES)),
                                        (Job.hold.is_(None)) | (Job.hold.not_in(list(S.FINAL_HOLDS))))).all()
    started = [j for j in busy if j.stage != S.WAITING_MATERIAL or j.lease_owner]
    if started:
        raise APIError(409, "jobs_running",
                       f"有 {len(started)} 个任务正在制作或上传（#{', #'.join(str(j.id) for j in started)}），"
                       "请等它们完成或先取消")
    for j in busy:
        j.hold = S.CANCELED
        j.error_code, j.error_message = "source_deleted", "直播源已删除"
        db.execute(update(RangeReservation).where(RangeReservation.job_id == j.id,
                                                  RangeReservation.state == "reserved").values(state="released"))
    freed = 0
    for m in db.scalars(select(MediaFile).where(MediaFile.source_id == sid, MediaFile.status != "deleted")):
        try:
            pth = Path(m.path)
            if pth.exists():
                freed += pth.stat().st_size
                pth.unlink()
        except OSError:
            pass
        m.status, m.deleted_at = "deleted", utcnow()
    db.execute(update(RecordingSession).where(RecordingSession.source_id == sid,
                                              RecordingSession.status.in_(["active", "capped"]))
               .values(status="ended", ended_at=utcnow()))
    s.enabled = False
    s.state = "PAUSED"
    s.cookie_enc = None
    s.deleted_at = utcnow()
    s.room_id = f"{s.room_id}#del{s.id}"[:64]      # the same room can be added again
    alerts.resolve_alert(db, "cookie_invalid", "source", sid)
    alerts.resolve_alert(db, "record_failing", "source", sid)
    audit(db, u, "source", sid, "delete", {"canceled_jobs": [j.id for j in busy], "freed_bytes": freed})
    db.commit()
    return {"ok": True, "canceled_jobs": [j.id for j in busy], "freed_mb": round(freed / 1e6, 1),
            "message": f"已删除，释放 {freed / 1e9:.2f} GB" + (f"，取消了 {len(busy)} 个等待中的任务" if busy else "")}


class CookieIn(BaseModel):
    cookie: str = Field(min_length=10, max_length=8000)


@router.put("/{sid}/cookie")
def set_cookie(sid: int, body: CookieIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    s = _get(db, sid)
    from ..recorder.cookies import normalize_cookie
    s.cookie_enc = encrypt(normalize_cookie(body.cookie))
    s.cookie_status = "unknown"
    if s.state == "AUTH_REQUIRED":
        s.state = "OFFLINE"
    s.next_check_at = utcnow()
    audit(db, u, "source", sid, "set_cookie")
    db.commit()
    return ser.source(s)


@router.delete("/{sid}/cookie")
def clear_cookie(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    s = _get(db, sid)
    s.cookie_enc, s.cookie_status = None, "unset"
    audit(db, u, "source", sid, "clear_cookie")
    db.commit()
    return ser.source(s)


@router.post("/{sid}/probe")
def probe(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    from ..db import session_scope
    from ..recorder import cookies
    s = _get(db, sid)
    cands = cookies.candidates(db, s)
    db.commit()
    try:
        st, mode = cookies.status_with_fallback(session_scope, sid, get_adapter(s.adapter, s.adapter_config),
                                                s.room_id, cands)
    except AdapterError as e:
        raise APIError(400, f"adapter_{e.kind}", str(e))
    db.refresh(s)
    if mode == "source":
        s.cookie_status = "ok"
    alerts.resolve_alert(db, "cookie_invalid", "source", sid)
    if s.state == "AUTH_REQUIRED":
        s.state = "OFFLINE"
    s.live_info = {**st.public(), "cookie_mode": mode}
    db.commit()
    return {"status": st.public(), "has_stream": bool(st.stream_url), "cookie_mode": mode,
            "cookie_mode_label": cookies.MODE_LABEL[mode]}


class RecordTestIn(BaseModel):
    seconds: int = Field(20, ge=5, le=60)


@router.post("/{sid}/record-test")
def record_test(sid: int, body: RecordTestIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Record a short clip right now to prove cookie + stream URL + FFmpeg work end to end."""
    from ..db import session_scope
    from ..recorder import cookies
    s = _get(db, sid)
    cands = cookies.candidates(db, s)
    db.commit()
    try:
        st, mode = cookies.status_with_fallback(session_scope, sid, get_adapter(s.adapter, s.adapter_config),
                                                s.room_id, cands)
    except AdapterError as e:
        raise APIError(400, f"adapter_{e.kind}", str(e))
    if not st.is_live or not st.stream_url:
        raise APIError(409, "not_live", "直播间当前未开播，无法录制测试；可在开播后再试")
    out_dir = get_settings().previews_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"rectest_{sid}_{uuid.uuid4().hex[:8]}.ts"
    out = out_dir / name
    hdr = "".join(f"{k}: {v}\r\n" for k, v in st.stream_headers.items() if k.lower() != "user-agent")
    args = ["-rw_timeout", "15000000"]
    if st.stream_headers.get("User-Agent"):
        args += ["-user_agent", st.stream_headers["User-Agent"]]
    if hdr:
        args += ["-headers", hdr]
    args += ["-i", st.stream_url, "-t", str(body.seconds), "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
             "-f", "mpegts", str(out)]
    try:
        run_ffmpeg(args, timeout=body.seconds + 40)
        info = ffprobe(out)
    except FFmpegError as e:
        raise APIError(502, "record_failed", f"录制测试失败：{redact(str(e))[-400:]}")
    return {"ok": info.has_video and info.has_audio, "file": f"/api/v1/system/previews/{name}",
            "duration_s": round(info.duration_us / US, 1), "width": info.width, "height": info.height,
            "video_codec": info.vcodec, "audio_codec": info.acodec, "audio_channels": info.channels,
            "quality": st.quality, "title": st.title, "cookie_mode": mode,
            "cookie_mode_label": cookies.MODE_LABEL[mode]}


@router.post("/{sid}/enable")
def enable(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    s = _get(db, sid)
    s.enabled = True
    if s.state == "PAUSED":
        s.state = "OFFLINE"
    s.next_check_at = utcnow()
    audit(db, u, "source", sid, "enable")
    db.commit()
    return ser.source(s)


@router.post("/{sid}/disable")
def disable(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    s = _get(db, sid)
    s.enabled = False
    audit(db, u, "source", sid, "disable")
    db.commit()
    return ser.source(s)


@router.get("/{sid}/material")
def source_material(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    from .. import settings_store
    s = _get(db, sid)
    pc = settings_store.get(db, "pipeline")
    pad = int(float(pc.get("speech_pad_s", 0.7)) * US)
    cands, stats = material.candidates_for_source(db, s.id, pad, min_len_us=min(pc["selection_tiers"]) * US)
    cands.sort(key=lambda c: -c.length_us)
    return {"stats": stats, "target_s": pc["target_seconds"], "buffer_s": pc["material_buffer_seconds"],
            "longest": [{"session_id": c.session_id, "start_s": round(c.start_us / US, 1),
                         "length_s": round(c.length_us / US, 1)} for c in cands[:30]]}


@router.get("/{sid}/sessions")
def sessions(sid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    _get(db, sid)
    out = []
    for sess in db.scalars(select(RecordingSession).where(RecordingSession.source_id == sid)
                           .order_by(RecordingSession.id.desc()).limit(30)):
        files = db.scalars(select(MediaFile).where(MediaFile.session_id == sess.id)
                           .order_by(MediaFile.run_no, MediaFile.seq)).all()
        speech_us = sum(e - s for s, e in iv.normalize(
            [(x.start_us, x.end_us) for x in db.scalars(select(SpeechInterval).where(SpeechInterval.session_id == sess.id))]))
        out.append({
            "id": sess.id, "live_key": sess.live_key, "title": sess.title, "status": sess.status,
            "started_at": ser.iso(sess.started_at), "ended_at": ser.iso(sess.ended_at), "is_upload": sess.is_upload,
            "speech_s": round(speech_us / US, 1),
            "files": [{"id": f.id, "run_no": f.run_no, "seq": f.seq, "status": f.status, "vad_status": f.vad_status,
                       "offset_s": round(f.session_offset_us / US, 1),
                       "duration_s": round((f.duration_us or 0) / US, 1), "gap_before": f.gap_before,
                       "width": f.width, "height": f.height, "error": f.vad_error,
                       "url": f"/api/v1/sources/{sid}/media/{f.id}"} for f in files],
        })
    return {"items": out}


@router.get("/{sid}/media/{mid}")
def media_content(sid: int, mid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    from .files import ranged_file
    f = db.get(MediaFile, mid)
    if f is None or f.source_id != sid or f.status == "deleted":
        raise APIError(404, "not_found", "文件不存在")
    return ranged_file(f.path, "video/mp2t")


@router.post("/{sid}/upload-recording")
async def upload_recording(sid: int, file: UploadFile = File(...), title: str = Form(""),
                           db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Local video as a test input or as a fallback when recording failed."""
    s = _get(db, sid)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".mp4", ".mkv", ".ts", ".flv", ".mov", ".m4v"):
        raise APIError(422, "bad_type", "只支持 mp4 / mkv / ts / flv / mov 视频")
    d = get_settings().recordings_dir / f"src_{s.id}" / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"upload_{uuid.uuid4().hex[:12]}{ext}"
    tmp = dest.with_suffix(ext + ".partial")
    with open(tmp, "wb") as out:
        while True:
            chunk = await file.read(8 * 1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
    try:
        info = ffprobe(tmp, timeout=120)
    except FFmpegError as e:
        tmp.unlink(missing_ok=True)
        raise APIError(422, "bad_media", f"无法读取视频：{e}")
    if not info.has_video or not info.has_audio:
        tmp.unlink(missing_ok=True)
        raise APIError(422, "bad_media", "视频必须同时包含画面和声音")
    tmp.rename(dest)
    now = utcnow()
    sess = RecordingSession(source_id=s.id, live_key=f"upload-{uuid.uuid4().hex[:10]}", started_at=now,
                            ended_at=now, status="ended", run_count=1, is_upload=True,
                            title=(title or file.filename or "")[:250])
    db.add(sess)
    db.flush()
    db.add(MediaFile(source_id=s.id, session_id=sess.id, run_no=0, seq=0, path=str(dest), session_offset_us=0,
                     duration_us=info.duration_us, status="closed", closed_at=now))
    audit(db, u, "source", s.id, "upload_recording", {"file": file.filename, "duration_s": info.duration_us / US})
    db.commit()
    return {"ok": True, "session_id": sess.id, "duration_s": round(info.duration_us / US, 1),
            "width": info.width, "height": info.height}


@router.get("/{sid}/latest-frame")
def latest_frame(sid: int, at_s: float | None = None, db: Session = Depends(get_db),
                 u: User = Depends(current_user)):
    """A real frame of this source's latest recording, for the template editor (``at_s``: the
    second to show, from the editor's frame slider)."""
    from .files import frame_png_response, pick_frame_at
    f = db.scalar(select(MediaFile).where(MediaFile.source_id == sid, MediaFile.status == "ok")
                  .order_by(MediaFile.id.desc()).limit(1))
    if f is None:
        raise APIError(404, "no_media", "该直播源还没有可用录像；可先上传一段本地录像")
    return frame_png_response(f.path, pick_frame_at(f.duration_us, at_s), f.width, f.height, f.duration_us)
