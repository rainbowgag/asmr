"""scheduler: live-status polling, job creation, material planning,
retention cleanup, alert reminders and service health."""
from __future__ import annotations

import logging
import random
import time
from datetime import timedelta

from sqlalchemy import func, select

from .. import settings_store
from ..db import session_scope, utcnow
from ..jobs import cleanup, queue
from ..jobs import states as S
from ..jobs.handlers import handlers_for
from ..jobs.system import disk_free_gb, mem_available_mb
from ..models import (Channel, Job, LiveSource, RecordingSession, ServiceHeartbeat, Template)
from ..notify import alerts
from ..recorder import cookies
from ..recorder.base import AdapterError, get_adapter
from ..security import decrypt
from .base import STOP, heartbeat, install_signals, setup_logging

log = logging.getLogger("scheduler")


# ------------------------------------------------------------ live checks ---
def close_stopped_sessions() -> int:
    """A source that was disabled (or paused) while live is no longer polled,
    so its broadcast session would stay 'active' forever.  End it once the
    recorder has let go of it."""
    n = 0
    with session_scope() as db:
        for sess in db.scalars(select(RecordingSession).join(LiveSource, LiveSource.id == RecordingSession.source_id)
                               .where(RecordingSession.status.in_(["active", "capped"]), RecordingSession.is_upload.is_(False),
                                      (LiveSource.enabled.is_(False)) | (LiveSource.state == "PAUSED"),
                                      LiveSource.state != "RECORDING")):
            sess.status, sess.ended_at = "ended", utcnow()
            n += 1
    return n


def check_sources() -> int:
    close_stopped_sessions()
    now = utcnow()
    with session_scope() as db:
        due = [s.id for s in db.scalars(select(LiveSource).where(
            LiveSource.enabled.is_(True), LiveSource.deleted_at.is_(None), LiveSource.state != "PAUSED",
            (LiveSource.next_check_at.is_(None)) | (LiveSource.next_check_at <= now)))]
        pc = settings_store.get(db, "pipeline")
    n = 0
    for sid in due:
        if STOP.is_set():
            break
        check_one(sid, pc)
        n += 1
    return n


def check_one(sid: int, pc: dict) -> None:
    with session_scope() as db:
        src = db.get(LiveSource, sid)
        cands = cookies.candidates(db, src)
        adapter, acfg, room, interval, name = src.adapter, src.adapter_config, src.room_id, src.check_interval_s, \
            src.display_name
        fails = src.fail_count
    jitter = float(pc.get("check_jitter_s", 15))
    try:
        st, mode = cookies.status_with_fallback(session_scope, sid, get_adapter(adapter, acfg), room, cands)
    except AdapterError as e:
        with session_scope() as db:
            src = db.get(LiveSource, sid)
            src.last_check_at = utcnow()
            src.last_error = str(e)[:500]
            if e.kind == "auth":
                # every identity (including anonymous) was refused
                src.state = "AUTH_REQUIRED"
                src.next_check_at = utcnow() + timedelta(seconds=max(300, interval))
                alerts.raise_alert(db, "cookie_invalid", "source", sid, f"登录与匿名身份均被拒绝：{e}", severity="critical",
                                   object_name=name, detail={"paused": True,
                                                             "action": "该直播源监测与录制已暂停，其他直播源不受影响"})
            else:
                src.fail_count = fails + 1
                backoff = min(float(pc.get("max_backoff_s", 900)), interval * 2 ** min(6, src.fail_count))
                src.next_check_at = utcnow() + timedelta(seconds=backoff + random.uniform(0, jitter))
        return
    with session_scope() as db:
        src = db.get(LiveSource, sid)
        src.last_check_at = utcnow()
        src.fail_count = 0
        src.last_error = None
        if mode == "source":
            src.cookie_status = "ok"
        alerts.resolve_alert(db, "cookie_invalid", "source", sid)
        src.live_info = {**st.public(), "cookie_mode": mode}
        if st.anchor and not src.display_name:
            src.display_name = st.anchor[:250]
        if st.is_live:
            if src.state in ("OFFLINE", "AUTH_REQUIRED", "LIVE"):
                src.state = "LIVE"
            src.last_live_at = utcnow()
        else:
            src.state = "OFFLINE"
            for sess in db.scalars(select(RecordingSession).where(RecordingSession.source_id == sid,
                                                                  RecordingSession.status.in_(["active", "capped"]),
                                                                  RecordingSession.is_upload.is_(False))):
                sess.status, sess.ended_at = "ended", utcnow()
        src.next_check_at = utcnow() + timedelta(seconds=interval + random.uniform(-jitter, jitter))


