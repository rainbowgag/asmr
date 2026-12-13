"""Stage handlers.  Each takes (job_id, heartbeat) and returns an Outcome or
raises Retryable / Blocked / Fatal.  Handlers are idempotent: they check
completion evidence (files + hashes + DB records) before redoing work, so a
restart in the middle of any stage resumes without duplicating effort."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from .. import settings_store
from ..config import get_settings
from ..core import intervals as iv
from ..core import titles as T
from ..core.geometry import LayoutError, resolve_layout
from ..core.selection import select_ranges
from ..db import session_scope, utcnow
from ..media.ffmpeg import Cancelled, FFmpegError, sha256_file
from ..media.frames import collect_frames, rank_frames
from ..media.qc import residual_speech_check, technical_check
from ..media.render import (EncodeParams, Part, concat_parts, mix_bgm, part_done, plan_parts, render_outro_part,
                            render_part)
from ..media.vad import VadConfig
from ..core.template_schema import TemplateSpec
from ..models import (AIRequest, Asset, Channel, Exclusion, Job, JobStep, LiveSource, MediaFile, Publication,
                      RangeReservation, RecordingSession, Template, TemplateVersion, TitleRecord)
from ..notify import alerts
from ..security import decrypt, encrypt
from . import material
from . import states as S
from .system import disk_free_gb, mem_available_mb

log = logging.getLogger(__name__)
US = 1_000_000


# ------------------------------------------------------------- helpers ---
def work_dir(job_id: int) -> Path:
    d = get_settings().jobs_dir / f"job_{job_id:06d}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_json_atomic(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    os.replace(tmp, path)


def _snapshot(job: Job) -> dict:
    return job.config_snapshot or {}


def _cancel_check(hb):
    return (lambda: hb.should_stop()) if hb is not None else None


# ===================================================== WAITING_MATERIAL ===
def _library_session_ok(db, job: Job):
    """Library Shorts: only videos whose frame shape fits the Shorts template."""
    spec = job_spec(db, job) if job.template_version_id else None
    vw, vh = ((spec or {}).get("video") or {}).get("source_width"), ((spec or {}).get("video") or {}).get("source_height")

    def ok(sess) -> bool:
        f = db.scalar(select(MediaFile).where(MediaFile.session_id == sess.id, MediaFile.status == "ok").limit(1))
        if f is None or not f.width or not f.height:
            return False
        return not (vw and vh) or abs(f.width / f.height - vw / vh) / (vw / vh) <= 0.01
    return ok


def _plan_short(db, job: Job, src: LiveSource, snap: dict) -> S.Outcome:
    """A Short: one speech-free clip (default 18 s) from recent recordings,
    or -- for the local library -- from any library video."""
    pc = snap.get("pipeline") or settings_store.get(db, "pipeline")
    sh = {**settings_store.get(db, "shorts"), **(snap.get("shorts") or {})}
    library = src.platform == "upload"
    ls = {**settings_store.get(db, "library_shorts"), **(snap.get("library_shorts") or {})} if library else {}
    item = snap.get("library_item") if library else None     # a video set to "Shorts only"
    if item:
        ls = {**ls, "clip_seconds": item["seconds"], "remove_speech": item["remove_speech"]}
    clip_us = int(float((ls or sh).get("clip_seconds", 18)) * US)
    pad_us = int(float(pc.get("speech_pad_s", 0.7)) * US)
    since = None if library else utcnow() - timedelta(days=int(sh.get("lookback_days", 3)))
    used: dict[int, list] = {}
    for other in db.scalars(select(Job).where(Job.source_id == src.id, Job.kind == "short", Job.id != job.id,
                                              (Job.hold.is_(None)) | (Job.hold != S.CANCELED))):
        for pc_ in ((other.output or {}).get("plan") or {}).get("pieces", []):
            used.setdefault(int(pc_["session_id"]), []).append((int(pc_["start_us"]), int(pc_["end_us"])))
    if library and item:
        sid = int(item["session_id"])
        sess = db.get(RecordingSession, sid)
        f = db.scalar(select(MediaFile).where(MediaFile.session_id == sid).order_by(MediaFile.seq).limit(1))
        if sess is None or sess.status == "deleted" or f is None or f.status in ("deleted", "bad"):
            return S.Outcome(hold=S.CANCELED, note="这个视频已从素材库删除，不再做 Shorts")
        if item["remove_speech"] and f.vad_status in ("pending", "skipped", "running"):
            return S.Outcome.wait(60, "正在检测视频里的讲话，检测完再截取 Shorts 片段")
        if item["remove_speech"] and f.vad_status != "done":
            raise S.Blocked("upload_vad", f"讲话检测失败：{f.vad_error or f.vad_status}", "job_failed")
        fits = _library_session_ok(db, job)
        cands = material.short_candidates(db, src.id, pad_us, clip_us, None, used,
                                          keep_speech=not item["remove_speech"],
                                          session_ok=lambda s: s.id == sid and fits(s))
        if not cands:
            if not fits(sess):
                raise S.Blocked("shorts_template", "Shorts 模板和这个视频的画面比例不一致，请在素材库给它换一个 Shorts 模板",
                                "job_failed")
            # every usable span of this video is used up: it is finished, the next video gets its turn
            o = dict(sess.upload_shorts or {})
            o["exhausted"] = True
            sess.upload_shorts = o
            what = "无人声片段" if item["remove_speech"] else "片段"
            return S.Outcome(hold=S.CANCELED, note=f"《{sess.title}》已经没有剩余的 {clip_us / US:.0f} 秒{what}，"
                                                   "这个视频的 Shorts 已做完")
    elif library:
        cands = material.short_candidates(db, src.id, pad_us, clip_us, None, used,
                                          keep_speech=not ls.get("remove_speech", True),
                                          session_ok=_library_session_ok(db, job))
        if not cands:
            what = "无人声片段" if ls.get("remove_speech", True) else "片段"
            return S.Outcome.wait(1800, f"素材库里没有足够长的{what}（需要 {clip_us / US:.0f} 秒，"
                                        f"且画面比例和 Shorts 模板一致；新上传的视频检测完讲话后才能用）")
    else:
        cands = material.short_candidates(db, src.id, pad_us, clip_us, since, used)
    if not cands:
        return S.Outcome.wait(1800, f"最近 {sh.get('lookback_days', 3)} 天的录像里没有足够长的无人声片段"
                                    f"（需要 {clip_us / US:.0f} 秒）")
    length, sid, a, b = cands[0]
    start = a + (length - clip_us) // 2          # middle of the longest quiet span
    pieces = [{"order": 0, "source_id": src.id, "session_id": sid, "start_us": start, "end_us": start + clip_us}]
    wd = work_dir(job.id)
    plan = {"pieces": pieces, "total_us": clip_us, "short_version": False, "kind": "short", "job_id": job.id,
            "source_id": src.id, "template_version_id": job.template_version_id, "created_at": utcnow().isoformat()}
    _write_json_atomic(wd / "selection.json", plan)
    job.work_dir = str(wd)
    return S.Outcome.advance(S.PLANNED, f"Shorts 片段：{clip_us / US:.0f} 秒",
                             plan={"pieces": pieces, "total_us": clip_us, "short_version": False},
                             selection_sha256=sha256_file(wd / "selection.json"))


def _plan_upload(db, job: Job, snap: dict) -> S.Outcome:
    """An uploaded file: the whole video, or only its speech-free spans."""
    up = snap.get("upload") or {}
    sid = int(up.get("session_id") or 0)
    f = db.scalar(select(MediaFile).where(MediaFile.session_id == sid).order_by(MediaFile.seq).limit(1))
    if f is None or f.status == "deleted":
        raise S.Blocked("upload_missing", "上传的视频文件已不存在", "job_failed")
    if f.status == "closed":
        return S.Outcome.wait(15, "正在检查上传的视频")
    if f.status != "ok" or not Path(f.path).exists():
        raise S.Blocked("upload_bad", f"上传的视频无法使用：{f.vad_error or f.status}", "job_failed")
    if up.get("remove_speech"):
        if f.vad_status == "pending":
            return S.Outcome.wait(30, "正在检测视频里的讲话")
        if f.vad_status != "done":
            raise S.Blocked("upload_vad", f"讲话检测失败：{f.vad_error or f.vad_status}", "job_failed")
        pc = snap.get("pipeline") or settings_store.get(db, "pipeline")
        pad_us = int(float(pc.get("speech_pad_s", 0.7)) * US)
        m = material.session_material(db, db.get(RecordingSession, sid), pad_us, include_reserved=True)
        min_piece = int(float(up.get("min_piece_seconds", 3)) * US)
        spans = [(a, b) for a, b in m.usable if b - a >= min_piece]
        total = sum(b - a for a, b in spans)
        if total < float(up.get("min_total_seconds", 30)) * US:
            raise S.Blocked("upload_all_speech", f"去掉讲话后只剩 {total / US:.0f} 秒，少于设置的最短 "
                                                 f"{float(up.get('min_total_seconds', 30)):.0f} 秒", "job_failed")
    else:
        cut = [(e.start_us, e.end_us) for e in db.scalars(select(Exclusion).where(Exclusion.session_id == sid))]
        spans = [s for s in iv.subtract([(f.session_offset_us, f.session_offset_us + int(f.duration_us))], cut)
                 if s[1] - s[0] >= US]
        if not spans:
            raise S.Blocked("upload_trimmed", "去掉片头后没有剩下内容", "job_failed")
        total = sum(b - a for a, b in spans)
    pieces = [{"order": i, "source_id": job.source_id, "session_id": sid, "start_us": a, "end_us": b}
              for i, (a, b) in enumerate(spans)]
    wd = work_dir(job.id)
    plan = {"pieces": pieces, "total_us": total, "short_version": False, "kind": "upload", "job_id": job.id,
            "source_id": job.source_id, "template_version_id": job.template_version_id,
            "created_at": utcnow().isoformat()}
    _write_json_atomic(wd / "selection.json", plan)
    job.work_dir = str(wd)
    note = (f"去人声后保留 {len(pieces)} 段，共 {total / US / 60:.1f} 分钟" if up.get("remove_speech")
            else f"整段视频 {total / US / 60:.1f} 分钟")
    return S.Outcome.advance(S.PLANNED, note, plan={"pieces": pieces, "total_us": total, "short_version": False},
                             selection_sha256=sha256_file(wd / "selection.json"))


INSUFFICIENT = "insufficient"     # Exclusion.reason: a broadcast given up for too little material


def _session_ready(db, sess: RecordingSession) -> bool:
    """Finished and fully checked: its usable material will not grow any more."""
    if sess.status in ("active", "capped"):
        return False
    return db.scalar(select(MediaFile.id).where(
        MediaFile.session_id == sess.id, MediaFile.status != "deleted",
        (MediaFile.status.in_(["recording", "closed"])) | (MediaFile.vad_status == "pending")).limit(1)) is None


def _pick_session(db, src: LiveSource, cands: list, pc: dict, buffer_us: int, after_stream: bool):
    """pipeline.single_session: the material of one broadcast only, oldest first.

    A finished broadcast whose speech-free material is not enough for a video (nor for
    the shorter version, when that is allowed) is given up -- excluded for good -- so it
    is never joined with the next broadcast.  Returns (candidates, usable µs, allow_short)
    or an Outcome to wait."""
    per: dict[int, int] = {}
    for c in cands:
        per[c.session_id] = per.get(c.session_id, 0) + (c.end_us - c.start_us)
    short_us = int(pc.get("short_min_seconds", 1800)) * US
    short_ok = pc.get("shortfall_policy") == "short_after_end"
    waiting = None
    for sess in db.scalars(select(RecordingSession).where(
            RecordingSession.source_id == src.id, RecordingSession.is_upload.is_(False),
            RecordingSession.status != "deleted").order_by(RecordingSession.started_at)):
        have = per.get(sess.id, 0)
        if db.scalar(select(Exclusion.id).where(Exclusion.session_id == sess.id,
                                                Exclusion.reason == INSUFFICIENT).limit(1)):
            continue
        ready = _session_ready(db, sess)
        if have >= buffer_us and (ready or not after_stream):
            return [c for c in cands if c.session_id == sess.id], have, False
        if not ready:
            waiting = waiting or (sess, have)
            continue
        if short_ok and have >= short_us:
            return [c for c in cands if c.session_id == sess.id], have, True
        if not db.scalar(select(MediaFile.id).where(MediaFile.session_id == sess.id,
                                                    MediaFile.status != "deleted").limit(1)):
            continue            # nothing recorded (or already cleaned up): nothing to give up
        # give it up for long videos (a zero-length marker: Shorts may still use its material)
        db.add(Exclusion(session_id=sess.id, start_us=0, end_us=0, reason=INSUFFICIENT))
        need = short_us if short_ok else buffer_us
        log.info("source %s: broadcast %s given up (%.1f of %.0f min usable)", src.id, sess.id,
                 have / US / 60, need / US / 60)
        st = alerts.raise_alert(db, "material_discarded", "source", src.id,
                           f"{sess.started_at.astimezone(ZoneInfo(get_settings().timezone)):%m-%d %H:%M} 开播的这场直播去掉讲话后"
                           f"只有 {have / US / 60:.1f} 分钟可用素材，不够一条视频（需要 {need / US / 60:.0f} 分钟），已放弃，"
                           "不会和下一场直播合并", severity="info", object_name=src.display_name,
                           detail={"session_id": sess.id, "usable_minutes": round(have / US / 60, 1),
                                   "action": "这一场不做长视频，等下一场直播"})
        st.active, st.resolved_at = False, utcnow()   # a one-off notice: no reminders, nothing to fix
    if waiting is not None:
        sess, have = waiting
        return S.Outcome.wait(300, f"本场直播素材：可用 {have / US / 60:.1f} 分钟，需要 {buffer_us / US / 60:.0f} 分钟"
                                   "（只用同一场直播的素材，下播后不够就放弃这一场）")
    return S.Outcome.wait(300, "等待下一场直播（只用同一场直播的素材）")


def handle_waiting_material(job_id: int, hb) -> S.Outcome:
    with session_scope() as db:
        job = db.get(Job, job_id)
        src = db.get(LiveSource, job.source_id)
        snap = _snapshot(job)
        if job.kind == "short":
            return _plan_short(db, job, src, snap)
        if job.kind == "upload":
            return _plan_upload(db, job, snap)
        # long videos: at most channel.daily_limit are made per local day; once made,
        # they are published right away (no upload queue)
        # (a job created by hand is neither limited nor counted)
        ch = db.get(Channel, job.channel_id) if job.channel_id else None
        if ch is not None and not S.is_manual(job):
            tz = ZoneInfo(ch.timezone or "Asia/Shanghai")
            now_l = datetime.now(tz)
            day0 = now_l.replace(hour=0, minute=0, second=0, microsecond=0)
            ids = list(db.scalars(select(JobStep.job_id).join(Job, Job.id == JobStep.job_id).where(
                Job.kind == "long", Job.channel_id == ch.id, Job.id != job.id,
                (Job.hold.is_(None)) | (Job.hold.not_in([S.CANCELED, S.FAILED])),
                JobStep.stage == S.WAITING_MATERIAL, JobStep.status == "ok",
                JobStep.finished_at >= day0.astimezone(timezone.utc)).distinct()))
            made = sum(1 for j in db.scalars(select(Job).where(Job.id.in_(ids))) if not S.is_manual(j)) if ids else 0
            cap = max(1, int(ch.daily_limit or 1))
            if made >= cap:
                nxt = day0 + timedelta(days=1, minutes=5)
                return S.Outcome.wait((nxt - now_l).total_seconds(),
                                      f"今天已合成 {made} 条长视频（每天 {cap} 条），明天再合成")
        pc = dict(snap.get("pipeline") or settings_store.get(db, "pipeline"))
        live_pc = settings_store.get(db, "pipeline")
        for k in ("shortfall_policy", "short_min_seconds", "single_session"):   # follow the current setting, also for waiting jobs
            pc[k] = live_pc.get(k, pc.get(k))
        target_us = int(pc["target_seconds"]) * US
        tiers = pc.get("selection_tiers", [300, 120, 60])
        pad_us = int(float(pc.get("speech_pad_s", 0.7)) * US)
        after_stream = pc.get("decision_mode") == "after_stream"
        cands, stats = material.candidates_for_source(db, src.id, pad_us, ended_only=after_stream,
                                                      min_len_us=min(tiers) * US)
        live_now = stats["active_sessions"] > 0 or src.state in ("LIVE", "RECORDING")
        buffer_us = int(pc.get("material_buffer_seconds", 3900)) * US
        have = stats["usable_ge_min_us"]

        allow_short = False
        if pc.get("single_session"):
            # each broadcast on its own: never mix two broadcasts in one video; a finished
            # broadcast that cannot make a video by itself is given up
            picked = _pick_session(db, src, cands, pc, buffer_us, after_stream)
            if isinstance(picked, S.Outcome):
                return picked
            cands, have, allow_short = picked
        elif have < buffer_us:
            short_ok = (pc.get("shortfall_policy") == "short_after_end" and not live_now
                        and have >= int(pc.get("short_min_seconds", 1800)) * US)
            if not short_ok:
                return S.Outcome.wait(300, f"素材不足：可用 {have / US / 60:.1f} 分钟，需要缓冲 "
                                           f"{buffer_us / US / 60:.0f} 分钟", material=stats)
            allow_short = True

        res = select_ranges(cands, target_us, tiers_s=tiers, max_segments=int(pc.get("max_segments", 30)),
                            allow_short=allow_short, min_total_us=int(pc.get("short_min_seconds", 1800)) * US)
        if not res.ok:
            return S.Outcome.wait(300, f"暂不能规划：{res.reason}", material=stats)
        try:
            material.reserve(db, job.id, res)
        except material.ReservationConflict:
            raise S.Retryable("reservation_conflict", "素材已被其他任务预留，稍后重新规划", delay_s=30)

        wd = work_dir(job.id)
        plan = res.to_json()
        plan.update({"job_id": job.id, "source_id": src.id, "template_version_id": job.template_version_id,
                     "created_at": utcnow().isoformat(), "target_us": target_us, "short_version": allow_short})
        _write_json_atomic(wd / "selection.json", plan)   # immutable evidence
        job.work_dir = str(wd)
        return S.Outcome.advance(S.PLANNED, f"已选 {len(res.pieces)} 段，共 {res.total_us / US / 60:.1f} 分钟",
                                 plan={"pieces": plan["pieces"], "total_us": res.total_us,
                                       "short_version": allow_short},
                                 selection_sha256=sha256_file(wd / "selection.json"))


def handle_planned(job_id: int, hb) -> S.Outcome:
    """Map pieces onto files and freeze the part list."""
    with session_scope() as db:
        job = db.get(Job, job_id)
        pieces = job.output["plan"]["pieces"]
        media = material.media_for_sessions(db, {p["session_id"] for p in pieces})
        enc = EncodeParams.from_settings(_snapshot(job).get("encode") or settings_store.get(db, "encode"))
        try:
            parts = plan_parts(pieces, media, enc.fps)
        except FFmpegError as e:
            # material vanished (deleted/corrupt): release and re-plan -- but never
            # loop: the same selection would fail again immediately.
            fails = int((job.output or {}).get("map_failures", 0)) + 1
            job.output = {**(job.output or {}), "map_failures": fails}
            if job.kind != "upload":   # an upload keeps its file reserved for its whole life
                db.execute(update(RangeReservation).where(RangeReservation.job_id == job.id,
                                                          RangeReservation.state == "reserved")
                           .values(state="released"))
            map_error = str(e)
            parts = None
        if parts is None and fails < 3:
            return S.Outcome(next_stage=S.WAITING_MATERIAL, note=f"素材映射失败，重新规划: {map_error}")
    if parts is None:
        raise S.Blocked("material_mapping", f"素材映射连续失败 {fails} 次：{map_error}", "job_failed")
    with session_scope() as db:
        job = db.get(Job, job_id)
        wd = Path(job.work_dir or work_dir(job.id))
        _write_json_atomic(wd / "parts.json", [p.to_json() for p in parts])
        tpl_note = refresh_template_version(db, job)
        return S.Outcome.advance(S.RENDERING, f"{len(parts)} 个合成片段" + (f"；{tpl_note}" if tpl_note else ""),
                                 parts_count=len(parts),
                                 expected_us=sum(p.duration_us for p in parts))


# ============================================================ RENDERING ===
def passthrough_spec(src_w: int, src_h: int, max_side: int = 3840) -> dict:
    """Template for an upload without template: the source frame as it is
    (long side capped at 4K), nothing added."""
    k = min(1.0, max_side / max(src_w, src_h))
    w, h = max(16, round(src_w * k)), max(16, round(src_h * k))
    w, h = w - w % 2, h - h % 2
    return TemplateSpec(**{
        "canvas": {"width": w, "height": h},
        "background": {"color": "#000000"},
        "video": {"source_width": src_w, "source_height": src_h,
                  "crop_source_px": {"x": 0, "y": 0, "w": src_w, "h": src_h},
                  "x": 0, "y": 0, "width": w, "height": h, "keep_aspect": True},
        "stickers": [],
    }).model_dump()


def refresh_template_version(db, job: Job) -> str | None:
    """A job pins a template version when it is created, but it may wait hours for material;
    edits the user made meanwhile must still apply.  Called just before rendering starts."""
    if not job.template_version_id:
        return None
    tv = db.get(TemplateVersion, job.template_version_id)
    tpl = db.get(Template, tv.template_id) if tv is not None else None
    if tpl is None or tpl.archived or not tpl.current_version_id or tpl.current_version_id == job.template_version_id:
        return None
    old, job.template_version_id = job.template_version_id, tpl.current_version_id
    return f"模板已更新：使用“{tpl.name}”最新版本（版本 #{old} → #{tpl.current_version_id}）"


def job_spec(db, job: Job) -> dict:
    """The template spec a job renders with (uploads without template: pass-through)."""
    if job.template_version_id:
        tv = db.get(TemplateVersion, job.template_version_id)
        if tv is None:
            raise S.Blocked("template_missing", "任务引用的模板版本不存在", "job_failed")
        return tv.spec
    if job.kind != "upload":
        raise S.Blocked("template_missing", "任务没有模板", "job_failed")
    parts = json.loads((Path(job.work_dir) / "parts.json").read_text())
    return passthrough_spec(int(parts[0]["src_w"]), int(parts[0]["src_h"]))


def _load_render_inputs(db, job: Job):
    spec = job_spec(db, job)
    parts = [Part(**p) for p in json.loads((Path(job.work_dir) / "parts.json").read_text())]
    if not parts:
        raise S.Fatal("no_parts", "没有可合成的片段")
    # One layout per source size: a live stream can switch resolution between recordings
    # (e.g. 1088x1920 -> 544x960), and a crop made for the larger picture would not fit the
    # smaller one.  The template's crop is scaled to each size, so the output looks the same.
    # Live recordings may also change aspect ratio (1920x1088 -> 1440x1088 on 5.ylove.cc): their
    # crop is fitted to the new picture.  Library videos keep the strict check -- there the user
    # chose the template for that video and is told when it does not match.
    from .uploads import UPLOAD_PLATFORM
    src = db.get(LiveSource, job.source_id)
    live = job.kind != "upload" and src is not None and src.platform != UPLOAD_PLATFORM
    layouts = {}
    for p in parts:
        key = (p.src_w, p.src_h)
        if key not in layouts:
            try:
                layouts[key] = resolve_layout(spec, *key, adapt=live)
            except LayoutError as e:
                raise S.Blocked("layout", f"模板与素材尺寸不匹配（{key[0]}×{key[1]}）：{e}", "job_failed")
    layout = layouts[(parts[0].src_w, parts[0].src_h)]
    ids = {layout.background_asset_id} | {s.asset_id for s in layout.stickers}
    ids.discard(None)
    asset_paths = {}
    for aid in ids:
        a = db.get(Asset, aid)
        if a is None or a.deleted_at is not None or not Path(a.path).exists():
            raise S.Blocked("asset_missing", f"模板素材 #{aid} 缺失", "job_failed")
        asset_paths[aid] = a.path
    fade = int((spec.get("audio_policy") or {}).get("boundary_fade_ms", 20))
    bgm = None
    if spec.get("bgm"):
        b = spec["bgm"]
        a = db.get(Asset, b["asset_id"])
        if a is None or a.deleted_at is not None or not Path(a.path).exists():
            raise S.Blocked("asset_missing", f"背景音乐 #{b['asset_id']} 缺失", "job_failed")
        bgm = {"path": a.path, "volume": float(b.get("volume", 0.3)), "fade_out_s": float(b.get("fade_out_s", 3.0))}
    outro = None
    if spec.get("outro"):
        a = db.get(Asset, spec["outro"]["asset_id"])
        if a is None or a.deleted_at is not None or not Path(a.path).exists():
            raise S.Blocked("asset_missing", f"片尾视频 #{spec['outro']['asset_id']} 缺失", "job_failed")
        outro = a.path
    bgm = (bgm, outro)
    return spec, parts, layouts, asset_paths, fade, bgm


def handle_rendering(job_id: int, hb) -> S.Outcome:
    with session_scope() as db:
        job = db.get(Job, job_id)
        enc = EncodeParams.from_settings(_snapshot(job).get("encode") or settings_store.get(db, "encode"))
        spec, parts, layouts, asset_paths, fade, (bgm, outro) = _load_render_inputs(db, job)
        layout = layouts[(parts[0].src_w, parts[0].src_h)]
        disk_cfg = settings_store.get(db, "disk")
    wd = Path(job.work_dir)
    parts_dir = wd / "parts"
    parts_dir.mkdir(exist_ok=True)
    total = sum(p.duration_us for p in parts)

    # resource guards: never start a render that cannot finish
    need_gb = total / US / 3600 * 2.0 * 2 * float(disk_cfg.get("reserve_factor", 1.5))  # parts + final ~2 GB/h each
    free = disk_free_gb()
    if free < need_gb + float(disk_cfg.get("min_free_gb", 10)):
        return S.Outcome.wait(600, f"磁盘空间不足：剩余 {free:.1f} GB，需要约 {need_gb:.1f} GB + 安全余量")
    if mem_available_mb() < 400:
        return S.Outcome.wait(120, "内存压力过高，暂缓合成")

    done_us, recs = 0, []
    for p in parts:
        if hb.should_stop():
            raise Cancelled("cancelled")
        rec = part_done(parts_dir, p.idx)
        if rec is None:
            def prog(f, _base=done_us, _d=p.duration_us):
                hb.set_progress((_base + f * _d) / total * 0.95)
            try:
                rec = render_part(p, layouts[(p.src_w, p.src_h)], asset_paths, enc, fade if p.fade_in or p.fade_out else 0,
                                  parts_dir, cancel_check=_cancel_check(hb), on_progress=prog)
            except FFmpegError as e:
                raise S.Retryable("render_failed", f"片段 {p.idx} 合成失败: {e}")
        recs.append(rec)
        done_us += p.duration_us
        hb.set_progress(done_us / total * 0.95)

    paths = [r["path"] for r in recs]
    full_us = total
    if outro:
        try:
            orec = render_outro_part(outro, parts_dir, layout.canvas_w, layout.canvas_h, enc,
                                     cancel_check=_cancel_check(hb))
        except FFmpegError as e:
            raise S.Retryable("outro_failed", f"片尾处理失败: {e}")
        paths.append(orec["path"])
        full_us = total + int(orec["duration_us"])
    final = wd / "final.mp4"
    raw = wd / "final_raw.mp4" if bgm else final
    try:
        concat_parts(paths, raw, enc, cancel_check=_cancel_check(hb), total_us=full_us)
    except FFmpegError as e:
        raise S.Retryable("concat_failed", f"拼接失败: {e}")
    info = {"speech_us": total}           # the speech check covers the live material, not the outro
    if bgm:
        # QC listens to the raw track (music would be mistaken for voices);
        # the uploaded file carries the music (which stops before the outro).
        try:
            mix_bgm(raw, bgm["path"], final, enc, full_us, volume=bgm["volume"], fade_out_s=bgm["fade_out_s"],
                    music_us=total, cancel_check=_cancel_check(hb))
        except FFmpegError as e:
            raise S.Retryable("bgm_failed", f"混入背景音乐失败: {e}")
        info["speech_path"] = str(raw)
    extras = [x for x, on in (("背景音乐", bgm), ("片尾", outro)) if on]
    return S.Outcome.advance(S.QC, "合成完成" + (f"（含{'、'.join(extras)}）" if extras else ""),
                             final={"path": str(final), "sha256": sha256_file(final), "size": final.stat().st_size,
                                    "expected_us": full_us, **info})


# =================================================================== QC ===
def _output_to_session(parts: list[Part], t_out: int) -> tuple[int, int] | None:
    acc = 0
    for p in parts:
        if acc <= t_out < acc + p.duration_us:
            return p.session_id, p.session_start_us + (t_out - acc)
        acc += p.duration_us
    return None


def handle_qc(job_id: int, hb) -> S.Outcome:
    with session_scope() as db:
        job = db.get(Job, job_id)
        snap = _snapshot(job)
        enc = EncodeParams.from_settings(snap.get("encode") or settings_store.get(db, "encode"))
        qc = snap.get("qc") or settings_store.get(db, "qc")
        vad_cfg = snap.get("vad") or settings_store.get(db, "vad")
        src = db.get(LiveSource, job.source_id)
        thr = float(src.vad_threshold or vad_cfg.get("threshold", 0.5))
        max_ratio = float(src.qc_speech_ratio or 0.02)
        final_info = job.output.get("final") or {}
        canvas = (job_spec(db, job) or {}).get("canvas") or {}
        if canvas.get("width") and canvas.get("height"):   # portrait templates render 1080x1920
            enc.width, enc.height = int(canvas["width"]), int(canvas["height"])
        # an upload published as it is never had its talking checked or removed
        if job.kind == "upload":
            check_speech = bool((snap.get("upload") or {}).get("remove_speech"))
        elif src.platform == "upload":     # library Shorts: their own switch (or the video's own)
            check_speech = bool((snap.get("library_item") or snap.get("library_shorts") or {}).get("remove_speech", True))
        else:
            check_speech = src.remove_speech is not False
    final = Path(final_info.get("path", ""))
    if not final.exists() or sha256_file(final) != final_info.get("sha256"):
        return S.Outcome(next_stage=S.RENDERING, note="成片缺失或校验不符，重新合成")

    rep = technical_check(final, int(final_info["expected_us"]), enc,
                          tolerance_s=float(qc.get("duration_tolerance_s", 1.0)),
                          decode_check=qc.get("decode_check", "full"), cancel_check=_cancel_check(hb))
    if not rep["ok"]:
        # bad render: drop parts and render again.  The attempt counter restarts once the
        # render succeeds, so count QC failures here: the same input renders the same way,
        # and an endless render -> QC loop would block every later job.
        problems = "; ".join(rep["problems"])
        with session_scope() as db:
            job = db.get(Job, job_id, with_for_update=True)
            n = int((job.output or {}).get("qc_technical_failures", 0)) + 1
            job.output = {**(job.output or {}), "qc_technical_failures": n}
        shutil.rmtree(Path(job.work_dir) / "parts", ignore_errors=True)
        final.unlink(missing_ok=True)
        if n >= 2:
            raise S.Blocked("qc_technical", f"技术质检连续 {n} 次未通过（{problems}），重新合成结果相同，已停止；"
                            "更新面板后在任务详情里点重试", "job_failed")
        raise S.Retryable("qc_technical", "技术质检未通过: " + problems)

    cfg = VadConfig(threshold=thr, neg_threshold_delta=float(vad_cfg.get("neg_threshold_delta", 0.15)),
                    min_speech_ms=int(vad_cfg.get("min_speech_ms", 90)),
                    min_silence_ms=int(vad_cfg.get("min_silence_ms", 120)))
    speech_src = Path(final_info.get("speech_path") or final)
    if not speech_src.exists():
        speech_src = final
    if check_speech:
        sp = residual_speech_check(speech_src, min(rep["duration_us"], int(final_info.get("speech_us") or rep["duration_us"])), cfg, windows=int(qc.get("speech_windows", 20)),
                                   window_s=int(qc.get("window_s", 30)), max_ratio=max_ratio, seed=job_id)
    else:
        sp = {"ok": True, "skipped": True, "speech_ratio": None, "longest_speech_us": None, "hits": []}
    report = {"technical": rep, "speech": sp}
    _write_json_atomic(Path(job.work_dir) / "qc_report.json", report)

    if not sp["ok"]:
        parts = [Part(**p) for p in json.loads((Path(job.work_dir) / "parts.json").read_text())]
        max_replans = int(qc.get("max_replans", 2))
        with session_scope() as db:
            job = db.get(Job, job_id, with_for_update=True)
            job.replan_count += 1
            give_up = job.replan_count > max_replans
            # remember where speech was heard so no future plan picks it again
            for (a, b) in sp["hits"]:
                m1, m2 = _output_to_session(parts, a), _output_to_session(parts, max(a, b - 1))
                if m1 and m2 and m1[0] == m2[0]:
                    db.add(Exclusion(session_id=m1[0], start_us=max(0, m1[1] - 2 * US),
                                     end_us=m2[1] + 2 * US, reason="qc_speech"))
            if not give_up and job.kind != "upload":
                db.execute(update(RangeReservation).where(RangeReservation.job_id == job.id,
                                                          RangeReservation.state == "reserved")
                           .values(state="released"))
        if give_up:
            raise S.Blocked("qc_speech", f"成片抽检仍检测到讲话（比例 {sp['speech_ratio']:.3f} > "
                            f"{max_ratio:.3f}），已重新选段 {max_replans} 次", "qc_blocked")
        shutil.rmtree(Path(job.work_dir) / "parts", ignore_errors=True)
        final.unlink(missing_ok=True)
        (Path(job.work_dir) / "final_raw.mp4").unlink(missing_ok=True)
        return S.Outcome(next_stage=S.WAITING_MATERIAL,
                         note=f"抽检发现讲话（{sp['speech_ratio']:.3f}），已排除对应区间并重新选段",
                         output={"qc": {"speech_ratio": sp["speech_ratio"], "replanned": True}})

    with session_scope() as db:
        db.execute(update(RangeReservation).where(RangeReservation.job_id == job_id,
                                                  RangeReservation.state == "reserved")
                   .values(state="consumed"))
    (Path(job.work_dir) / "final_raw.mp4").unlink(missing_ok=True)   # only needed for the speech check
    no_talk = sp["speech_ratio"] == 0.0 and sp["longest_speech_us"] == 0
    return S.Outcome.advance(S.GENERATING, "质检通过",
                             qc={"ok": True, "duration_us": rep["duration_us"], "av_diff_ms": rep["av_diff_ms"],
                                 "speech_ratio": sp["speech_ratio"], "no_talking_verified": no_talk},
                             qc_technical_failures=0)


# =========================================================== GENERATING ===
def _ai_budget_ok(db, kind: str, cfg: dict) -> bool:
    tz = ZoneInfo(get_settings().timezone)
    start_local = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    start = start_local.astimezone(timezone.utc)
    spent, calls = db.execute(select(func.coalesce(func.sum(AIRequest.cost_usd), 0), func.count(AIRequest.id))
                              .where(AIRequest.kind == kind, AIRequest.created_at >= start,
                                     AIRequest.status != "skipped")).one()
    return float(spent) + float(cfg.get("cost_per_call_usd", 0)) <= float(cfg.get("daily_budget_usd", 0)) \
        and int(calls) < int(cfg.get("daily_max_calls", 0))


def _log_ai(db, job_id, kind, cfg, status, res=None, err=None, result_path=None, summary=None):
    db.add(AIRequest(job_id=job_id, kind=kind, provider=cfg.get("adapter") or cfg.get("provider", ""),
                     model=cfg.get("model", ""), prompt_version=cfg.get("prompt_version", ""),
                     request_id=getattr(res, "request_id", None) or getattr(err, "request_id", None),
                     status=status, cost_usd=float(cfg.get("cost_per_call_usd", 0)) if status == "ok" else 0.0,
                     latency_ms=getattr(res, "latency_ms", None), result_path=result_path,
                     result_summary=summary or {}, error=str(err)[:500] if err else None))


def _title_history(db, channel_id: int, global_check: bool, n: int) -> list[str]:
    q = select(TitleRecord.title).order_by(TitleRecord.id.desc()).limit(n)
    if not global_check:
        q = q.where(TitleRecord.channel_id == channel_id)
    return list(db.scalars(q))


def _claim_title(db, channel_id: int, job_id: int, title: str, source: str) -> bool:
    try:
        with db.begin_nested():
            db.add(TitleRecord(channel_id=channel_id, job_id=job_id, title=title,
                               normalized=T.normalize(title)[:255], source=source))
            db.flush()
        return True
    except IntegrityError:
        return False


SHORTS_SUFFIX = " #Shorts"
SHORTS_FALLBACK = [
    "{tags_ja}の音でととのう瞬間【ASMR】No.{n}",
    "思わずゾクッとする{tags_ja}の音 #{n}｜{tags_en} ASMR",
    "{tags_ja}の音をちょっとだけ【ASMR】Vol.{n}",
    "眠れない夜に{tags_ja}の音を｜ASMR #{n}",
]
SHORTS_FALLBACK_ZH = [
    "{tags_ja}的声音，瞬间放松【ASMR】No.{n}",
    "听了会起鸡皮疙瘩的{tags_ja}声音 #{n}｜{tags_en} ASMR",
    "来一点{tags_ja}的声音【ASMR】Vol.{n}",
    "睡不着的夜晚听{tags_ja}｜ASMR #{n}",
]


SHORTS_FALLBACK_EN = [
    "{tags_en} ASMR in Seconds | Instant Relaxation No.{n}",
    "Tingly {tags_en} Sounds for a Quick Break #{n}",
    "A Little {tags_en} ASMR Before Bed | Vol.{n}",
    "Can't Sleep? Try These {tags_en} Sounds #{n}",
]
SHORTS_FALLBACKS = {"ja": SHORTS_FALLBACK, "zh": SHORTS_FALLBACK_ZH, "en": SHORTS_FALLBACK_EN}
# appended to the AI settings' title prompt for Shorts (when no own Shorts prompt is set)
SHORTS_PROMPT_ADDENDUM = (
    "\n\n【本次是 YouTube Shorts】视频是 {clip_seconds} 秒的竖屏 ASMR 片段。标题语言和风格按上面的要求，"
    "但要更短、更抓人：目标 {target_min} 至 {target_max} 字符，不超过 {hard_limit} 字符。"
    "不要写 #Shorts（程序会自动添加）。"
)


def _gen_title(job: Job, src: LiveSource, channel_id: int, short: bool = False) -> dict:
    from ..ai import providers as P
    with session_scope() as db:
        existing = db.scalar(select(TitleRecord).where(TitleRecord.job_id == job.id))
        if existing:
            return {"title": existing.title, "cover_text": job.output.get("cover_text") or "", "source": existing.source}
        tcfg = settings_store.get(db, "title")
        aicfg = settings_store.get(db, "ai_text")
        if short:
            sh = settings_store.get(db, "shorts")
            own = (sh.get("title_prompt") or "").strip()
            # no own Shorts prompt (or the old built-in one): the AI settings' title prompt, so
            # Shorts get the same language and style, plus what is different about a Short
            prompt = own if own and own != settings_store.LEGACY_SHORTS_TITLE_PROMPT \
                else aicfg["prompt"] + SHORTS_PROMPT_ADDENDUM
            aicfg = {**aicfg, "prompt": prompt}
        # the title prompt decides the language; when it does not say, the built-in fallback
        # follows this channel's latest title (Japanese when there is none yet)
        last = db.scalar(select(TitleRecord.title).where(TitleRecord.channel_id == channel_id)
                         .order_by(TitleRecord.id.desc()).limit(1))
        lang = T.prompt_language(aicfg.get("prompt") or "") or T.detect_language(last or "") or "ja"
        if short:
            tcfg = {**tcfg, "target_min": int(sh.get("title_target_min", 25)),
                    "target_max": int(sh.get("title_target_max", 60)), "min_len": 10,
                    "hard_limit": int(tcfg["hard_limit"]) - len(SHORTS_SUFFIX),
                    "fallback_templates": sh.get("fallback_templates") or SHORTS_FALLBACKS.get(lang, SHORTS_FALLBACK)}
        key = settings_store.get_secret(db, "ai_text_key")
        history = _title_history(db, channel_id, bool(tcfg.get("global_check")), int(tcfg.get("history_size", 100)))
        budget_ok = _ai_budget_ok(db, "text", aicfg)
    qc = job.output.get("qc") or {}
    minutes = round((qc.get("duration_us") or job.output["plan"]["total_us"]) / US / 60)
    pol = T.TitlePolicy(min_len=int(tcfg.get("min_len", 40)), target_min=int(tcfg["target_min"]),
                        target_max=int(tcfg["target_max"]), hard_limit=int(tcfg["hard_limit"]),
                        similarity_threshold=float(tcfg["similarity"]),
                        no_talking_verified=bool(qc.get("no_talking_verified")) and
                        bool(tcfg.get("allow_no_talking_claim_when_qc_passes", True)),
                        content_tags=list(src.content_tags_ja or []) + list(src.content_tags_en or []))
    tags = list(src.content_tags_ja or []) + list(src.content_tags_en or [])
    report: list[dict] = []
    # no content tags (e.g. local uploads without tags) is fine: the prompt may choose the topic
    if aicfg.get("enabled") and key and budget_ok:
        note = ("质检已确认成片无讲话，可以使用「囁きなし」「No Talking」。" if pol.no_talking_verified
                else "不要使用「囁きなし」「無言」「No Talking」等无讲话承诺。")
        clip_s = round((job.output.get("plan") or {}).get("total_us", 18 * US) / US)
        try:
            prompt = aicfg["prompt"].format(
                target_min=pol.target_min, target_max=pol.target_max, hard_limit=pol.hard_limit,
                content_tags="、".join(tags) or "（无）", duration_minutes=minutes, clip_seconds=clip_s,
                source_description=src.description or "（无）", no_talking_note=note)
        except (KeyError, IndexError, ValueError):
            prompt = None
        for attempt in range((1 + int(tcfg.get("max_regenerations", 3))) if prompt else 0):
            user = json.dumps({"history_titles": history[:100], "attempt": attempt,
                               "rejected_last_round": report[-5:]}, ensure_ascii=False)
            try:
                res = P.chat_json(aicfg, key, prompt, user)
            except P.AIError as e:
                with session_scope() as db:
                    _log_ai(db, job.id, "text", aicfg, "error", err=e)
                    if e.kind in ("auth", "quota", "config"):
                        alerts.raise_alert(db, "ai_blocked", "ai", "text", str(e), severity="warning",
                                           object_name="文字 AI", detail={"job_id": job.id,
                                                                         "action": "已改用本地标题模板"})
                if not e.retryable:
                    break
                continue
            cands = [c.get("title") for c in (res.data.get("candidates") or []) if isinstance(c, dict)]
            covers = {c.get("title"): c.get("short_cover_text_ja") for c in (res.data.get("candidates") or [])
                      if isinstance(c, dict)}
            best, rep = T.pick_title(cands, history, pol)
            report += rep
            with session_scope() as db:
                _log_ai(db, job.id, "text", aicfg, "ok", res=res,
                        summary={"candidates": len(cands), "picked": best is not None})
                if best and short and SHORTS_SUFFIX.strip().lower() not in best.lower():
                    best = best + SHORTS_SUFFIX
                if best and _claim_title(db, channel_id, job.id, best, "ai"):
                    alerts.resolve_alert(db, "ai_blocked", "ai", "text")
                    return {"title": best, "cover_text": (covers.get(best) or "")[:30], "source": "ai",
                            "report": report}
                if best:
                    history.append(best)   # lost a race; treat as taken
    # fallback: approved template + real tags + unique number
    with session_scope() as db:
        n = (db.scalar(select(func.count(TitleRecord.id)).where(TitleRecord.channel_id == channel_id)) or 0) + 1
        for k in range(50):
            t = T.fallback_title(tcfg.get("fallback_templates") or [], list(src.content_tags_ja or []),
                                 list(src.content_tags_en or []), minutes, n + k, history, pol, language=lang)
            if short and SHORTS_SUFFIX.strip().lower() not in t.lower():
                t = t + SHORTS_SUFFIX
            if _claim_title(db, channel_id, job.id, t, "fallback"):
                return {"title": t, "cover_text": "・".join((src.content_tags_ja or [])[:2]) or "ASMR",
                        "source": "fallback", "report": report}
    raise S.Retryable("title_failed", "无法生成不重复的标题")


def _given_title(job: Job, channel_id: int, title: str) -> dict:
    """An upload's own title (typed in or its file name); a repeat gets a number."""
    with session_scope() as db:
        existing = db.scalar(select(TitleRecord).where(TitleRecord.job_id == job.id))
        if existing:
            return {"title": existing.title, "cover_text": "", "source": existing.source}
        base = " ".join(title.split())[:100] or "ASMR"
        for n in range(1, 100):
            t = base if n == 1 else f"{base[:100 - len(str(n)) - 3]} ({n})"
            if _claim_title(db, channel_id, job.id, t, "manual"):
                return {"title": t, "cover_text": "", "source": "manual"}
    raise S.Retryable("title_failed", "无法生成不重复的标题")


