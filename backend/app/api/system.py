from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..db import SessionLocal, get_db, utcnow
from ..jobs import states as S
from ..jobs import system as sysinfo
from ..models import AlertState, AuditEvent, Channel, Job, LiveSource, Publication, ServiceHeartbeat, User
from . import serializers as ser
from .deps import APIError, current_session, current_user, page_params
from .files import ranged_file, safe_child

router = APIRouter(prefix="/api/v1", tags=["system"])


def dashboard_data(db: Session) -> dict:
    tz = ZoneInfo(get_settings().timezone)
    today0 = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    counts: dict[str, int] = {}
    for stage, hold, n in db.execute(select(Job.stage, Job.hold, func.count()).group_by(Job.stage, Job.hold)):
        counts[hold or stage] = counts.get(hold or stage, 0) + n
    published_today = db.scalar(select(func.count(Publication.id)).where(
        Publication.published_at >= today0)) or 0
    uploaded_today = db.scalar(select(func.count(Publication.id)).where(
        Publication.video_id.is_not(None), Publication.updated_at >= today0)) or 0
    sources = [{"id": s.id, "name": s.display_name or s.room_id, "state": s.state, "enabled": s.enabled,
                "cookie_status": s.cookie_status, "last_check_at": ser.iso(s.last_check_at),
                "last_error": s.last_error, "title": (s.live_info or {}).get("title")}
               for s in db.scalars(select(LiveSource).where(LiveSource.deleted_at.is_(None)).order_by(LiveSource.id))]
    running = [ser.job(j) for j in db.scalars(select(Job).where(Job.lease_owner.is_not(None)).limit(10))]
    queue = [ser.job(j) for j in db.scalars(select(Job).where(Job.stage.not_in(list(S.TERMINAL_STAGES)),
                                                              (Job.hold.is_(None)) | (Job.hold.not_in(["CANCELED", "FAILED"])))
                                            .order_by(Job.id.desc()).limit(10))]
    alerts = [{"key": a.dedupe_key, "kind": a.kind, "severity": a.severity, "summary": a.summary,
               "object_name": a.object_name, "count": a.count, "last_at": ser.iso(a.last_at)}
              for a in db.scalars(select(AlertState).where(AlertState.active.is_(True))
                                  .order_by(AlertState.last_at.desc()).limit(8))]
    beats = {h.name: ser.iso(h.at) for h in db.scalars(select(ServiceHeartbeat))}
    flags = {k: settings_store.get(db, k) for k in ("auto_run", "auto_publication", "global_pause", "setup_completed")}
    return {"counts": counts, "published_today": published_today, "uploaded_today": uploaded_today,
            "sources": sources, "running": running, "queue": queue, "alerts": alerts, "services": beats,
            "flags": flags,
            "resources": {"cpu": sysinfo.cpu_percent(0.2), "load": sysinfo.load_avg(), "cpus": sysinfo.cpu_count(),
                          "memory": sysinfo.memory(), "disk": sysinfo.disk_usage()},
            "time": utcnow().isoformat()}


@router.get("/dashboard")
def dashboard(db: Session = Depends(get_db), u: User = Depends(current_user)):
    return dashboard_data(db)


@router.get("/healthz", include_in_schema=False)
def healthz(db: Session = Depends(get_db)):
    """Unauthenticated liveness probe for Docker: reveals nothing."""
    db.execute(text("SELECT 1"))
    return {"ok": True}


@router.get("/system/health")
def health(db: Session = Depends(get_db), u: User = Depends(current_user)):
    import shutil as sh
    s = get_settings()
    beats = {h.name: {"at": ser.iso(h.at), "age_s": int((utcnow() - h.at).total_seconds()), "info": h.info}
             for h in db.scalars(select(ServiceHeartbeat))}
    yt = settings_store.get(db, "youtube")
    mail = settings_store.get(db, "mail")
    return {
        "database": True,
        "ffmpeg": bool(sh.which(s.ffmpeg_bin)),
        "vad_model": s.vad_model_path.exists(),
        "master_key": True,
        "services": beats,
        "disk": sysinfo.disk_usage(), "memory": sysinfo.memory(), "load": sysinfo.load_avg(),
        "oauth_configured": bool(yt.get("client_id") and settings_store.get_secret(db, "google_client_secret")),
        "mail_configured": bool(mail.get("enabled") and mail.get("host") and mail.get("recipients")),
        "public_base_url": s.public_base_url, "oauth_redirect_uri": s.oauth_redirect_uri,
    }


@router.get("/system/previews/{name}")
def preview_file(name: str, ws=Depends(current_session)):
    return ranged_file(safe_child(get_settings().previews_dir, name))


_bench_lock = threading.Lock()


@router.post("/system/diagnostics")
def run_diagnostics(bench_seconds: int = 0, u: User = Depends(current_user)):
    """Collect environment facts; optionally run the render benchmark in the background."""
    from .. import diagnostics
    rep = diagnostics.collect()
    out = get_settings().data_dir / "diagnostics.json"
    prev = json.loads(out.read_text()) if out.exists() else {}
    rep["benchmark"] = prev.get("benchmark")
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=2))
    if bench_seconds:
        if not _bench_lock.acquire(blocking=False):
            raise APIError(409, "busy", "基准测试正在运行")

        def _run():
            try:
                b = diagnostics.bench_render(max(30, min(bench_seconds, 1200)))
                cur = json.loads(out.read_text())
                cur["benchmark"] = b
                out.write_text(json.dumps(cur, ensure_ascii=False, indent=2))
            except Exception as e:  # noqa: BLE001
                cur = json.loads(out.read_text())
                cur["benchmark"] = {"error": str(e)[:300]}
                out.write_text(json.dumps(cur, ensure_ascii=False, indent=2))
            finally:
                _bench_lock.release()
        threading.Thread(target=_run, daemon=True).start()
        rep["benchmark"] = {"running": True}
    return rep


@router.get("/system/diagnostics")
def get_diagnostics(u: User = Depends(current_user)):
    out = get_settings().data_dir / "diagnostics.json"
    rep = json.loads(out.read_text()) if out.exists() else {}
    if _bench_lock.locked():
        rep["benchmark"] = {"running": True}
    return rep


@router.get("/audit")
def audit_log(page: int = 1, size: int = 50, db: Session = Depends(get_db), u: User = Depends(current_user)):
    page, size = page_params(page, size)
    rows = db.scalars(select(AuditEvent).order_by(AuditEvent.id.desc()).offset((page - 1) * size).limit(size))
    return {"items": [{"actor": a.actor, "object_type": a.object_type, "object_id": a.object_id, "action": a.action,
                       "diff": a.diff, "at": ser.iso(a.at)} for a in rows]}


@router.get("/events")
async def events(request: Request, ws=Depends(current_session)):
    """Server-sent events: a dashboard snapshot every 3 seconds."""
    async def gen():
        while True:
            if await request.is_disconnected():
                break
            def snap():
                db = SessionLocal()
                try:
                    return dashboard_data(db)
                finally:
                    db.close()
            data = await asyncio.to_thread(snap)
            yield f"event: dashboard\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
            await asyncio.sleep(3)
    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