# ------------------------------------------------------------ job creation ---
def create_jobs() -> int:
    created = 0
    with session_scope() as db:
        if not settings_store.get(db, "auto_run") or settings_store.get(db, "global_pause"):
            return 0
        all_settings = settings_store.get_all(db)
        max_pending = int(all_settings["pipeline"].get("max_pending_jobs", 2))
        for src in db.scalars(select(LiveSource).where(LiveSource.enabled.is_(True), LiveSource.deleted_at.is_(None))):
            if not src.channel_id or not src.template_id:
                continue
            ch = db.get(Channel, src.channel_id)
            tpl = db.get(Template, src.template_id)
            if ch is None or not ch.enabled or tpl is None or not tpl.current_version_id:
                continue
            open_jobs = db.scalars(select(Job).where(Job.source_id == src.id, Job.kind == "long",
                                                     Job.stage.not_in(list(S.TERMINAL_STAGES)),
                                                     (Job.hold.is_(None)) | (Job.hold.not_in(list(S.FINAL_HOLDS))))
                                   ).all()
            # The source was moved to another channel: a job still waiting for material follows it
            # (nothing is made yet).  Jobs already made for the old channel stay there and must not
            # use up the new channel's max_pending_jobs, or no long video would ever be made again.
            for j in open_jobs:
                if j.stage == S.WAITING_MATERIAL and j.channel_id != src.channel_id:
                    log.info("source %s: waiting job #%s moved from channel %s to %s",
                             src.id, j.id, j.channel_id, src.channel_id)
                    j.channel_id = src.channel_id
            open_jobs = [j for j in open_jobs if j.channel_id == src.channel_id]
            if any(j.stage == S.WAITING_MATERIAL for j in open_jobs) or len(open_jobs) >= max_pending:
                continue
            snap = {k: all_settings[k] for k in ("pipeline", "encode", "qc", "vad", "title")}
            snap["source"] = {"content_tags_ja": src.content_tags_ja, "content_tags_en": src.content_tags_en}
            db.add(Job(source_id=src.id, channel_id=src.channel_id, stage=S.WAITING_MATERIAL,
                       template_version_id=tpl.current_version_id, config_snapshot=snap, output={}))
            created += 1
    return created


def _local_midnight_utc() -> "datetime":
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from ..config import get_settings
    tz = ZoneInfo(get_settings().timezone)
    return datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def create_short_jobs() -> int:
    """Shorts: up to shorts.per_day jobs per source per local day, one at a time."""
    created = 0
    with session_scope() as db:
        if not settings_store.get(db, "auto_run") or settings_store.get(db, "global_pause"):
            return 0
        all_settings = settings_store.get_all(db)
        sh = all_settings["shorts"]
        per_day = int(sh.get("per_day", 2))
        if not sh.get("enabled") or per_day <= 0:
            return 0
        since = _local_midnight_utc()
        for src in db.scalars(select(LiveSource).where(LiveSource.enabled.is_(True), LiveSource.deleted_at.is_(None),
                                                       LiveSource.short_template_id.is_not(None))):
            if not src.channel_id:
                continue
            ch = db.get(Channel, src.channel_id)
            tpl = db.get(Template, src.short_template_id)
            if ch is None or not ch.enabled or tpl is None or tpl.archived or not tpl.current_version_id:
                continue
            today = sum(1 for j in db.scalars(select(Job).where(   # Shorts created by hand do not count
                Job.source_id == src.id, Job.kind == "short", Job.created_at >= since,
                (Job.hold.is_(None)) | (Job.hold != S.CANCELED))) if not S.is_manual(j))
            waiting = db.scalar(select(func.count(Job.id)).where(
                Job.source_id == src.id, Job.kind == "short", Job.stage.in_([S.WAITING_MATERIAL, S.PLANNED]),
                (Job.hold.is_(None)) | (Job.hold.not_in(list(S.FINAL_HOLDS))))) or 0
            if today >= per_day or waiting:
                continue
            snap = {k: all_settings[k] for k in ("pipeline", "encode", "qc", "vad", "title", "shorts")}
            snap["source"] = {"content_tags_ja": src.content_tags_ja, "content_tags_en": src.content_tags_en}
            db.add(Job(source_id=src.id, channel_id=src.channel_id, stage=S.WAITING_MATERIAL, kind="short",
                       template_version_id=tpl.current_version_id, config_snapshot=snap, output={}, priority=60))
            created += 1
    return created