class _StopAI(Exception):
    """Cover generation should not try another frame / prompt (auth, quota, budget)."""


def _gen_thumbnail(job: Job, title_info: dict, layout_crop, spec: dict, bg_path: Path | None) -> dict:
    """``layout_crop``: the video crop, or a function part -> crop (per source size)."""
    from PIL import Image
    from ..ai import providers as P
    from ..ai.thumbnail import compose_final, fallback_cover
    wd = Path(job.work_dir)
    out = wd / "thumbnail.jpg"
    meta_path = wd / "thumbnail.json"
    if out.exists() and meta_path.exists():
        m = json.loads(meta_path.read_text())
        if m.get("sha256") == sha256_file(out):
            return m
    with session_scope() as db:
        tcfg = settings_store.get(db, "thumbnail")
        icfg = settings_store.get(db, "ai_image")
        key = settings_store.get_secret(db, "ai_image_key") or ""
        budget_ok = _ai_budget_ok(db, "image", icfg)
        ra = db.get(Asset, icfg.get("reference_asset_id")) if icfg.get("reference_asset_id") else None
        db_ref_path = Path(ra.path) if ra is not None and ra.deleted_at is None and Path(ra.path).exists() else None
        src = db.get(LiveSource, job.source_id)
        tags = "、".join(list(src.content_tags_ja or []) + list(src.content_tags_en or []))
    parts = json.loads((wd / "parts.json").read_text())
    tspec = spec.get("thumbnail") or {}
    use_composite = tspec.get("frame_source") == "composite"
    if use_composite:
        # frames from the final composite (the output timeline == one part)
        fin = job.output["final"]
        frame_parts = [{"media_id": 0, "media_path": fin["path"], "file_start_us": 0,
                        "duration_us": int(job.output["qc"]["duration_us"]), "session_id": 0, "session_start_us": 0}]
        crop = None
    else:
        frame_parts = parts
        crop = layout_crop
    # a failed cover is tried again on another frame: collect spare candidates, since some
    # positions can be undecodable or black and are dropped by rank_frames
    frame_tries = max(1, min(10, int(icfg.get("frame_attempts", 5))))
    want = int(tcfg.get("frames", 5))
    if icfg.get("enabled"):
        want = max(want, frame_tries * 2)
    frames = collect_frames(frame_parts, want, wd / "frames", crop)
    ranked = rank_frames(frames)
    if not ranked:
        raise S.Retryable("no_frame", "无法截取可用画面")
    best = ranked[0]
    W, H, max_b = int(tcfg["width"]), int(tcfg["height"]), int(tcfg["max_bytes"])
    method, err_msg = "fallback", ""
    base_img = None
    tries: list[dict] = []
    if icfg.get("enabled") and (key or not P.needs_key(icfg)) and budget_ok:
        fmt = {"content_tags": tags, "duration_minutes": round(int(job.output["qc"]["duration_us"]) / US / 60),
               "title_ja": title_info["title"]}
        prompt = (tspec.get("prompt") or icfg["prompt"]).format(**fmt)
        fb_prompt = (icfg.get("fallback_prompt") or "").strip()
        # the user's prompt alone decides the picture: nothing is appended to it.
        # image 1 = the video screenshot, image 2 = the reference image from AI settings
        refs = [db_ref_path] if db_ref_path is not None else []
        import io

        def attempt(p: str, frame, label: str) -> bool:
            """One cover request; False on failure.  Raises _StopAI when retrying is pointless."""
            nonlocal base_img, err_msg
            with session_scope() as db:
                if not _ai_budget_ok(db, "image", icfg):
                    raise _StopAI("今日图片 AI 预算或次数已用完")
            try:
                res = P.image_edit(icfg, key, p, Path(frame.path), refs)
                img = Image.open(io.BytesIO(res.data)).convert("RGB")
            except Exception as e:  # noqa: BLE001
                err_msg = str(e)[:300]
                tries.append({"prompt": label, "output_time_us": frame.output_time_us, "error": err_msg})
                with session_scope() as db:
                    _log_ai(db, job.id, "image", icfg, "error", err=e)
                    if isinstance(e, P.AIError) and e.kind in ("auth", "quota", "config"):
                        alerts.raise_alert(db, "ai_blocked", "ai", "image", str(e), severity="warning",
                                           object_name="图片 AI", detail={"job_id": job.id,
                                                                         "action": "已改用本地备用封面"})
                        raise _StopAI(err_msg) from e   # another frame or prompt would fail the same way
                return False
            raw = wd / "thumbnail_ai.png"
            img.save(raw)
            base_img = img
            tries.append({"prompt": label, "output_time_us": frame.output_time_us, "ok": True})
            with session_scope() as db:
                _log_ai(db, job.id, "image", icfg, "ok", res=res, result_path=str(raw))
                alerts.resolve_alert(db, "ai_blocked", "ai", "image")
            return True

        try:
            # 1) the cover prompt, each time on a different frame (best frames first)
            for i in range(frame_tries):
                fr = ranked[i % len(ranked)]
                if attempt(prompt, fr, "main"):
                    best, method = fr, "ai"
                    break
            # 2) still nothing: the fallback prompt (same screenshot + reference image inputs)
            if base_img is None and fb_prompt:
                p2 = fb_prompt.format(**fmt)
                for _ in range(max(1, int(icfg.get("max_retries", 3)))):
                    if attempt(p2, best, "fallback"):
                        method = "ai_fallback_prompt"
                        break
        except _StopAI as e:
            err_msg = str(e)[:300]
    if base_img is None:
        base_img = fallback_cover(Path(best.path), bg_path, W, H)
    # no text is laid over the picture: any text on the cover comes from the user's prompt
    info = compose_final(base_img, "", {}, None, W, H, out, max_b, add_text=False)
    meta = {**info, "method": method, "ai_error": err_msg if method == "fallback" else "", "ai_tries": tries,
            "sha256": sha256_file(out),
            "frame": {"path": best.path, "media_id": best.media_id, "file_time_us": best.file_time_us,
                      "session_id": best.session_id, "session_time_us": best.session_time_us,
                      "output_time_us": best.output_time_us}}
    _write_json_atomic(meta_path, meta)
    return meta


