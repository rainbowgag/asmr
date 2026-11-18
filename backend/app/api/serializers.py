"""Model -> JSON (never includes secrets)."""
from __future__ import annotations

from ..jobs import states as S
from ..models import Asset, Channel, Job, LiveSource, Template


def iso(dt):
    return dt.isoformat() if dt else None


def source(s: LiveSource) -> dict:
    return {
        "id": s.id, "platform": s.platform, "room_id": s.room_id, "url": s.url, "display_name": s.display_name,
        "note": s.note, "tags": s.tags or [], "content_tags_ja": s.content_tags_ja or [],
        "content_tags_en": s.content_tags_en or [], "description": s.description, "adapter": s.adapter,
        "adapter_config": s.adapter_config or {}, "cookie_set": bool(s.cookie_enc), "cookie_status": s.cookie_status,
        "use_account": s.use_account, "cookie_mode": (s.live_info or {}).get("cookie_mode"),
        "template_id": s.template_id, "short_template_id": s.short_template_id, "channel_id": s.channel_id, "enabled": s.enabled, "state": s.state,
        "check_interval_s": s.check_interval_s, "last_check_at": iso(s.last_check_at),
        "next_check_at": iso(s.next_check_at), "last_live_at": iso(s.last_live_at), "last_error": s.last_error,
        "live_info": s.live_info or {}, "vad_threshold": s.vad_threshold, "qc_speech_ratio": s.qc_speech_ratio,
        "remove_speech": s.remove_speech is not False,
        "created_at": iso(s.created_at),
    }


def _auth_client(c: Channel) -> str | None:
    """Which OAuth client the channel was authorised with ("web" | "device"); no token values."""
    if not c.tokens_enc:
        return None
    try:
        import json
        from ..security import decrypt
        return json.loads(decrypt(c.tokens_enc)).get("client") or "web"
    except Exception:
        return None


def channel(c: Channel) -> dict:
    return {
        "id": c.id, "yt_channel_id": c.yt_channel_id, "title": c.title, "auth_status": c.auth_status,
        "authorized": bool(c.tokens_enc), "auth_client": _auth_client(c), "confirmed": c.confirmed,
        "timezone": c.timezone,
        "publish_mode": c.publish_mode, "publish_slots": c.publish_slots or [], "daily_limit": c.daily_limit,
        "category_id": c.category_id, "description_template": c.description_template,
        "default_tags": c.default_tags or [], "notify_emails": c.notify_emails or [], "enabled": c.enabled,
        "last_error": c.last_error, "created_at": iso(c.created_at),
    }


def asset(a: Asset) -> dict:
    return {"id": a.id, "kind": a.kind, "filename": a.filename, "mime": a.mime, "width": a.width,
            "height": a.height, "size": a.size, "has_alpha": a.has_alpha, "created_at": iso(a.created_at),
            "duration_s": round(a.duration_ms / 1000, 1) if a.duration_ms else None,
            "url": f"/api/v1/assets/{a.id}/content"}


def template(t: Template, current_spec: dict | None = None, version: int | None = None) -> dict:
    return {"id": t.id, "name": t.name, "current_version_id": t.current_version_id, "archived": t.archived,
            "current_version": version, "spec": current_spec, "created_at": iso(t.created_at)}


def job(j: Job, source_name: str = "", channel_name: str = "") -> dict:
    out = j.output or {}
    return {
        "id": j.id, "kind": j.kind or "long", "source_id": j.source_id, "source_name": source_name,
        "channel_id": j.channel_id,
        "channel_name": channel_name, "stage": j.stage, "hold": j.hold, "status": j.status,
        "status_label": S.STAGE_LABEL.get(j.status, j.status), "attempt": j.attempt,
        "replan_count": j.replan_count, "next_run_at": iso(j.next_run_at), "progress": j.progress,
        "running": j.lease_owner is not None, "error_code": j.error_code, "error_message": j.error_message,
        "title": j.title, "template_version_id": j.template_version_id, "manual_redo": j.manual_redo,
        "planned_us": (out.get("plan") or {}).get("total_us"), "video_id": out.get("video_id"),
        "publish_at": out.get("publish_at"), "created_at": iso(j.created_at), "updated_at": iso(j.updated_at),
    }
