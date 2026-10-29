"""Database-backed job queue with leases and heartbeats.

* claim(): row lock with SKIP LOCKED; only jobs whose lease expired (or never
  had one) and whose next_run_at has passed are eligible.
* A heartbeat thread extends the lease while the handler runs and notices
  cancellation.
* finish(): applies the handler outcome only if this worker still owns the
  lease (a stale worker can never overwrite newer state).
"""
from __future__ import annotations

import logging
import random
import socket
import threading
import time
import traceback
from datetime import timedelta
from typing import Callable

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from .. import settings_store
from ..db import SessionLocal, session_scope, utcnow
from ..models import Job, JobStep
from ..notify import alerts
from ..security import redact
from . import states as S

log = logging.getLogger(__name__)

LEASE_S = 120
HEARTBEAT_S = 30


def owner_id(role: str) -> str:
    return f"{role}@{socket.gethostname()}:{threading.get_ident()}"


def claim(db: Session, stages: list[str], owner: str, *, paused: bool = False) -> Job | None:
    now = utcnow()
    q = (select(Job)
         .where(Job.stage.in_(stages),
                or_(Job.hold.is_(None), Job.hold == S.RETRY_WAIT),
                or_(Job.next_run_at.is_(None), Job.next_run_at <= now),
                or_(Job.lease_until.is_(None), Job.lease_until < now))
         .order_by(Job.priority, Job.next_run_at.nulls_first(), Job.id)
         .limit(1)
         .with_for_update(skip_locked=True))
    if paused:
        # global pause: do not start new material planning
        q = q.where(Job.stage != S.WAITING_MATERIAL)
    job = db.scalars(q).first()
    if job is None:
        return None
    job.lease_owner = owner
    job.lease_until = now + timedelta(seconds=LEASE_S)
    job.heartbeat_at = now
    if job.hold == S.RETRY_WAIT:
        job.hold = None
    job.updated_at = now
    db.commit()
    return job


class Heartbeat:
    """Keeps the lease alive; sets ``cancelled`` when the job is cancelled."""

    def __init__(self, job_id: int, owner: str):
        self.job_id, self.owner = job_id, owner
        self.cancelled = False
        self.lost = False
        self._stop = threading.Event()
        self._progress: float | None = None
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._t.start()
        return self

    def set_progress(self, p: float):
        self._progress = p

    def _run(self):
        while not self._stop.wait(HEARTBEAT_S):
            try:
                with session_scope() as db:
                    vals = {"lease_until": utcnow() + timedelta(seconds=LEASE_S), "heartbeat_at": utcnow()}
                    if self._progress is not None:
                        vals["progress"] = round(self._progress, 4)
                    res = db.execute(update(Job).where(Job.id == self.job_id, Job.lease_owner == self.owner)
                                     .values(**vals).returning(Job.hold))
                    row = res.first()
                    if row is None:
                        self.lost = True
                    elif row[0] == S.CANCELED:
                        self.cancelled = True
            except Exception:  # pragma: no cover - transient DB errors
                log.exception("heartbeat failed")

    def stop(self):
        self._stop.set()
        self._t.join(timeout=5)

    def should_stop(self) -> bool:
        return self.cancelled or self.lost


def backoff_s(attempt: int, base: float, cap: float) -> float:
    d = min(cap, base * (2 ** max(0, attempt - 1)))
    return d * random.uniform(0.8, 1.2)