def create_library_short_jobs() -> int:
    """Shorts cut from the local video library: library_shorts.per_day per local day, one at a time.
    Videos set to "Shorts only" come first (taking turns, fewest Shorts first) with their own
    length and template -- also when the general library Shorts switch is off; then, if that
    switch is on, Shorts from any library video."""
    from ..jobs import uploads
    from ..models import MediaFile, RecordingSession
    with session_scope() as db:
        if not settings_store.get(db, "auto_run") or settings_store.get(db, "global_pause"):
            return 0
        all_settings = settings_store.get_all(db)
        ls = all_settings["library_shorts"]
        per_day = int(ls.get("per_day", 2))
        src_id = uploads.upload_source_id(db)
        if per_day <= 0 or src_id is None:
            return 0
        ch = db.get(Channel, ls["channel_id"]) if ls.get("channel_id") else uploads.effective_channel(db)
        if ch is None or not ch.enabled:
            return 0
        since = _local_midnight_utc()
        today = db.scalar(select(func.count(Job.id)).where(
            Job.source_id == src_id, Job.kind == "short", Job.created_at >= since,
            (Job.hold.is_(None)) | (Job.hold != S.CANCELED))) or 0
        waiting = db.scalar(select(func.count(Job.id)).where(
            Job.source_id == src_id, Job.kind == "short", Job.stage.in_([S.WAITING_MATERIAL, S.PLANNED]),
            (Job.hold.is_(None)) | (Job.hold.not_in(list(S.FINAL_HOLDS))))) or 0
        if today >= per_day or waiting:
            return 0

        # 1) videos set to "Shorts only"
        made = uploads.item_short_counts(db)
        pick = None
        for sess in db.scalars(select(RecordingSession).where(RecordingSession.source_id == src_id,
                                                              RecordingSession.status.not_in(uploads.GONE),
                                                              RecordingSession.upload_mode == uploads.SHORTS)
                               .order_by(RecordingSession.id)):
            o = uploads.shorts_options(db, sess)
            if o["exhausted"] or (o["max"] and made.get(sess.id, 0) >= o["max"]):
                continue
            tpl = uploads.usable_template(db, o["template_id"])
            mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sess.id, MediaFile.status == "ok").limit(1))
            if tpl is None or mf is None:
                continue
            if pick is None or made.get(sess.id, 0) < made.get(pick[0].id, 0):
                pick = (sess, o, tpl, mf)
        item = None
        if pick is not None:
            sess, o, tpl, mf = pick
            if o["remove_speech"] and mf.vad_status == "skipped":
                mf.vad_status = "pending"      # clips are picked on analysed material
            item = {"session_id": sess.id, "seconds": o["seconds"], "remove_speech": o["remove_speech"]}
        else:
            # 2) Shorts from any library video (the library Shorts switch)
            tpl = uploads.usable_template(db, ls.get("template_id"))
            if not ls.get("enabled") or tpl is None:
                return 0
            for f in db.scalars(select(MediaFile).where(MediaFile.source_id == src_id, MediaFile.status == "ok",
                                                        MediaFile.vad_status == "skipped")):
                f.vad_status = "pending"
        src = uploads.upload_source(db)
        snap = {k: all_settings[k] for k in ("pipeline", "encode", "qc", "vad", "title", "shorts")}
        snap["library_shorts"] = ls
        if item:
            snap["library_item"] = item
        snap["source"] = {"content_tags_ja": src.content_tags_ja, "content_tags_en": src.content_tags_en}
        db.add(Job(source_id=src_id, channel_id=ch.id, stage=S.WAITING_MATERIAL, kind="short",
                   template_version_id=tpl.current_version_id, config_snapshot=snap, output={}, priority=60))
        return 1