def handle_generating(job_id: int, hb) -> S.Outcome:
    with session_scope() as db:
        job = db.get(Job, job_id)
        src = db.get(LiveSource, job.source_id)
        if not job.channel_id:
            raise S.Blocked("no_channel", "直播源未绑定频道", "job_failed")
        ch = db.get(Channel, job.channel_id)
        spec = job_spec(db, job)
        bg_id = (spec.get("background") or {}).get("asset_id")
        bg = db.get(Asset, bg_id) if bg_id else None
        bg_path = Path(bg.path) if bg else None
        yt = settings_store.get(db, "youtube")
        db.expunge(job)
        db.expunge(src)
    crops: dict[tuple, dict] = {}

    def crop_for(p: dict) -> dict:
        # each recording's own size (the stream may have switched resolution)
        key = (int(p["src_w"]), int(p["src_h"]))
        if key not in crops:
            crops[key] = resolve_layout(spec, *key).crop.as_dict()
        return crops[key]
    is_short = job.kind == "short"
    given = ((job.config_snapshot or {}).get("upload") or {}).get("title") if job.kind == "upload" else ""
    title_info = (_given_title(job, job.channel_id, given) if given
                  else _gen_title(job, src, job.channel_id, short=is_short))
    # Shorts: the feed never shows a custom thumbnail, so no cover is generated
    thumb = {"method": "none"} if is_short else _gen_thumbnail(job, title_info, crop_for, spec, bg_path)

    minutes = round(int(job.output["qc"]["duration_us"]) / US / 60)
    tags = list(dict.fromkeys(list(src.content_tags_ja or []) + list(src.content_tags_en or []) +
                              list(ch.default_tags or []) + ["ASMR"]))
    hashtags = " ".join("#" + t.replace(" ", "") for t in tags[:3])
    desc_tpl = ch.description_template or yt.get("description_template") or ""
    if is_short:
        with session_scope() as db:
            desc_tpl = settings_store.get(db, "shorts").get("description") or "{title}\n\n{hashtags} #Shorts"
        tags = list(dict.fromkeys(tags + ["Shorts"]))
    try:
        description = desc_tpl.format(title=title_info["title"], duration_minutes=minutes, hashtags=hashtags,
                                      tags="、".join(tags))
    except (KeyError, IndexError, ValueError):
        description = title_info["title"]
    # the video language tells YouTube what the title is written in
    title_lang = T.detect_language(title_info["title"])
    meta = {"title": title_info["title"], "title_source": title_info["source"], "description": description,
            "tags": tags, "category_id": ch.category_id or "22",
            "language": {"ja": "ja", "zh": "zh-Hans", "en": "en"}.get(title_lang) or yt.get("default_language", "ja"),
            "made_for_kids": bool(yt.get("made_for_kids", False)), "thumbnail": None if is_short else thumb,
            "cover_text": title_info.get("cover_text", "")}
    _write_json_atomic(Path(job.work_dir) / "metadata.json", meta)
    with session_scope() as db:
        j = db.get(Job, job_id)
        j.title = title_info["title"]
    return S.Outcome.advance(S.UPLOADING, f"标题（{title_info['source']}）" + (
                                 "已生成（Shorts 不需要封面）" if is_short else f"与封面（{thumb['method']}）已生成"),
                             metadata={"title": meta["title"], "title_source": meta["title_source"],
                                       "thumbnail_method": thumb["method"],
                                       # why the AI titles were turned down (shown when a template title was used)
                                       "title_rejections": [r for r in title_info.get("report", []) if not r["ok"]][-10:]},
                             cover_text=title_info.get("cover_text", ""))


