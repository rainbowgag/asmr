"""Retention policy (plan section 10, 存储与备份)."""
from __future__ import annotations

import logging
import shutil
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import delete, select

from .. import settings_store
from ..config import get_settings
from ..core import intervals as iv
from ..db import session_scope, utcnow
from ..models import Job, LoginAttempt, MediaFile, OAuthState, RangeReservation, RecordingSession, WebSession
from . import material, uploads
from . import states as S

log = logging.getLogger("cleanup")
US = 1_000_000
KEEP_HOLDS = {S.BLOCKED, S.UNKNOWN_REMOTE_RESULT, S.FAILED, S.RETRY_WAIT}
# the video has been uploaded to YouTube
POSTED_STAGES = {S.PROCESSING, S.SCHEDULED, S.PUBLISHED, S.READY_PRIVATE}


def _rm(path: Path) -> int:
    try:
        if path.is_dir():
            n = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
            shutil.rmtree(path, ignore_errors=True)
            return n
        if path.exists():
            n = path.stat().st_size
            path.unlink()
            return n
    except OSError:
        log.exception("delete failed: %s", path)
    return 0


def run(dry_run: bool = False) -> dict:
    freed = 0
    deleted_media = 0
    now = utcnow()
    with session_scope() as db:
        ret = settings_store.get(db, "retention")
        pc = settings_store.get(db, "pipeline")
        min_len = min(pc.get("selection_tiers", [60])) * US
        pad = int(float(pc.get("speech_pad_s", 0.7)) * US)

        # --- job intermediates and finals
        for job in db.scalars(select(Job).where(Job.work_dir.is_not(None))):
            wd = Path(job.work_dir)
            past_qc = job.stage in (S.GENERATING, S.UPLOADING, S.PROCESSING, S.SCHEDULED, S.PUBLISHED,
                                    S.READY_PRIVATE)
            # age of the finished video, not of the job row: a job that waits (channel disabled, daily
            # limit) is touched every few minutes and would keep its intermediates forever
            try:
                made_age = time.time() - (wd / "final.mp4").stat().st_mtime
            except OSError:
                made_age = (now - job.updated_at).total_seconds()
            if past_qc and job.hold not in KEEP_HOLDS and made_age > float(ret["intermediate_hours"]) * 3600:
                for sub in ("parts", "frames"):
                    if (wd / sub).exists() and not dry_run:
                        freed += _rm(wd / sub)
            terminal = job.stage in S.TERMINAL_STAGES and job.hold is None
            if (terminal and now - job.updated_at > timedelta(days=float(ret["final_days"]))
                    and (wd / "final.mp4").exists()):
                if not dry_run:
                    freed += _rm(wd / "final.mp4")
                    job.output = {**(job.output or {}), "final_deleted_at": now.isoformat()}
            if job.hold == S.CANCELED and now - job.updated_at > timedelta(hours=float(ret["intermediate_hours"])):
                if wd.exists() and not dry_run:
                    freed += _rm(wd)

        # --- local video library: kept until deleted by hand, or once published
        up_src = uploads.upload_source_id(db)
        if settings_store.get(db, "uploads").get("delete_after_publish", True):
            # a library Short that is being made from a video keeps that file
            busy = set()
            if up_src is not None:
                for sj in db.scalars(select(Job).where(Job.source_id == up_src, Job.kind == "short",
                                                       Job.stage.not_in(list(S.TERMINAL_STAGES)),
                                                       (Job.hold.is_(None)) | (Job.hold.not_in(list(S.FINAL_HOLDS))))):
                    busy |= {int(p["session_id"]) for p in ((sj.output or {}).get("plan") or {}).get("pieces", [])}
                    item = (sj.config_snapshot or {}).get("library_item")
                    if item:                       # not planned yet, but bound to its video
                        busy.add(int(item["session_id"]))
            for sid, jobs in uploads.item_jobs(db).items():
                if sid in busy:
                    continue
                j = uploads.live_job(jobs)
                if j is None or j.stage not in S.TERMINAL_STAGES or j.hold is not None:
                    continue
                if (j.output or {}).get("source_deleted_at"):
                    continue
                if not dry_run:
                    for f in db.scalars(select(MediaFile).where(MediaFile.session_id == sid,
                                                                MediaFile.status != "deleted")):
                        freed += _rm(Path(f.path)) + _rm(Path(f.path + ".jpg"))
                        f.status, f.deleted_at = "deleted", now
                        deleted_media += 1
                    if j.work_dir:
                        freed += _rm(Path(j.work_dir) / "final.mp4") + _rm(Path(j.work_dir) / "parts")
                    j.output = {**(j.output or {}), "source_deleted_at": now.isoformat(),
                                "final_deleted_at": now.isoformat()}
            # a "Shorts only" video goes once its Shorts are finished (limit reached or material
            # used up) and none of them is still being made
            made = uploads.item_short_counts(db)
            for sess in db.scalars(select(RecordingSession).where(RecordingSession.source_id == up_src,
                                                                  RecordingSession.status != "deleted",
                                                                  RecordingSession.upload_mode == uploads.SHORTS)):
                o = uploads.shorts_options(db, sess)
                if sess.id in busy or not (o["exhausted"] or (o["max"] and made.get(sess.id, 0) >= o["max"])):
                    continue
                if not dry_run:
                    for f in db.scalars(select(MediaFile).where(MediaFile.session_id == sess.id,
                                                                MediaFile.status != "deleted")):
                        freed += _rm(Path(f.path)) + _rm(Path(f.path + ".jpg"))
                        f.status, f.deleted_at = "deleted", now
                        deleted_media += 1

        # --- recordings
        jobs_by_id = {j.id: j for j in db.scalars(select(Job))}
        sessions = {s.id: s for s in db.scalars(select(RecordingSession))}
        mat_cache: dict[int, material.SessionMaterial] = {}
        pub_max = timedelta(days=float(ret.get("published_source_days", 3)))
        for f in db.scalars(select(MediaFile).where(MediaFile.status.in_(["ok", "bad"]))):
            if not f.closed_at:
                continue
            if up_src is not None and f.source_id == up_src:
                continue       # library files: never removed by the retention rules

            age = now - f.closed_at
            if f.status == "bad":
                if age > timedelta(days=1) and not dry_run:
                    freed += _rm(Path(f.path))
                    f.status, f.deleted_at = "deleted", now
                    deleted_media += 1
                continue
            a = f.session_offset_us
            b = a + int(f.duration_us or 0)
            resv = db.scalars(select(RangeReservation).where(RangeReservation.session_id == f.session_id,
                                                             RangeReservation.state != "released",
                                                             RangeReservation.start_us < b,
                                                             RangeReservation.end_us > a)).all()
            keep = False
            consumed_done = False
            published_old = False
            for r in resv:
                j = jobs_by_id.get(r.job_id)
                if r.state == "reserved":
                    keep = True
                    break
                if j is None:
                    continue
                if j.stage in POSTED_STAGES and age > pub_max:
                    # already on YouTube and older than the limit: the source goes, whatever the
                    # job's state (the final video is what a re-upload needs)
                    published_old = consumed_done = True
                    continue
                if j.hold in KEEP_HOLDS or j.stage not in S.TERMINAL_STAGES:
                    keep = True    # still uploading / uncertain: keep recovery inputs
                    break
                if now - j.updated_at < timedelta(hours=float(ret["consumed_hours"])):
                    keep = True
                    break
                consumed_done = True
            if keep:
                continue
            expired = published_old or age > timedelta(days=float(ret["unconsumed_days"]))
            if not expired:
                sess = sessions.get(f.session_id)
                if sess is None:
                    continue
                if f.session_id not in mat_cache:
                    mat_cache[f.session_id] = material.session_material(db, sess, pad)
                usable_here = iv.intersect(mat_cache[f.session_id].usable, [(a, b)])
                # material that still has (or may still grow into) a usable range stays
                if any(e - s >= min_len for s, e in usable_here) or (sess.status == "active"
                                                                     and age < timedelta(hours=6)):
                    continue
                if not consumed_done and f.vad_status != "done":
                    continue
            if not dry_run:
                freed += _rm(Path(f.path))
                f.status, f.deleted_at = "deleted", now
                deleted_media += 1

        # --- library uploads that were paused and never resumed
        partial = get_settings().recordings_dir / "local_uploads" / "partial"
        if partial.exists():
            for p in partial.iterdir():
                if time.time() - p.stat().st_mtime > 3 * 86400 and not dry_run:
                    freed += _rm(p)

        # --- previews, sessions, auth leftovers
        prev = get_settings().previews_dir
        if prev.exists():
            for p in prev.iterdir():
                if time.time() - p.stat().st_mtime > 86400 and not dry_run:
                    freed += _rm(p)
        db.execute(delete(WebSession).where(WebSession.expires_at < now))
        db.execute(delete(OAuthState).where(OAuthState.created_at < now - timedelta(hours=1)))
        db.execute(delete(LoginAttempt).where(LoginAttempt.at < now - timedelta(days=7)))
    if freed or deleted_media:
        log.info("cleanup freed %.2f GB, %d recordings deleted", freed / 1024 ** 3, deleted_media)
    return {"freed_bytes": freed, "deleted_media": deleted_media}
