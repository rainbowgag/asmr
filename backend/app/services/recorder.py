"""recorder: keeps one FFmpeg recording run per live source.

The scheduler decides whether a room is live (source.state).  This service:
  * starts a run when a source is LIVE and nothing is recording it,
  * registers each closed segment (file-close signal from the segment list),
  * marks a new run after any interruption (``gap_before``), never pretending
    two runs are continuous,
  * stops gracefully when the room goes offline or the source is disabled,
  * never starts new recordings when disk space is low.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

from sqlalchemy import func, select

from .. import settings_store
from ..config import get_settings
from ..db import session_scope, utcnow
from ..jobs.system import disk_free_gb
from ..models import LiveSource, MediaFile, RecordingSession
from ..notify import alerts
from ..recorder import cookies
from ..recorder.base import AdapterError, get_adapter
from ..recorder.process import RecordingProcess
from ..security import decrypt, redact
from .base import STOP, heartbeat, install_signals, setup_logging

log = logging.getLogger("recorder")
US = 1_000_000
# When a broadcast ends, Douyin keeps reporting the room as live (with a dead stream URL that
# answers 404) for several minutes.  Failures within this time after a long run ended are the
# end of the broadcast, not a broken recorder: retry with backoff but raise no alert.
END_GRACE_S = 900
# Douyin's stream host resolves to several nodes and some may be unreachable from a server for a
# while.  Every attempt gets a fresh node, so do not back off for long: the broadcast goes on.
CONNECT_FAILED = re.compile(r"Connection to tcp://\S+ failed")
CONNECT_RETRY_MAX_S = 60
# The connection broke in the middle of a recording (FFmpeg does not reconnect FLV by itself, see
# recorder.process): the broadcast goes on, so come back quickly.
DROPPED = re.compile(r"Connection timed out|Connection reset|Input/output error|End of file")
DROPPED_RETRY_MAX_S = 20


@dataclass
class Active:
    source_id: int
    session_id: int
    run_no: int
    run_offset_us: int
    proc: RecordingProcess
    last_end_us: int = 0
    next_seq: int = 0
    confirmed: bool = False      # ran for 2 minutes: an earlier "recording failing" alert is over


def _minutes(hhmm: str) -> int:
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


def in_record_window(pipe: dict, now: datetime | None = None) -> bool:
    """May a new recording start right now?  ``always`` mode: yes.
    ``window`` mode: from record_window_start (local time) until the end of
    that day.  A recording that has started is never cut by the clock: it runs
    until the duration limit (record_max_minutes) or the end of the broadcast."""
    if pipe.get("record_mode", "always") != "window":
        return True
    tz = ZoneInfo(get_settings().timezone)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    return now.hour * 60 + now.minute >= _minutes(pipe.get("record_window_start", "20:00"))


def local_day_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Start of today and of tomorrow (local midnight, settings timezone) as UTC times."""
    tz = ZoneInfo(get_settings().timezone)
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    nxt = (start + timedelta(days=1, hours=2)).replace(hour=0)   # safe across DST changes
    return start.astimezone(timezone.utc), nxt.astimezone(timezone.utc)


def recorded_today_us(db, since: datetime) -> dict[int, int]:
    """Live-recorded material per source whose segments closed since ``since``
    (uploaded files and library items do not count)."""
    rows = db.execute(select(MediaFile.source_id, func.coalesce(func.sum(MediaFile.duration_us), 0))
                      .join(RecordingSession, RecordingSession.id == MediaFile.session_id)
                      .where(RecordingSession.is_upload.is_(False), MediaFile.closed_at >= since)
                      .group_by(MediaFile.source_id))
    return {int(sid): int(total) for sid, total in rows if sid is not None}