# ============================================================ UPLOADING ===
def _yt_client(db, ch: Channel):
    from ..youtube import client as Y
    yt = settings_store.get(db, "youtube")
    cid, secret = yt.get("client_id"), settings_store.get_secret(db, "google_client_secret")
    if not cid or not secret:
        raise S.Blocked("oauth_config", "未配置 Google OAuth 客户端", "youtube_auth")
    if not ch.tokens_enc:
        raise S.Blocked("youtube_auth", "频道未授权", "youtube_auth")
    state = {"tok": Y.Tokens.from_json(decrypt(ch.tokens_enc))}
    ch_id = ch.id

    def getter() -> str:
        import time as _t
        tok = state["tok"]
        if tok.expires_at - _t.time() > 120:
            return tok.access_token
        try:
            new = Y.refresh(cid, secret, tok)
        except Y.YouTubeError as e:
            if e.kind == "auth":
                with session_scope() as d2:
                    c2 = d2.get(Channel, ch_id)
                    c2.auth_status = "AUTH_REQUIRED"
                    c2.last_error = str(e)
                    alerts.raise_alert(d2, "youtube_auth", "channel", ch_id, str(e), severity="critical",
                                       object_name=c2.title, detail={"paused": True,
                                                                     "action": "该频道的上传与发布已暂停"})
            raise
        state["tok"] = new
        with session_scope() as d2:
            c2 = d2.get(Channel, ch_id)
            c2.tokens_enc = encrypt(new.to_json())
        return new.access_token

    return Y.Client(getter), yt


