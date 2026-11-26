from __future__ import annotations

import json
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .. import settings_store
from ..core import titles as T
from ..db import get_db, utcnow
from ..jobs import states as S
from ..models import (Channel, Job, JobStep, LiveSource, Publication, RangeReservation, Template, TitleRecord,
                      User)
from ..notify import alerts
from . import serializers as ser
from .deps import APIError, audit, current_user, idem_lookup, idem_store, page_params
from .files import ranged_file

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])
US = 1_000_000


def _get(db: Session, jid: int) -> Job:
    j = db.get(Job, jid)
    if j is None:
        raise APIError(404, "not_found", "任务不存在")
    return j


def _names(db: Session):
    return ({s.id: s.display_name or s.room_id for s in db.scalars(select(LiveSource))},
            {c.id: c.title for c in db.scalars(select(Channel))})


@router.get("")
def list_jobs(status: str | None = None, source_id: int | None = None, page: int = 1, size: int = 20,
              db: Session = Depends(get_db), u: User = Depends(current_user)):
    page, size = page_params(page, size)
    q = select(Job)
    if source_id:
        q = q.where(Job.source_id == source_id)
    if status == "active":
        q = q.where(Job.stage.not_in(list(S.TERMINAL_STAGES)), (Job.hold.is_(None)) | (Job.hold.not_in(["FAILED", "CANCELED"])))
    elif status == "problem":
        q = q.where(Job.hold.in_([S.BLOCKED, S.FAILED, S.UNKNOWN_REMOTE_RESULT]))
    elif status == "done":
        q = q.where(Job.stage.in_(list(S.TERMINAL_STAGES)))
    elif status:
        q = q.where((Job.hold == status) | ((Job.stage == status) & Job.hold.is_(None)))
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    rows = db.scalars(q.order_by(Job.id.desc()).offset((page - 1) * size).limit(size)).all()
    sn, cn = _names(db)
    return {"items": [ser.job(j, sn.get(j.source_id, ""), cn.get(j.channel_id, "")) for j in rows],
            "total": total, "page": page, "size": size}