def create_library_publish_jobs() -> int:
    """Auto-publish the local library: every day, queue uploads.per_day unpublished videos."""
    from ..jobs import uploads
    with session_scope() as db:
        if not settings_store.get(db, "auto_run") or settings_store.get(db, "global_pause"):
            return 0
        if not settings_store.get(db, "uploads").get("auto_publish"):
            return 0
        before = db.scalar(select(func.count(Job.id)).where(Job.kind == "upload")) or 0
        problems = uploads.auto_publish(db)
        db.flush()
        n = (db.scalar(select(func.count(Job.id)).where(Job.kind == "upload")) or 0) - before
        if problems:
            alerts.raise_alert(db, "job_failed", "system", "library_auto_publish",
                               "素材库自动发布：有视频没能加入发布队列 —— " + "；".join(problems[:3]),
                               severity="warning", object_name="本地素材库",
                               detail={"action": "检查默认模板 / 发布频道设置，或在素材库里单独处理这些视频"})
        else:
            alerts.resolve_alert(db, "job_failed", "system", "library_auto_publish")
        return n


# ----------------------------------------------------------------- health ---
SERVICES = ["recorder", "worker-media", "worker-render", "worker-download", "publisher", "notifier"]


def health_checks() -> None:
    now = utcnow()
    with session_scope() as db:
        beats = {h.name: h.at for h in db.scalars(select(ServiceHeartbeat))}
        for name in SERVICES:
            at = beats.get(name)
            if at is None:
                continue   # never started (e.g. during first setup)
            if now - at > timedelta(minutes=5):
                alerts.raise_alert(db, "service_down", "service", name, f"后台服务 {name} 超过 5 分钟没有心跳",
                                   severity="critical", object_name=name)
            else:
                alerts.resolve_alert(db, "service_down", "service", name)
        disk = settings_store.get(db, "disk")
        free = disk_free_gb()
        min_free = float(disk.get("min_free_gb", 10))
        if free < min_free:
            # also without live sources (library-only panels): renders wait here silently otherwise
            alerts.raise_alert(db, "disk_low", "system", "disk", f"剩余 {free:.1f} GB，低于 {min_free:g} GB",
                               severity="critical", object_name="服务器磁盘",
                               detail={"paused": True, "action": "已暂停新录制与新合成；请在素材库删除一些视频"})
        elif free >= min_free + 2:
            alerts.resolve_alert(db, "disk_low", "system", "disk")
        if mem_available_mb() < 300:
            alerts.raise_alert(db, "memory_pressure", "system", "memory",
                               f"可用内存仅 {mem_available_mb():.0f} MB", severity="warning", object_name="服务器内存",
                               detail={"action": "新合成已暂缓，录制不受影响"})
        elif mem_available_mb() > 800:
            alerts.resolve_alert(db, "memory_pressure", "system", "memory")
        alerts.remind_due(db)


def account_check() -> None:
    """Douyin login: validity once a day, expiry reminders."""
    from ..models import DouyinAccount
    with session_scope() as db:
        acc = db.get(DouyinAccount, cookies.ACCOUNT_ID)
        if acc is None or not acc.cookie_enc:
            return
        if acc.last_check_at and utcnow() - acc.last_check_at < timedelta(hours=24):
            return
        cookies.daily_check(db)


def _paused(db) -> bool:
    return bool(settings_store.get(db, "global_pause"))


def main() -> None:
    setup_logging("scheduler")
    install_signals()
    planner = handlers_for("planner")
    last = {"jobs": 0.0, "cleanup": 0.0, "health": 0.0, "hb": 0.0, "account": 0.0}
    while not STOP.is_set():
        t = time.monotonic()
        try:
            check_sources()
            if t - last["jobs"] > 20:
                create_jobs()
                create_short_jobs()
                create_library_short_jobs()
                create_library_publish_jobs()
                last["jobs"] = t
            # planning is quick DB work: drain what is ready
            for _ in range(10):
                if not queue.run_once("planner", planner, paused_check=_paused):
                    break
            if t - last["health"] > 60:
                health_checks()
                last["health"] = t
            if t - last["account"] > 3600:
                account_check()
                last["account"] = t
            if t - last["cleanup"] > 600:
                cleanup.run()
                last["cleanup"] = t
        except Exception:
            log.exception("scheduler tick failed")
        if t - last["hb"] > 30:
            heartbeat("scheduler")
            last["hb"] = t
        STOP.wait(3)