def _yt_error_to_stage(e) -> S.StageError:
    from ..youtube.client import YouTubeError
    assert isinstance(e, YouTubeError)
    if e.kind == "auth":
        return S.Blocked("youtube_auth", str(e), "youtube_auth")
    if e.kind == "quota":
        # quota resets at midnight Pacific time
        now = datetime.now(ZoneInfo("America/Los_Angeles"))
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=10, second=0, microsecond=0)
        return S.Retryable("quota", str(e), delay_s=(nxt - now).total_seconds())
    if e.kind == "upload_limit":
        return S.Retryable("upload_limit", str(e), delay_s=6 * 3600)
    if e.kind in ("rate_limit", "server", "network"):
        return S.Retryable(e.kind, str(e))
    return S.Fatal(e.kind, str(e))


def _publication_key(db, job: Job, ch: Channel) -> str:
    rs = db.scalars(select(RangeReservation).where(RangeReservation.job_id == job.id)
                    .order_by(RangeReservation.session_id, RangeReservation.start_us)).all()
    ranges = [(r.session_id, r.start_us, r.end_us) for r in rs if r.state != "released"]
    if not ranges:   # Shorts do not reserve material
        ranges = [(p["session_id"], p["start_us"], p["end_us"]) for p in (job.output.get("plan") or {}).get("pieces", [])]
        ranges.append(("short", job.kind))
    raw = json.dumps([ch.yt_channel_id, ranges, job.template_version_id, job.output["final"]["sha256"]])
    return hashlib.sha256(raw.encode()).hexdigest()