@router.get("/{jid}")
def job_detail(jid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    j = _get(db, jid)
    sn, cn = _names(db)
    steps = [{"stage": s.stage, "status": s.status, "attempt": s.attempt, "started_at": ser.iso(s.started_at),
              "finished_at": ser.iso(s.finished_at), "duration_s": s.duration_s, "error": s.error,
              "note": (s.detail or {}).get("note")}
             for s in db.scalars(select(JobStep).where(JobStep.job_id == jid).order_by(JobStep.id.desc()).limit(100))]
    resv = [{"session_id": r.session_id, "start_s": round(r.start_us / US, 2), "end_s": round(r.end_us / US, 2),
             "length_s": round((r.end_us - r.start_us) / US, 2), "order": r.timeline_order, "state": r.state}
            for r in db.scalars(select(RangeReservation).where(RangeReservation.job_id == jid)
                                .order_by(RangeReservation.timeline_order))]
    pub = db.scalar(select(Publication).where(Publication.job_id == jid))
    wd = Path(j.work_dir) if j.work_dir else None
    qc = meta = None
    if wd and (wd / "qc_report.json").exists():
        qc = json.loads((wd / "qc_report.json").read_text())
        for w in (qc.get("speech") or {}).get("windows", []):
            w.pop("segments", None)
    if wd and (wd / "metadata.json").exists():
        meta = json.loads((wd / "metadata.json").read_text())
    final = (j.output or {}).get("final") or {}
    return {
        **ser.job(j, sn.get(j.source_id, ""), cn.get(j.channel_id, "")),
        "steps": steps, "reservations": resv, "qc_report": qc, "metadata": meta,
        "material": (j.output or {}).get("material"),
        "publication": None if pub is None else {
            "status": pub.status, "video_id": pub.video_id, "confirmed_offset": pub.confirmed_offset,
            "file_size": pub.file_size, "thumbnail_set": pub.thumbnail_set, "privacy": pub.privacy_applied,
            "publish_at": ser.iso(pub.publish_at), "published_at": ser.iso(pub.published_at),
            "remote_status": pub.remote_status,
            "url": f"https://youtu.be/{pub.video_id}" if pub.video_id else None},
        "has_video": bool(final.get("path") and Path(final["path"]).exists()),
        "has_thumbnail": bool(wd and (wd / "thumbnail.jpg").exists()),
        "config_snapshot": j.config_snapshot,
    }


class CreateJobIn(BaseModel):
    source_id: int
    manual_redo: bool = False
    kind: str = Field("long", pattern="^(long|short)$")


@router.post("")
def create_job(body: CreateJobIn, request: Request, db: Session = Depends(get_db), u: User = Depends(current_user)):
    replay = idem_lookup(db, request, "jobs.create")
    if replay:
        return replay
    src = db.get(LiveSource, body.source_id)
    if src is None:
        raise APIError(404, "not_found", "直播源不存在")
    tpl_id = src.short_template_id if body.kind == "short" else src.template_id
    if not src.channel_id or not tpl_id:
        raise APIError(422, "incomplete", "直播源需要先绑定频道和" + ("Shorts 竖屏模板" if body.kind == "short" else "模板"))
    tpl = db.get(Template, tpl_id)
    if not tpl or not tpl.current_version_id:
        raise APIError(422, "incomplete", "模板没有可用版本")
    all_s = settings_store.get_all(db)
    snap = {k: all_s[k] for k in ("pipeline", "encode", "qc", "vad", "title", "shorts")}
    snap["manual"] = True          # "立即创建任务": not counted in the automatic daily limits
    j = Job(source_id=src.id, channel_id=src.channel_id, stage=S.WAITING_MATERIAL, kind=body.kind,
            template_version_id=tpl.current_version_id, config_snapshot=snap, output={},
            manual_redo=body.manual_redo, priority=50)
    db.add(j)
    db.flush()
    audit(db, u, "job", j.id, "create", {"source_id": src.id})
    db.commit()
    out = ser.job(j)
    idem_store(db, request, "jobs.create", 200, out)
    return out


class RetryIn(BaseModel):
    from_stage: str | None = Field(None, description="重做的阶段，如 GENERATING 重新生成标题封面")


RESTARTABLE = {S.WAITING_MATERIAL, S.RENDERING, S.QC, S.GENERATING, S.UPLOADING, S.PROCESSING}


@router.post("/{jid}/retry")
def retry(jid: int, body: RetryIn, request: Request, db: Session = Depends(get_db), u: User = Depends(current_user)):
    replay = idem_lookup(db, request, f"jobs.retry.{jid}")
    if replay:
        return replay
    j = db.get(Job, jid, with_for_update=True)
    if j is None:
        raise APIError(404, "not_found", "任务不存在")
    if j.lease_owner and j.lease_until and j.lease_until > utcnow():
        raise APIError(409, "running", "任务正在执行，不能重试")
    if j.hold == S.CANCELED:
        raise APIError(409, "canceled", "已取消的任务不能重试；请新建任务")
    if j.hold == S.UNKNOWN_REMOTE_RESULT:
        raise APIError(409, "unknown_remote", "请先在“核对远端结果”中确认 YouTube 上是否已有该视频")
    pub = db.scalar(select(Publication).where(Publication.job_id == jid))
    if (not body.from_stage and j.stage == S.PROCESSING and j.error_code == "video_deleted"
            and pub is not None and pub.video_id):
        # the video is gone from YouTube: re-checking it again is pointless, so "retry" means
        # upload the same final file again (still verified against YouTube first)
        try:
            out = reupload(jid, db, u)
        except APIError as e:
            if e.code != "still_exists":
                raise
            # it is back on YouTube after all: fall through to a normal re-check
        else:
            idem_store(db, request, f"jobs.retry.{jid}", 200, out)
            return out
    if body.from_stage:
        if body.from_stage not in RESTARTABLE:
            raise APIError(422, "invalid", "不能从该阶段重做")
        order = S.STAGES.index
        if pub and pub.video_id and order(body.from_stage) < order(S.PROCESSING):
            raise APIError(409, "already_uploaded", "视频已上传，只能重做平台处理/发布阶段")
        if order(body.from_stage) > order(j.stage) and j.stage not in S.TERMINAL_STAGES:
            raise APIError(422, "invalid", "不能跳到尚未到达的阶段")
        if body.from_stage == S.GENERATING:
            # regenerate title + cover
            db.execute(TitleRecord.__table__.delete().where(TitleRecord.job_id == jid))
            if j.work_dir:
                for n in ("thumbnail.jpg", "thumbnail.json", "metadata.json"):
                    (Path(j.work_dir) / n).unlink(missing_ok=True)
        if body.from_stage == S.WAITING_MATERIAL and j.kind != "upload":
            db.execute(update(RangeReservation).where(RangeReservation.job_id == jid,
                                                      RangeReservation.state == "reserved").values(state="released"))
        j.stage = body.from_stage
    j.hold = None
    j.attempt = 0
    if (j.output or {}).get("map_failures"):
        j.output = {k: v for k, v in j.output.items() if k != "map_failures"}
    j.next_run_at = utcnow()
    j.error_code = j.error_message = None
    alerts.resolve_alert(db, "job_failed", "job", jid)
    alerts.resolve_alert(db, "qc_blocked", "job", jid)
    audit(db, u, "job", jid, "retry", {"from_stage": body.from_stage})
    db.commit()
    out = ser.job(j)
    idem_store(db, request, f"jobs.retry.{jid}", 200, out)
    return out


@router.post("/{jid}/cancel")
def cancel(jid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    j = db.get(Job, jid, with_for_update=True)
    if j is None:
        raise APIError(404, "not_found", "任务不存在")
    if j.stage in S.TERMINAL_STAGES:
        raise APIError(409, "finished", "任务已完成")
    pub = db.scalar(select(Publication).where(Publication.job_id == jid))
    if pub and pub.status in ("finalizing", "unknown"):
        raise APIError(409, "remote_uncertain", "上传结果尚不确定，不能直接取消；请先核对远端结果")
    j.hold = S.CANCELED
    # release reserved material unless something already exists remotely
    if not (pub and pub.video_id):
        db.execute(update(RangeReservation).where(RangeReservation.job_id == jid,
                                                  RangeReservation.state == "reserved").values(state="released"))
    audit(db, u, "job", jid, "cancel")
    db.commit()
    return ser.job(j)


class UnknownIn(BaseModel):
    action: str = Field(pattern="^(exists|reupload)$")
    video_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_\-]{6,20}$")


@router.post("/{jid}/resolve-unknown")
def resolve_unknown(jid: int, body: UnknownIn, request: Request, db: Session = Depends(get_db),
                    u: User = Depends(current_user)):
    """Human decision after an uncertain upload: the video exists (give its id) or re-upload."""
    j = db.get(Job, jid, with_for_update=True)
    if j is None or j.hold != S.UNKNOWN_REMOTE_RESULT:
        raise APIError(409, "invalid_state", "任务不处于“远端结果待核对”状态")
    pub = db.scalar(select(Publication).where(Publication.job_id == jid))
    if body.action == "exists":
        if not body.video_id:
            raise APIError(422, "invalid", "请填写 YouTube 视频 ID")
        pub.video_id, pub.status, pub.confirmed_offset = body.video_id, "uploaded", pub.file_size
        j.stage = S.PROCESSING
    else:
        pub.session_url_enc, pub.status, pub.confirmed_offset = None, "intent", 0
        j.stage = S.UPLOADING
    j.hold, j.attempt, j.next_run_at = None, 0, utcnow()
    alerts.resolve_alert(db, "remote_unknown", "job", jid, note="已人工核对")
    audit(db, u, "job", jid, "resolve_unknown", body.model_dump())
    db.commit()
    return ser.job(j)


REUPLOADABLE = {"video_deleted", "video_not_found"}


@router.post("/{jid}/reupload")
def reupload(jid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """The uploaded video is gone from YouTube (deleted in Studio or removed by YouTube):
    send the same final file again.  Checked against YouTube first so a video that still
    exists is never uploaded twice."""
    from ..jobs.handlers import _yt_client
    from ..youtube import client as Y
    j = db.get(Job, jid, with_for_update=True)
    if j is None:
        raise APIError(404, "not_found", "任务不存在")
    if j.lease_owner and j.lease_until and j.lease_until > utcnow():
        raise APIError(409, "running", "任务正在执行，请稍后再试")
    pub = db.scalar(select(Publication).where(Publication.job_id == jid))
    if pub is None or not pub.video_id:
        raise APIError(409, "not_uploaded", "视频还没有上传到 YouTube")
    if j.stage != S.PROCESSING or j.hold not in (S.BLOCKED, S.FAILED, S.RETRY_WAIT) or j.error_code not in REUPLOADABLE:
        raise APIError(409, "invalid_state", "只有“YouTube 上查不到视频 / 视频已被删除”的任务可以重新上传")
    ch = db.get(Channel, pub.channel_id)
    try:
        client, _ = _yt_client(db, ch)
        v = client.video_status(pub.video_id)
    except S.StageError as e:
        raise APIError(409, e.code, e.message)
    except Y.YouTubeError as e:
        raise APIError(502, "youtube_error", f"无法向 YouTube 核对该视频：{e}")
    if v is not None and (v.get("status") or {}).get("uploadStatus") != "deleted":
        raise APIError(409, "still_exists", "YouTube 上仍能查到这个视频，不能重新上传；请点“立即重试”继续处理")
    old = pub.video_id
    pub.video_id = None
    pub.session_url_enc = None
    pub.session_created_at = None
    pub.status = "intent"
    pub.confirmed_offset = 0
    pub.thumbnail_set = False
    pub.privacy_applied = None
    pub.publish_at = None
    pub.remote_status = {"previous_deleted_video_id": old}
    pub.updated_at = utcnow()
    j.stage, j.hold, j.attempt, j.next_run_at = S.UPLOADING, None, 0, utcnow()
    j.error_code = j.error_message = None
    alerts.resolve_alert(db, "job_failed", "job", jid, note="原视频已在 YouTube 删除，重新上传")
    audit(db, u, "job", jid, "reupload", {"old_video_id": old})
    db.commit()
    return ser.job(j)


class OverrideIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)


@router.post("/{jid}/override-title")
def override_title(jid: int, body: OverrideIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Manual title before upload (still checked for duplicates and forbidden characters)."""
    j = db.get(Job, jid, with_for_update=True)
    if j is None:
        raise APIError(404, "not_found", "任务不存在")
    pub = db.scalar(select(Publication).where(Publication.job_id == jid))
    if pub is not None:
        raise APIError(409, "already_uploading", "上传已开始，请在 YouTube Studio 修改标题")
    hist = [t for t in db.scalars(select(TitleRecord.title).where(TitleRecord.channel_id == j.channel_id,
                                                                  TitleRecord.job_id != jid))]
    pol = T.TitlePolicy(min_len=1, similarity_threshold=1.01)
    chk = T.check_title(body.title, hist, pol)
    bad = [r for r in chk.reasons if r in ("duplicate", "forbidden_char", "control_char") or r.startswith("too_long")]
    if bad:
        raise APIError(422, "invalid_title", "标题不可用：" + "、".join(bad))
    db.execute(TitleRecord.__table__.delete().where(TitleRecord.job_id == jid))
    db.add(TitleRecord(channel_id=j.channel_id, job_id=jid, title=body.title, normalized=chk.normalized[:255],
                       source="manual"))
    j.title = body.title
    if j.work_dir and (Path(j.work_dir) / "metadata.json").exists():
        mp = Path(j.work_dir) / "metadata.json"
        m = json.loads(mp.read_text())
        m["title"], m["title_source"] = body.title, "manual"
        mp.write_text(json.dumps(m, ensure_ascii=False, indent=2))
    audit(db, u, "job", jid, "override_title", {"title": body.title})
    db.commit()
    return ser.job(j)


@router.get("/{jid}/video")
def job_video(jid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    j = _get(db, jid)
    p = ((j.output or {}).get("final") or {}).get("path")
    if not p:
        raise APIError(404, "not_found", "成片不存在")
    return ranged_file(p, "video/mp4")


@router.get("/{jid}/thumbnail")
def job_thumbnail(jid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    j = _get(db, jid)
    if not j.work_dir:
        raise APIError(404, "not_found", "封面不存在")
    return ranged_file(Path(j.work_dir) / "thumbnail.jpg", "image/jpeg")


@router.post("/{jid}/thumbnail/resend")
def resend_thumbnail(jid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Send the job's cover to its YouTube video again, e.g. after the channel was verified
    (a new channel may not set custom thumbnails until then; the video went out without one)."""
    from ..jobs.handlers import _yt_client
    from ..youtube import client as Y
    j = _get(db, jid)
    pub = db.scalar(select(Publication).where(Publication.job_id == jid))
    if pub is None or not pub.video_id:
        raise APIError(409, "not_uploaded", "视频还没有上传到 YouTube")
    meta_p = Path(j.work_dir) / "metadata.json" if j.work_dir else None
    meta = json.loads(meta_p.read_text()) if meta_p and meta_p.exists() else {}
    jpeg = Path((meta.get("thumbnail") or {}).get("path") or (Path(j.work_dir or "/nonexistent") / "thumbnail.jpg"))
    if not jpeg.exists():
        raise APIError(404, "no_thumbnail", "这个任务没有封面图（Shorts 不生成封面）")
    ch = db.get(Channel, j.channel_id)
    try:
        client, _ = _yt_client(db, ch)
        client.set_thumbnail(pub.video_id, jpeg)
    except S.StageError as e:
        raise APIError(409, e.code, e.message)
    except Y.YouTubeError as e:
        if e.kind == "auth" and e.status == 403:
            raise APIError(403, "thumbnail_forbidden",
                           "YouTube 仍不允许这个频道上传自定义封面：用频道的 Google 账号打开 https://www.youtube.com/verify "
                           "完成手机验证（新频道可能还要等最多 24 小时）后再试")
        raise APIError(502, "youtube_error", f"YouTube 返回错误：{e}")
    pub.thumbnail_set = True
    pub.remote_status = {k: v for k, v in (pub.remote_status or {}).items() if k != "thumbnail_error"}
    alerts.resolve_alert(db, "job_failed", "channel", j.channel_id, note="已重新设置封面")
    audit(db, u, "job", jid, "resend_thumbnail", {"video_id": pub.video_id})
    db.commit()
    return {"ok": True, "video_id": pub.video_id}


@router.get("/{jid}/frames/{n}")
def job_frame(jid: int, n: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    j = _get(db, jid)
    if not j.work_dir or not 0 <= n < 20:
        raise APIError(404, "not_found", "截图不存在")
    return ranged_file(Path(j.work_dir) / "frames" / f"frame_{n}.png", "image/png")