def finish(job_id: int, owner: str, step_id: int | None, outcome: S.Outcome | None,
           error: Exception | None, t0: float) -> None:
    """Apply an outcome or an error.  Only the lease owner may write."""
    with session_scope() as db:
        job = db.get(Job, job_id, with_for_update=True)
        if job is None or job.lease_owner != owner:
            log.warning("job %s: lease lost; outcome discarded", job_id)
            return
        step = db.get(JobStep, step_id) if step_id else None
        now = utcnow()
        retry_cfg = settings_store.get(db, "retry")
        src_name = f"任务 #{job.id}"
        if job.hold == S.CANCELED:
            _release(job)
            if step:
                step.status, step.finished_at = "canceled", now
            return
        if error is None and outcome is not None:
            if outcome.output:
                job.output = {**(job.output or {}), **outcome.output}
            if outcome.progress is not None:
                job.progress = outcome.progress
            if outcome.next_stage:
                job.stage = outcome.next_stage
                job.attempt = 0
                job.next_run_at = None
                job.progress = 0.0
                job.error_code = job.error_message = None
                if job.stage in S.TERMINAL_STAGES:
                    alerts.resolve_alert(db, "job_failed", "job", job.id)
            elif outcome.wait_s is not None:
                job.next_run_at = now + timedelta(seconds=outcome.wait_s)
            if outcome.hold:
                job.hold = outcome.hold
            if step:
                step.status = "ok" if outcome.next_stage else ("hold" if outcome.hold else "wait")
                step.detail = {**(step.detail or {}), "note": outcome.note[:500]}
        else:
            err = error or RuntimeError("no outcome")
            msg = redact(str(getattr(err, "message", None) or err))[:2000]
            code = getattr(err, "code", type(err).__name__)
            job.error_code, job.error_message = code, msg
            if isinstance(err, S.Blocked):
                job.hold = S.BLOCKED
                alerts.raise_alert(db, err.alert_kind or "job_failed", "job", job.id, msg, object_name=src_name,
                                   detail={"job_id": job.id, "stage": job.stage, "paused": True,
                                           "action": "任务已阻断，等待人工处理"})
                st = "blocked"
            elif isinstance(err, S.Fatal):
                job.hold = S.FAILED
                _release(job)
                alerts.raise_alert(db, "job_failed", "job", job.id, msg, object_name=src_name,
                                   detail={"job_id": job.id, "stage": job.stage, "paused": True,
                                           "action": "不可重试的错误，任务已失败"})
                st = "error"
            else:
                job.attempt += 1
                max_att = int(retry_cfg.get("max_attempts", 5))
                if job.attempt >= max_att:
                    job.hold = S.FAILED if not isinstance(err, S.Retryable) else S.BLOCKED
                    alerts.raise_alert(db, "job_failed", "job", job.id, msg, object_name=src_name,
                                       detail={"job_id": job.id, "stage": job.stage, "paused": True,
                                               "action": f"已重试 {job.attempt} 次仍失败，已停止"})
                    st = "error"
                else:
                    delay = getattr(err, "delay_s", None) or backoff_s(
                        job.attempt, float(retry_cfg.get("base_s", 30)), float(retry_cfg.get("max_backoff_s", 1800)))
                    job.hold = S.RETRY_WAIT
                    job.next_run_at = now + timedelta(seconds=delay)
                    st = "retry"
            if step:
                step.status = st
                step.error = msg
                if not isinstance(err, S.StageError):
                    step.detail = {**(step.detail or {}),
                                   "trace": redact("".join(traceback.format_exception(err))[-3000:])}
        if step:
            step.finished_at = now
            step.duration_s = round(time.monotonic() - t0, 2)
        job.lease_owner = None
        job.lease_until = None
        job.updated_at = now


def _release(job: Job) -> None:
    """Release reserved (not consumed) material when a job ends without output."""
    from ..models import RangeReservation
    from sqlalchemy.orm import object_session
    db = object_session(job)
    if db is None:
        return
    db.execute(update(RangeReservation).where(RangeReservation.job_id == job.id,
                                              RangeReservation.state == "reserved")
               .values(state="released"))


def run_once(role: str, handlers: dict[str, Callable], *, paused_check: Callable[[Session], bool] | None = None
             ) -> bool:
    """Claim and run one job for ``role``.  Returns True if a job was processed."""
    owner = owner_id(role)
    stages = list(handlers)
    db = SessionLocal()
    try:
        paused = bool(paused_check(db)) if paused_check else False
        job = claim(db, stages, owner, paused=paused)
        if job is None:
            return False
        job_id, stage, attempt = job.id, job.stage, job.attempt
        step = JobStep(job_id=job_id, stage=stage, status="running", attempt=attempt, detail={})
        db.add(step)
        db.commit()
        step_id = step.id
    finally:
        db.close()

    hb = Heartbeat(job_id, owner).start()
    t0 = time.monotonic()
    outcome, error = None, None
    try:
        outcome = handlers[stage](job_id, hb)
    except Exception as e:   # noqa: BLE001 - every error is recorded
        error = e
        if not isinstance(e, S.StageError):
            log.exception("job %s stage %s crashed", job_id, stage)
    finally:
        hb.stop()
    finish(job_id, owner, step_id, outcome, error, t0)
    return True


def recover_expired_leases(db: Session) -> int:
    """Called at service start: jobs whose worker died are simply claimable again
    once the lease is past; log how many are in that state."""
    now = utcnow()
    n = db.scalar(select(Job.id).where(and_(Job.lease_until.is_not(None), Job.lease_until < now)).limit(1))
    return 1 if n else 0