LONG_UPLOAD_LIMIT_US = 15 * 60 * US   # YouTube: unverified channels may only keep videos up to 15 min


def _check_long_uploads(client, yt_channel_id: str | None, ch_title: str, dur_us: int) -> None:
    """Before sending a video longer than 15 minutes, make sure the channel may keep it.

    YouTube accepts the upload from an unverified channel and then removes the video a minute
    later, so the job would only see "video deleted".  Costs 1 quota unit; any error reading the
    status lets the upload go ahead as before."""
    from ..youtube import client as Y
    if dur_us <= LONG_UPLOAD_LIMIT_US:
        return
    try:
        chans = client.my_channels()
    except Y.YouTubeError as e:
        if e.kind == "auth":
            raise
        log.warning("longUploadsStatus check failed: %s", e)
        return
    st = next((c.get("longUploadsStatus") for c in chans if c.get("id") == yt_channel_id), None)
    if st in ("eligible", "disallowed"):
        raise S.Blocked("long_uploads_disallowed",
                        f"频道「{ch_title}」还没有开通长视频上传（YouTube 状态：{st}），"
                        f"超过 15 分钟的视频上传后会被 YouTube 移除。用频道的 Google 账号打开 "
                        f"https://www.youtube.com/verify 完成手机验证，然后在任务页点“立即重试”", "job_failed")