class Recorder:
    def __init__(self):
        self.active: dict[int, Active] = {}
        self.fail_times: dict[int, list[float]] = {}
        self.retry_at: dict[int, float] = {}
        self.ended_at: dict[int, float] = {}   # when a run of at least 2 minutes last ended by itself
        self.alerted: set[int] = set()          # sources with a "recording failing" alert raised here

    # ---------------------------------------------------------- helpers ---
    def _register(self, a: Active, closed) -> None:
        if not closed:
            return
        with session_scope() as db:
            for seg in closed:
                exists = db.scalar(select(MediaFile.id).where(MediaFile.session_id == a.session_id,
                                                              MediaFile.run_no == a.run_no,
                                                              MediaFile.seq == seg.seq))
                if exists:
                    continue
                db.add(MediaFile(source_id=a.source_id, session_id=a.session_id, run_no=a.run_no, seq=seg.seq,
                                 path=str(seg.path), session_offset_us=a.run_offset_us + seg.start_us,
                                 duration_us=seg.end_us - seg.start_us, gap_before=(seg.seq == 0 and a.run_no > 0),
                                 status="closed", closed_at=utcnow()))
                a.last_end_us = max(a.last_end_us, seg.end_us)
        log.info("source %s: %d segment(s) closed", a.source_id, len(closed))

    def _session_for(self, db, src: LiveSource, live_key: str, title: str) -> RecordingSession:
        sess = db.scalar(select(RecordingSession).where(RecordingSession.source_id == src.id,
                                                        RecordingSession.status == "active")
                         .order_by(RecordingSession.id.desc()))
        if sess is not None and live_key and sess.live_key and sess.live_key != live_key:
            sess.status, sess.ended_at = "ended", utcnow()    # a different broadcast started
            sess = None
        if sess is None:
            sess = RecordingSession(source_id=src.id, live_key=live_key or f"auto-{int(time.time())}",
                                    started_at=utcnow(), status="active", run_count=0, title=title[:250])
            db.add(sess)
            db.flush()
        return sess

    def _record_failure(self, src_id: int, name: str, reason: str, max_delay: int = 300) -> None:
        now = time.time()
        lst = [t for t in self.fail_times.get(src_id, []) if now - t < 3600]
        lst.append(now)
        self.fail_times[src_id] = lst
        delay = min(max_delay, 10 * 2 ** min(5, len(lst) - 1))
        self.retry_at[src_id] = now + delay
        if now - self.ended_at.get(src_id, 0.0) < END_GRACE_S:
            log.info("source %s: start failed right after the broadcast's recording ended, retry in %ss "
                     "(no alert): %s", src_id, int(delay), reason[:200])
            return
        with session_scope() as db:
            cfg = settings_store.get(db, "notify")
            thr_n, thr_min = int(cfg.get("record_fail_threshold", 3)), float(cfg.get("record_fail_minutes", 10))
            recent = [t for t in lst if now - t < thr_min * 60]
            if len(lst) >= thr_n or (recent and now - recent[0] >= thr_min * 60):
                alerts.raise_alert(db, "record_failing", "source", src_id, reason, object_name=name,
                                   detail={"action": f"自动退避重连（下次 {int(delay)} 秒后）"})
                self.alerted.add(src_id)

    def _resolve_offline_alerts(self, sources: dict) -> None:
        """The scheduler saw the room go offline (or the source was disabled) after start
        failures: those were the end of the broadcast, the alert is over."""
        for sid in list(self.alerted):
            state, enabled, _ = sources.get(sid, ("OFFLINE", False, ""))
            if sid not in self.active and (state == "OFFLINE" or not enabled):
                with session_scope() as db:
                    alerts.resolve_alert(db, "record_failing", "source", sid,
                                         note="直播已结束，之前的录制失败是下播时拉流地址失效导致的。")
                self.alerted.discard(sid)
                self.fail_times.pop(sid, None)
                log.info("source %s: offline now, record_failing alert resolved", sid)

    # ------------------------------------------------------------- start ---
    def start(self, src: LiveSource) -> None:
        cfg_pipe = None
        with session_scope() as db:
            src = db.get(LiveSource, src.id)
            cfg_pipe = settings_store.get(db, "pipeline")
            cands = cookies.candidates(db, src)
            adapter_name, adapter_cfg, room_id, name = src.adapter, src.adapter_config, src.room_id, src.display_name
        try:
            st, mode = cookies.status_with_fallback(session_scope, src.id, get_adapter(adapter_name, adapter_cfg),
                                                    room_id, cands)
        except AdapterError as e:
            if e.kind == "auth":
                with session_scope() as db:
                    s2 = db.get(LiveSource, src.id)
                    s2.state, s2.last_error = "AUTH_REQUIRED", str(e)
                    alerts.raise_alert(db, "cookie_invalid", "source", src.id, f"登录与匿名身份均被拒绝：{e}",
                                       severity="critical",
                                       object_name=name, detail={"paused": True, "action": "该直播源录制已暂停"})
            else:
                self._record_failure(src.id, name, f"获取拉流地址失败：{e}")
            return
        if not st.is_live or not st.stream_url:
            with session_scope() as db:
                s2 = db.get(LiveSource, src.id)
                if s2.state in ("LIVE", "RECORDING"):
                    s2.state = "OFFLINE"
                # the room is reachable and simply offline: earlier start failures were the end
                # of the broadcast (dead stream URL), so a pending "recording failing" alert is over
                if alerts.resolve_alert(db, "record_failing", "source", src.id,
                                        note="直播已结束，之前的录制失败是下播时拉流地址失效导致的。"):
                    log.info("source %s: offline now, record_failing alert resolved", src.id)
            self.fail_times.pop(src.id, None)
            self.alerted.discard(src.id)
            return
        with session_scope() as db:
            capped = db.scalar(select(RecordingSession.id).where(
                RecordingSession.source_id == src.id, RecordingSession.status == "capped",
                RecordingSession.live_key == (st.live_key or "")).limit(1))
        if capped:
            # this broadcast already reached the recording time limit: do not record it again
            self.retry_at[src.id] = time.time() + 300
            return
        with session_scope() as db:
            s2 = db.get(LiveSource, src.id)
            sess = self._session_for(db, s2, st.live_key, st.title)
            run_no = sess.run_count
            sess.run_count += 1
            run_offset = int((utcnow() - sess.started_at).total_seconds() * US)
            # the first run starts the session timeline at 0
            if run_no == 0:
                run_offset = 0
                sess.started_at = utcnow()
            else:
                prev_end = db.scalar(select(func.max(MediaFile.session_offset_us + MediaFile.duration_us))
                                     .where(MediaFile.session_id == sess.id)) or 0
                run_offset = max(run_offset, int(prev_end) + US)   # never overlap the previous run
            s2.state = "RECORDING"
            s2.last_live_at = utcnow()
            sess_id = sess.id
        run_dir = get_settings().recordings_dir / f"src_{src.id}" / f"sess_{sess_id}" / f"run_{run_no:03d}"
        proc = RecordingProcess(run_dir, st.stream_url, st.stream_headers,
                                int(cfg_pipe.get("record_segment_seconds", 900)))
        proc.start_record()
        self.active[src.id] = Active(src.id, sess_id, run_no, run_offset, proc)
        with session_scope() as db:
            s3 = db.get(LiveSource, src.id)
            s3.live_info = {**(s3.live_info or {}), **st.public(), "cookie_mode": mode}
        log.info("source %s: recording run %s of session %s (%s, %s)", src.id, run_no, sess_id, st.quality, mode)

    # -------------------------------------------------------------- tick ---
    def tick(self) -> None:
        with session_scope() as db:
            sources = {s.id: (s.state, s.enabled, s.display_name) for s in db.scalars(select(LiveSource))}
            disk = settings_store.get(db, "disk")
            pipe = settings_store.get(db, "pipeline")
            conc = int(pipe.get("record_concurrency", 1) or 1)
            limit_us = int(float(pipe.get("record_max_minutes", 0) or 0) * 60 * US)
            daily_us = int(float(pipe.get("record_daily_max_minutes", 0) or 0) * 60 * US)
            day_start, day_next = local_day_bounds()
            today = recorded_today_us(db, day_start) if daily_us else {}
        allowed_now = in_record_window(pipe)
        min_free = float(disk.get("min_free_gb", 10))
        free = disk_free_gb()

        self._resolve_offline_alerts(sources)

        # 1) harvest closed segments, handle exits and stop requests
        for sid, a in list(self.active.items()):
            self._register(a, a.proc.list_closed_segments())
            state, enabled, name = sources.get(sid, ("OFFLINE", False, ""))
            want_stop = (not enabled) or state in ("OFFLINE", "PAUSED", "AUTH_REQUIRED") or free < min_free / 3
            recorded_us = a.run_offset_us + int((time.time() - a.proc.started_at) * US)
            capped = bool(limit_us) and recorded_us >= limit_us
            # today's total: registered segments + the part of this run not registered yet
            run_us = int((time.time() - a.proc.started_at) * US)
            day_full = bool(daily_us) and today.get(sid, 0) + max(0, run_us - a.last_end_us) >= daily_us
            if capped or day_full:
                want_stop = True
            if want_stop and a.proc.alive():
                log.info("source %s: stopping recording (state=%s free=%.1fGB capped=%s day_full=%s)",
                         sid, state, free, capped, day_full)
                a.proc.stop_record()
            elif not a.confirmed and time.time() - a.proc.started_at > 120 and a.proc.alive():
                a.confirmed = True
                with session_scope() as db:
                    alerts.resolve_alert(db, "record_failing", "source", sid)
                self.fail_times.pop(sid, None)
                self.alerted.discard(sid)
            if not a.proc.alive():
                self._register(a, a.proc.list_closed_segments())
                self._register(a, a.proc.recover_unlisted(a.last_end_us))
                rc = a.proc.returncode()
                del self.active[sid]
                ran_s = time.time() - a.proc.started_at
                if not want_stop:
                    if ran_s >= 120:
                        self.ended_at[sid] = time.time()
                    tail = redact(a.proc.stderr_tail(600))
                    err = a.proc.stderr_tail(4000)
                    no_conn = CONNECT_FAILED.search(err)
                    # picture was being recorded before the connection broke
                    dropped = not no_conn and a.last_end_us > 0 and DROPPED.search(err)
                    if dropped and ran_s < 30:
                        self._record_failure(sid, name, f"拉流连接反复中断，会自动重连：{tail[-200:]}",
                                             DROPPED_RETRY_MAX_S)
                    elif not dropped and (ran_s < 30 or rc not in (0, 255)):
                        self._record_failure(sid, name, ("连不上直播平台的拉流节点，会自动换节点重试：" if no_conn else "")
                                             + f"录制进程退出 (code {rc})：{tail[-200:]}",
                                             CONNECT_RETRY_MAX_S if no_conn else 300)
                    else:
                        self.retry_at[sid] = time.time() + 5   # stream ended or hiccup: re-check quickly
                        self.fail_times.pop(sid, None)         # it did record: earlier failures are over
                    with session_scope() as db:
                        s2 = db.get(LiveSource, sid)
                        if s2.state == "RECORDING":
                            s2.state = "LIVE"
                            s2.next_check_at = utcnow()   # let the scheduler confirm quickly
                elif capped:
                    with session_scope() as db:
                        sess = db.get(RecordingSession, a.session_id)
                        if sess is not None and sess.status == "active":
                            sess.status, sess.ended_at = "capped", utcnow()
                        s2 = db.get(LiveSource, sid)
                        if s2.state == "RECORDING":
                            s2.state = "LIVE"
                    self.retry_at[sid] = time.time() + 300
                    log.info("source %s: recording time limit reached (%.1f min)", sid, recorded_us / 60e6)
                elif day_full:
                    # today's recording allowance is used up: pause until local midnight; the
                    # session stays open so tomorrow's run of the same broadcast continues it
                    with session_scope() as db:
                        s2 = db.get(LiveSource, sid)
                        if s2.state == "RECORDING":
                            s2.state = "LIVE"
                    self.retry_at[sid] = time.time() + 60
                    log.info("source %s: daily recording limit reached, next start after %s", sid, day_next)
                else:
                    with session_scope() as db:
                        s2 = db.get(LiveSource, sid)
                        if s2.state == "RECORDING":
                            s2.state = "OFFLINE"
                if ran_s > 120:
                    with session_scope() as db:
                        alerts.resolve_alert(db, "record_failing", "source", sid)
                    self.fail_times.pop(sid, None)
                    self.alerted.discard(sid)

        # 2) start recordings for live sources
        if free < min_free:
            if any(st in ("LIVE",) and en for st, en, _ in sources.values()):
                with session_scope() as db:
                    alerts.raise_alert(db, "disk_low", "system", "disk", f"剩余 {free:.1f} GB，低于 {min_free} GB",
                                       severity="critical", object_name="服务器磁盘",
                                       detail={"paused": True, "action": "已暂停新录制与新合成"})
            return
        resumable = set()
        if not allowed_now:
            # before today's start time only an interrupted recording may resume
            with session_scope() as db:
                resumable = set(db.scalars(select(RecordingSession.source_id).where(
                    RecordingSession.status == "active", RecordingSession.is_upload.is_(False),
                    RecordingSession.started_at > utcnow() - timedelta(hours=24))))
        for sid, (state, enabled, _name) in sources.items():
            if len(self.active) >= conc:
                break
            if sid in self.active or not enabled or state not in ("LIVE", "RECORDING"):
                continue
            if not allowed_now and sid not in resumable:
                continue
            if time.time() < self.retry_at.get(sid, 0):
                continue
            if daily_us and today.get(sid, 0) >= daily_us:
                continue      # re-checked every tick, so raising the limit takes effect at once
            with session_scope() as db:
                src = db.get(LiveSource, sid)
                db.expunge(src)
            try:
                self.start(src)
            except Exception as e:  # noqa: BLE001
                log.exception("start failed for source %s", sid)
                self._record_failure(sid, _name, f"启动录制失败：{e}")

    def shutdown(self) -> None:
        for a in list(self.active.values()):
            a.proc.stop_record()
            self._register(a, a.proc.list_closed_segments())
            self._register(a, a.proc.recover_unlisted(a.last_end_us))
        self.active.clear()

    def adopt_orphans(self) -> None:
        """After a restart, segments that were written but never registered."""
        root = get_settings().recordings_dir
        if not root.exists():
            return
        with session_scope() as db:
            known = set(db.scalars(select(MediaFile.path)))
        for run_dir in root.glob("src_*/sess_*/run_*"):
            try:
                sid = int(run_dir.parts[-3].split("_")[1])
                sess_id = int(run_dir.parts[-2].split("_")[1])
                run_no = int(run_dir.parts[-1].split("_")[1])
            except (ValueError, IndexError):
                continue
            proc = RecordingProcess(run_dir, "", {})
            proc._seen = {Path(p).name for p in known if str(run_dir) in p}
            with session_scope() as db:
                prev = db.scalar(select(MediaFile).where(MediaFile.session_id == sess_id, MediaFile.run_no == run_no)
                                 .order_by(MediaFile.seq.desc()))
                sess = db.get(RecordingSession, sess_id)
                if sess is None:
                    continue
                if prev is not None:
                    # offset of the run = first registered file's offset
                    first = db.scalar(select(MediaFile).where(MediaFile.session_id == sess_id,
                                                              MediaFile.run_no == run_no).order_by(MediaFile.seq))
                    run_offset = first.session_offset_us
                    last_end = prev.session_offset_us + prev.duration_us - run_offset
                else:
                    # nothing registered for this run: place it after everything known in the session
                    end = db.scalar(select(func.max(MediaFile.session_offset_us + MediaFile.duration_us))
                                    .where(MediaFile.session_id == sess_id))
                    run_offset = int(end) + US if end is not None else 0
                    last_end = 0
            a = Active(sid, sess_id, run_no, run_offset, proc, last_end_us=last_end)
            closed = proc.list_closed_segments() + proc.recover_unlisted(last_end)
            self._register(a, closed)


def main() -> None:
    setup_logging("recorder")
    install_signals()
    rec = Recorder()
    rec.adopt_orphans()
    last_hb = 0.0
    while not STOP.is_set():
        try:
            rec.tick()
        except Exception:
            log.exception("recorder tick failed")
        if time.monotonic() - last_hb > 30:
            heartbeat("recorder", {"active": list(rec.active)})
            last_hb = time.monotonic()
        STOP.wait(3)
    rec.shutdown()