def handle_uploading(job_id: int, hb) -> S.Outcome:
    from ..youtube import client as Y
    with session_scope() as db:
        job = db.get(Job, job_id)
        ch = db.get(Channel, job.channel_id)
        if not ch.enabled:
            return S.Outcome.wait(600, "频道已停用")
        if ch.auth_status != "ok":
            raise S.Blocked("youtube_auth", "频道授权失效，等待重新授权", "youtube_auth")
        meta = json.loads((Path(job.work_dir) / "metadata.json").read_text())
        final = Path(job.output["final"]["path"])
        if not final.exists() or sha256_file(final) != job.output["final"]["sha256"]:
            raise S.Blocked("final_missing", "成片文件缺失或已改变，不能上传", "job_failed")
        pub = db.scalar(select(Publication).where(Publication.job_id == job.id))
        kind = job.kind or "long"
        manual = S.is_manual(job)
        # a Short created by hand goes out right away; a library batch published by hand keeps
        # its own "per day", counted only among other hand-published videos
        if kind != "long" and not (manual and kind == "short") and (
                pub is None or (not pub.video_id and not pub.session_url_enc)):
            # at most N uploads per channel and local day (Shorts: shorts.per_day, local uploads:
            # uploads.per_day); the rest waits for the next day.  Long videos are limited when
            # they are made (WAITING_MATERIAL) and go out as soon as they are ready.
            # Hand-published and automatic videos are counted separately.
            if kind == "short":    # per source and day (library Shorts: their own setting)
                cap = int((_snapshot(job).get("library_shorts") or {}).get("per_day")
                          or settings_store.get(db, "shorts").get("per_day", 2))
            else:   # the batch's own "per day" (older jobs: the upload page default)
                cap = int((_snapshot(job).get("upload") or {}).get("per_day")
                          or settings_store.get(db, "uploads").get("per_day", 1))
            tz = ZoneInfo(ch.timezone or "Asia/Shanghai")
            now_l = datetime.now(tz)
            day0 = now_l.replace(hour=0, minute=0, second=0, microsecond=0)
            done = sum(1 for j in db.scalars(select(Job).join(Publication, Job.id == Publication.job_id).where(
                Publication.channel_id == ch.id, Publication.video_id.is_not(None), Job.kind == kind,
                *([Job.source_id == job.source_id] if kind == "short" else []),
                Publication.created_at >= day0.astimezone(timezone.utc))) if S.is_manual(j) == manual)
            if done >= max(1, cap):
                nxt = (day0 + timedelta(days=1, minutes=5))
                label = {"short": "Shorts", "upload": "手动发布的本地视频" if manual else "本地上传视频"}[kind]
                return S.Outcome.wait((nxt - now_l).total_seconds(),
                                      f"今天已上传 {done} 条{label}（上限 {cap}），明天再上传")
        if pub is None:
            key = _publication_key(db, job, ch)
            other = db.scalar(select(Publication).where(Publication.publication_key == key))
            if other is not None:
                raise S.Blocked("duplicate_publication", f"相同内容已由任务 #{other.job_id} 发布", "job_failed")
            body = Y.build_metadata(meta["title"], meta["description"], meta["tags"], meta["category_id"],
                                    meta["language"], meta["made_for_kids"])
            pub = Publication(job_id=job.id, channel_id=ch.id, publication_key=key, file_path=str(final),
                              file_sha256=job.output["final"]["sha256"], file_size=final.stat().st_size,
                              metadata_json=body, status="intent")
            db.add(pub)
            db.flush()
        if pub.video_id:
            return S.Outcome.advance(S.PROCESSING, "已有 video_id，跳过媒体上传", video_id=pub.video_id)
        client, ytcfg = _yt_client(db, ch)
        yt_channel_id, ch_title = ch.yt_channel_id, ch.title
        dur_us = int(((job.output or {}).get("qc") or {}).get("duration_us") or 0)
        pub_id, size, session_url = pub.id, pub.file_size, decrypt(pub.session_url_enc)
        status, body = pub.status, pub.metadata_json
        chunk = max(1, int(ytcfg.get("chunk_mb", 16))) * 256 * 1024 * 4   # multiple of 256 KiB

    def save(**vals):
        with session_scope() as d2:
            p = d2.get(Publication, pub_id)
            for k, v in vals.items():
                setattr(p, k, v)
            p.updated_at = utcnow()

    try:
        start = 0
        if session_url:
            try:
                start, video = client.query_offset(session_url, size)
            except Y.YouTubeError as e:
                if e.kind == "not_found":
                    if status == "finalizing":
                        # all bytes were sent but we never saw the response: do NOT re-upload blindly
                        save(status="unknown")
                        with session_scope() as d2:
                            alerts.raise_alert(d2, "remote_unknown", "job", job_id,
                                               "上传会话已过期且无法确认视频是否已创建", severity="critical",
                                               object_name=f"任务 #{job_id}",
                                               detail={"job_id": job_id, "paused": True,
                                                       "action": "已阻止自动重传，等待人工核对"})
                        return S.Outcome(hold=S.UNKNOWN_REMOTE_RESULT, note="远端结果不明，已阻止自动重传")
                    session_url, start, video = None, 0, None   # partial uploads are discarded by YouTube
                else:
                    raise
            if session_url and video:
                save(video_id=video["id"], status="uploaded", confirmed_offset=size)
                return S.Outcome.advance(S.PROCESSING, "上传已在此前完成", video_id=video["id"])
        if not session_url:
            _check_long_uploads(client, yt_channel_id, ch_title, dur_us)
            session_url = client.create_upload_session(body, size)
            save(session_url_enc=encrypt(session_url), session_created_at=utcnow(), status="uploading",
                 confirmed_offset=0)
            start = 0

        def on_off(o: int):
            vals = {"confirmed_offset": o}
            if o + chunk >= size:
                vals["status"] = "finalizing"   # next request may complete the upload
            save(**vals)
            hb.set_progress(o / size)

        if start + chunk >= size:
            save(status="finalizing")
        video = client.upload_chunks(session_url, final, size, start, chunk, on_off, _cancel_check(hb))
    except Y.YouTubeError as e:
        raise _yt_error_to_stage(e)
    save(video_id=video["id"], status="uploaded", confirmed_offset=size)
    return S.Outcome.advance(S.PROCESSING, f"上传完成 video_id={video['id']}", video_id=video["id"])


# =========================================================== PROCESSING ===
def _taken_days(db, ch: Channel, kind: str = "long", source_id: int | None = None,
                manual: bool = False) -> dict[str, int]:
    """Public / scheduled publications per local day, counted separately for
    long videos and Shorts (each has its own daily limit and time slots);
    Shorts per source (live sources and the local library have their own).
    Hand-published and automatic videos do not take each other's days."""
    tz = ZoneInfo(ch.timezone or "Asia/Shanghai")
    out: dict[str, int] = {}
    for p, j in db.execute(select(Publication, Job).join(Job, Job.id == Publication.job_id).where(
            Publication.channel_id == ch.id, Publication.privacy_applied.in_(["public", "scheduled"]),
            Job.kind == kind, *([Job.source_id == source_id] if source_id else []))).all():
        if S.is_manual(j) != manual:
            continue
        when = p.publish_at or p.published_at
        if when:
            d = when.astimezone(tz).date().isoformat()
            out[d] = out.get(d, 0) + 1
    return out


PUBLIC_CONFIRM_CHECKS = 4   # looks after asking for "public" (about 3.5 min) before calling it locked


def _lock_private(db, p: Publication, channel_id: int, job_id: int, ch_name: str) -> S.Outcome:
    p.privacy_applied = "private"
    p.status = "locked_private"
    p.remote_status = {k: x for k, x in (p.remote_status or {}).items() if k != "public_requested"}
    alerts.raise_alert(db, "job_failed", "channel", channel_id,
                       "视频无法设为公开（API 项目可能尚未通过 YouTube 审核，上传会被锁定为私享）",
                       severity="warning", object_name=ch_name,
                       detail={"job_id": job_id, "action": "视频保持私享"})
    return S.Outcome.advance(S.READY_PRIVATE, "平台未允许公开，保持私享")


def handle_processing(job_id: int, hb) -> S.Outcome:
    from ..youtube import client as Y
    with session_scope() as db:
        job = db.get(Job, job_id)
        ch = db.get(Channel, job.channel_id)
        pub = db.scalar(select(Publication).where(Publication.job_id == job.id))
        if ch.auth_status != "ok":
            raise S.Blocked("youtube_auth", "频道授权失效，等待重新授权", "youtube_auth")
        client, ytcfg = _yt_client(db, ch)
        auto_pub = bool(settings_store.get(db, "auto_publication"))
        meta = json.loads((Path(job.work_dir) / "metadata.json").read_text())
        pub_id, video_id, thumb_set = pub.id, pub.video_id, pub.thumbnail_set
        rs0 = dict(pub.remote_status or {})
        mode, slots, limit, tzname = ch.publish_mode, ch.publish_slots, ch.daily_limit, ch.timezone
        kind = job.kind or "long"
        if kind == "short":
            sh = {**settings_store.get(db, "shorts"), **(_snapshot(job).get("library_shorts") or {})}
            slots = sh.get("publish_slots") or ["12:00", "18:00"]
            limit = max(1, int(sh.get("per_day", 2)))
            if mode == "public":
                mode = "scheduled"     # Shorts go out at their own time slots, not right after upload
        elif kind == "upload":
            up = {**settings_store.get(db, "uploads"), **(_snapshot(job).get("upload") or {})}
            slots = up.get("publish_slots") or ["20:00"]
            limit = max(1, int(up.get("per_day", 1)))
            if up.get("privacy") in ("scheduled", "public", "private"):
                mode = up["privacy"]   # chosen when the batch was published
            elif mode == "public":
                mode = "scheduled"     # older jobs: uploads go out at the upload page's times
        else:
            limit = 1000               # long videos are limited when made, never held back here
        ch_name = ch.title
    try:
        if not thumb_set and meta.get("thumbnail") and meta["thumbnail"].get("path"):
            try:
                client.set_thumbnail(video_id, Path(meta["thumbnail"]["path"]))
                with session_scope() as db:
                    db.get(Publication, pub_id).thumbnail_set = True
            except Y.YouTubeError as e:
                if e.kind == "auth" and e.status == 403:
                    # channel not allowed custom thumbnails (needs phone verification)
                    with session_scope() as db:
                        p = db.get(Publication, pub_id)
                        p.remote_status = {**(p.remote_status or {}), "thumbnail_error": str(e)[:300]}
                        p.thumbnail_set = True   # do not retry forever
                        alerts.raise_alert(db, "job_failed", "channel", job.channel_id,
                                           f"无法设置自定义封面（频道可能未开通该权限）：{e}",
                                           severity="warning", object_name=ch_name,
                                           detail={"job_id": job_id, "action": "视频继续发布，使用 YouTube 自动封面。用频道的 Google 账号打开 "
                                                                         "https://www.youtube.com/verify 完成手机验证后，在任务 #"
                                                                         f"{job_id} 页面点“重新设置封面”"})
                else:
                    raise
        v = client.video_status(video_id)
    except Y.YouTubeError as e:
        raise _yt_error_to_stage(e)
    if v is None:
        if rs0.get("status"):
            # YouTube already returned this video once, so it existed: now it is gone.  One more
            # look to rule out a hiccup, then stop and offer a re-upload (job page).
            missing = int(rs0.get("missing", 0)) + 1
            with session_scope() as db:
                p = db.get(Publication, pub_id)
                p.remote_status = {**(p.remote_status or {}), "missing": missing,
                                   "checked_at": utcnow().isoformat()}
            if missing >= 2:
                raise S.Blocked("video_deleted", "视频已在 YouTube 上被删除（或被平台移除）。"
                                "上传后很快消失多半是频道未完成手机验证（超过 15 分钟的视频会被移除），"
                                "请先到 https://www.youtube.com/verify 验证，然后在任务页点“重新上传”"
                                "（或“立即重试”），用原成片再传一次", "job_failed")
            raise S.Retryable("video_not_found", "YouTube 上查不到该视频，稍后再核对一次", delay_s=60)
        raise S.Retryable("video_not_found", "YouTube 上暂未查询到该视频（若一直查不到，可能已被删除，"
                          "可在任务页点“重新上传”）", delay_s=120)
    st, pd = v.get("status", {}), v.get("processingDetails", {})
    with session_scope() as db:
        p = db.get(Publication, pub_id)
        p.remote_status = {**{k: x for k, x in (p.remote_status or {}).items() if k != "missing"},
                           "status": st, "processing": pd, "checked_at": utcnow().isoformat()}
    upl = st.get("uploadStatus")
    if upl == "deleted":
        raise S.Blocked("video_deleted", "视频已在 YouTube 上被删除。确认后可在任务页点“重新上传”，用原成片再传一次",
                        "job_failed")
    if upl in ("failed", "rejected"):
        raise S.Fatal("remote_rejected", f"YouTube 处理失败: {upl} {st.get('failureReason') or st.get('rejectionReason') or ''}")
    if pd.get("processingStatus") == "failed":
        raise S.Fatal("remote_processing_failed", f"YouTube 处理失败: {pd.get('processingFailureReason')}")
    if upl != "processed" and pd.get("processingStatus") != "succeeded":
        return S.Outcome.wait(90, f"平台处理中（{pd.get('processingStatus') or upl}）")

    asked = int(rs0.get("public_requested", 0))
    if asked:
        # "public" was already requested: right after the change YouTube may still report the
        # old privacy for a while, so look again a few times before calling it locked
        with session_scope() as db:
            p = db.get(Publication, pub_id)
            if st.get("privacyStatus") == "public":
                p.privacy_applied, p.status, p.published_at = "public", "published", utcnow()
                p.remote_status = {k: x for k, x in (p.remote_status or {}).items() if k != "public_requested"}
                return S.Outcome.advance(S.PUBLISHED, "已公开（YouTube 已确认）")
            if asked >= PUBLIC_CONFIRM_CHECKS:
                return _lock_private(db, p, job.channel_id, job_id, ch_name)
            p.remote_status = {**(p.remote_status or {}), "public_requested": asked + 1}
        return S.Outcome.wait(60, f"已请求公开，等待 YouTube 确认（第 {asked + 1} 次核对）")

    if not auto_pub or mode == "private":
        with session_scope() as db:
            p = db.get(Publication, pub_id)
            p.privacy_applied = "private"
            p.status = "ready_private"
        return S.Outcome.advance(S.READY_PRIVATE, "已上传为私享（自动公开未开启或频道策略为私享）")

    tz = ZoneInfo(tzname or "Asia/Shanghai")
    now_local = datetime.now(tz)
    with session_scope() as db:
        ch = db.get(Channel, job.channel_id)
        taken = _taken_days(db, ch, kind, job.source_id if kind == "short" else None, S.is_manual(job))
    try:
        if mode == "public":
            today = now_local.date().isoformat()
            if taken.get(today, 0) >= limit:
                nxt = (now_local + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
                return S.Outcome.wait((nxt - now_local).total_seconds(), "今日发布数已达上限，顺延到明天")
            client.update_status(video_id, "public", None, bool(meta.get("made_for_kids")))
            v2 = client.video_status(video_id)
            actual = (v2 or {}).get("status", {}).get("privacyStatus")
            with session_scope() as db:
                p = db.get(Publication, pub_id)
                if actual != "public":
                    # not visible yet: check again shortly instead of locking at once
                    p.remote_status = {**(p.remote_status or {}), "public_requested": 1}
                    return S.Outcome.wait(30, "已请求公开，等待 YouTube 确认")
                p.privacy_applied, p.status, p.published_at = "public", "published", utcnow()
            return S.Outcome.advance(S.PUBLISHED, "已公开")
        # scheduled
        slot = Y.next_publish_slot(now_local, slots, taken, limit)
        client.update_status(video_id, "private", slot, bool(meta.get("made_for_kids")))
    except Y.YouTubeError as e:
        raise _yt_error_to_stage(e)
    with session_scope() as db:
        p = db.get(Publication, pub_id)
        p.privacy_applied, p.status, p.publish_at = "scheduled", "scheduled", slot.astimezone(timezone.utc)
    return S.Outcome.advance(S.SCHEDULED, f"已定时于 {slot.strftime('%Y-%m-%d %H:%M %Z')} 公开",
                             publish_at=slot.isoformat())


def handle_scheduled(job_id: int, hb) -> S.Outcome:
    from ..youtube import client as Y
    with session_scope() as db:
        job = db.get(Job, job_id)
        pub = db.scalar(select(Publication).where(Publication.job_id == job.id))
        ch = db.get(Channel, job.channel_id)
        if pub.publish_at and utcnow() < pub.publish_at + timedelta(minutes=2):
            return S.Outcome.wait(min(3600.0, (pub.publish_at + timedelta(minutes=2) - utcnow()).total_seconds()),
                                  "等待定时发布时间")
        client, _ = _yt_client(db, ch)
        pub_id, video_id, publish_at, ch_name = pub.id, pub.video_id, pub.publish_at, ch.title
    try:
        v = client.video_status(video_id)
    except Y.YouTubeError as e:
        raise _yt_error_to_stage(e)
    privacy = (v or {}).get("status", {}).get("privacyStatus")
    with session_scope() as db:
        p = db.get(Publication, pub_id)
        p.remote_status = {**(p.remote_status or {}), "status": (v or {}).get("status"),
                           "checked_at": utcnow().isoformat()}
        if privacy == "public":
            p.status, p.published_at = "published", utcnow()
            return S.Outcome.advance(S.PUBLISHED, "定时发布已生效")
        if utcnow() > publish_at + timedelta(minutes=45):
            p.status = "locked_private"
            alerts.raise_alert(db, "job_failed", "channel", job.channel_id,
                               "定时时间已过但视频仍为私享（API 项目可能尚未通过审核）", severity="warning",
                               object_name=ch_name, detail={"job_id": job_id, "action": "视频保持私享"})
            return S.Outcome.advance(S.READY_PRIVATE, "定时时间已过仍未公开，标记为私享")
    return S.Outcome.wait(300, "等待平台完成定时发布")


HANDLERS = {
    S.WAITING_MATERIAL: handle_waiting_material,
    S.PLANNED: handle_planned,
    S.RENDERING: handle_rendering,
    S.QC: handle_qc,
    S.GENERATING: handle_generating,
    S.UPLOADING: handle_uploading,
    S.PROCESSING: handle_processing,
    S.SCHEDULED: handle_scheduled,
}


def handlers_for(role: str) -> dict:
    return {st: HANDLERS[st] for st in S.ROLE_STAGES[role]}
