from __future__ import annotations

import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..db import get_db, utcnow
from ..models import AIRequest, AlertState, NotificationOutbox, User
from ..notify import alerts
from ..security import UnsafeURL, check_public_url, mask
from . import serializers as ser
from .deps import APIError, audit, current_user, page_params

router = APIRouter(prefix="/api/v1", tags=["settings"])

EDITABLE = {"pipeline", "vad", "encode", "qc", "retention", "disk", "retry", "ai_text", "ai_image", "title",
            "thumbnail", "youtube", "mail", "notify", "logs", "shorts", "brand"}
PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"}


def _validate(key: str, v: dict) -> None:
    def rng(name, lo, hi, d=v):
        if name in d and not (lo <= float(d[name]) <= hi):
            raise APIError(422, "invalid", f"{key}.{name} 必须在 {lo}–{hi} 之间")
    if key == "pipeline":
        rng("target_seconds", 60, 6 * 3600)
        rng("material_buffer_seconds", 60, 8 * 3600)
        rng("max_segments", 1, 200)
        rng("speech_pad_s", 0, 5)
        rng("record_segment_seconds", 60, 3600)
        rng("record_concurrency", 1, 8)
        rng("record_max_minutes", 0, 24 * 60)
        rng("record_daily_max_minutes", 0, 24 * 60)
        if "record_mode" in v and v["record_mode"] not in ("always", "window"):
            raise APIError(422, "invalid", "录制模式只能是 always 或 window")
        if "record_window_start" in v and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(v["record_window_start"])):
            raise APIError(422, "invalid", f"开始时间格式应为 HH:MM：{v['record_window_start']}")
        rng("max_pending_jobs", 1, 20)
        if "selection_tiers" in v:
            t = v["selection_tiers"]
            if not isinstance(t, list) or not t or any(not isinstance(x, int) or x < 1 for x in t):
                raise APIError(422, "invalid", "selection_tiers 必须是正整数列表（秒）")
        if v.get("decision_mode") not in (None, "rolling", "after_stream"):
            raise APIError(422, "invalid", "decision_mode 无效")
        if v.get("shortfall_policy") not in (None, "wait", "short_after_end"):
            raise APIError(422, "invalid", "shortfall_policy 无效")
    elif key == "encode":
        if "preset" in v and v["preset"] not in PRESETS:
            raise APIError(422, "invalid", "preset 无效")
        rng("crf", 10, 35)
        rng("fps", 15, 60)
        if "audio_bitrate" in v and not re.fullmatch(r"\d{2,3}k", str(v["audio_bitrate"])):
            raise APIError(422, "invalid", "audio_bitrate 例如 192k")
        for k in ("width", "height"):
            if k in v and (int(v[k]) % 2 or not 320 <= int(v[k]) <= 3840):
                raise APIError(422, "invalid", f"{k} 必须为 320–3840 的偶数")
    elif key == "vad":
        rng("threshold", 0.05, 0.95)
        rng("neg_threshold_delta", 0.0, 0.5)
        rng("min_speech_ms", 32, 2000)
        rng("min_silence_ms", 32, 5000)
    elif key in ("ai_text", "ai_image"):
        if "base_url" in v:
            try:
                check_public_url(str(v["base_url"]).rstrip("/"), allowed_schemes=("https",), resolve=False)
            except UnsafeURL as e:
                raise APIError(422, "invalid", f"base_url 不安全：{e}")
        rng("daily_budget_usd", 0, 1000)
        rng("daily_max_calls", 0, 10000)
        rng("timeout_s", 5, 900)
        if key == "ai_image" and v.get("adapter") not in (None, "openai_edit", "openai_generate", "async_json", "qwen_comfy",
                                                                     "ark_seedream"):
            raise APIError(422, "invalid", "图片适配器无效")
        if key == "ai_image":
            rng("frame_attempts", 1, 10)
        allowed = {"content_tags", "duration_minutes", "title_ja", "source_description", "target_min",
                   "target_max", "hard_limit", "no_talking_note"}
        for pk in ("prompt", "fallback_prompt"):
            if pk in v:
                used = set(re.findall(r"\{(\w+)\}", str(v[pk] or "")))
                bad = used - allowed
                if bad:
                    raise APIError(422, "invalid", f"提示词只能使用白名单变量，发现：{', '.join(bad)}")
    elif key == "thumbnail":
        if "text_mode" in v and v["text_mode"] not in ("fixed", "ai", "none"):
            raise APIError(422, "invalid", "封面文字方式只能是 fixed / ai / none")
        if "fixed_text" in v and len(str(v["fixed_text"])) > 30:
            raise APIError(422, "invalid", "封面文字最多 30 个字符")
    elif key == "shorts":
        rng("per_day", 0, 6)
        rng("clip_seconds", 5, 60)
        rng("lookback_days", 1, 30)
        rng("title_target_min", 5, 90)
        rng("title_target_max", 10, 90)
        if "publish_slots" in v:
            sl = v["publish_slots"]
            if not isinstance(sl, list) or any(not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(x)) for x in sl):
                raise APIError(422, "invalid", "发布时间格式应为 HH:MM")
    elif key == "brand":
        for k, n in (("app_name", 80), ("operator", 120), ("contact_email", 254), ("intro", 600)):
            if k in v and len(str(v[k] or "")) > n:
                raise APIError(422, "invalid", f"{k} 最多 {n} 个字符")
        if v.get("contact_email") and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v["contact_email"]):
            raise APIError(422, "invalid", f"联系邮箱格式不正确：{v['contact_email']}")
    elif key == "title":
        rng("min_len", 1, 100)
        rng("hard_limit", 20, 100)
        rng("similarity", 0.5, 1.0)
        rng("max_regenerations", 0, 5)
    elif key == "mail":
        if v.get("security") not in (None, "ssl", "starttls"):
            raise APIError(422, "invalid", "security 只能是 ssl 或 starttls（不支持明文）")
        rng("port", 1, 65535)
        for e in v.get("recipients") or []:
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e):
                raise APIError(422, "invalid", f"收件人格式不正确：{e}")
    elif key == "notify":
        rng("cooldown_min", 1, 1440)
        rng("reminder_hours", 0.5, 168)
        if v.get("webhook_url"):
            try:
                check_public_url(v["webhook_url"], allowed_schemes=("https",), resolve=False)
            except UnsafeURL as e:
                raise APIError(422, "invalid", f"webhook 地址不安全：{e}")


@router.get("/settings")
def get_settings_all(db: Session = Depends(get_db), u: User = Depends(current_user)):
    s = settings_store.get_all(db)
    if (s.get("shorts") or {}).get("title_prompt", "").strip() == settings_store.LEGACY_SHORTS_TITLE_PROMPT:
        s["shorts"] = {**s["shorts"], "title_prompt": ""}   # shown as "follow the title prompt"
    return {"settings": s, "secrets": settings_store.secret_status(db),
            "env": {"public_base_url": get_settings().public_base_url,
                    "oauth_redirect_uri": get_settings().oauth_redirect_uri,
                    "timezone": get_settings().timezone}}


class FlagsIn(BaseModel):
    auto_run: bool | None = None
    auto_publication: bool | None = None
    global_pause: bool | None = None
    setup_completed: bool | None = None


@router.post("/system/flags")
def set_flags(body: FlagsIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    for k, v in body.model_dump(exclude_none=True).items():
        settings_store.put(db, k, v)
    audit(db, u, "settings", "flags", "update", body.model_dump(exclude_none=True))
    db.commit()
    return {k: settings_store.get(db, k) for k in ("auto_run", "auto_publication", "global_pause", "setup_completed")}


class SecretIn(BaseModel):
    name: str
    value: str | None = Field(None, max_length=4000)


@router.put("/secrets")
def put_secret(body: SecretIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    if body.name not in settings_store.SECRET_NAMES:
        raise APIError(404, "not_found", "未知密钥")
    settings_store.put_secret(db, body.name, (body.value or "").strip() or None)
    audit(db, u, "secret", body.name, "set" if body.value else "clear")
    db.commit()
    return {"name": body.name, "set": bool(body.value), "masked": mask(body.value)}


# ------------------------------------------------------------------- AI ---
class AITestIn(BaseModel):
    kind: str = Field(pattern="^(text|image)$")


@router.post("/ai/test")
def ai_test(body: AITestIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    from PIL import Image
    from ..ai import providers as P
    key_name = "ai_text_key" if body.kind == "text" else "ai_image_key"
    key = settings_store.get_secret(db, key_name)
    cfg = settings_store.get(db, "ai_text" if body.kind == "text" else "ai_image")
    if not key and (body.kind == "text" or P.needs_key(cfg)):
        raise APIError(422, "no_key", "请先保存 API 密钥")
    key = key or ""
    try:
        if body.kind == "text":
            res = P.capability_test_text(cfg, key)
        else:
            ref = get_settings().previews_dir / f"aitest_{uuid.uuid4().hex[:8]}.png"
            ref.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (512, 512), (180, 150, 120)).save(ref)
            res = P.capability_test_image(cfg, key, ref)
            ref.unlink(missing_ok=True)
        status = "ok"
    except P.AIError as e:
        db.add(AIRequest(kind="test", provider=cfg.get("adapter") or cfg.get("provider", ""), model=cfg.get("model", ""),
                         status="error", error=str(e)[:500], request_id=e.request_id))
        db.commit()
        raise APIError(400, f"ai_{e.kind}", str(e), e.retryable)
    db.add(AIRequest(kind="test", provider=cfg.get("adapter") or cfg.get("provider", ""), model=cfg.get("model", ""),
                     status=status, request_id=res.get("request_id"), latency_ms=res.get("latency_ms"),
                     result_summary={k: v for k, v in res.items() if k != "sample"}))
    db.commit()
    return res


class CoverPreviewIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)   # the prompt in the box (not saved yet)
    upload_id: int | None = None                          # screenshot from this library video
    source_id: int | None = None                          # ... or from this live source's recordings
    library: bool = False                                 # ... or from the local library


@router.post("/ai/cover-preview")
def cover_preview(body: CoverPreviewIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Try a cover prompt: a real recording screenshot (+ the reference image) and exactly
    this prompt go to the image AI; returns the AI picture and the finished cover."""
    from PIL import Image
    import io
    from ..ai import providers as P
    from ..ai.thumbnail import compose_final
    from ..media.frames import extract_frame
    from ..models import Asset, LiveSource, MediaFile
    key = settings_store.get_secret(db, "ai_image_key") or ""
    cfg = settings_store.get(db, "ai_image")
    if not key and P.needs_key(cfg):
        raise APIError(422, "no_key", "请先保存图片接口的 API 密钥")
    q = select(MediaFile).where(MediaFile.status == "ok")
    if body.upload_id:
        q = q.where(MediaFile.session_id == body.upload_id)
    elif body.source_id:
        q = q.where(MediaFile.source_id == body.source_id)
    elif body.library:
        q = q.where(MediaFile.source_id.in_(select(LiveSource.id).where(LiveSource.platform == "upload")))
    mf = db.scalar(q.order_by(MediaFile.id.desc()).limit(1))
    if mf is None:
        raise APIError(404, "no_media", "还没有录像或素材库视频可以截图，请先录制或上传一个视频")
    src = db.get(LiveSource, mf.source_id)
    tags = "、".join(list(src.content_tags_ja or []) + list(src.content_tags_en or [])) if src else ""
    try:
        prompt = body.prompt.format(content_tags=tags or "ASMR", duration_minutes=60, title_ja="（示例标题）")
    except (KeyError, IndexError, ValueError) as e:
        raise APIError(422, "bad_prompt", f"提示词里的变量写法不对：{e}（可用 {{content_tags}} {{duration_minutes}} {{title_ja}}）")
    prev = get_settings().previews_dir
    prev.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:10]
    shot = prev / f"cover_shot_{tag}.png"
    extract_frame(mf.path, min(10 * 1_000_000, int((mf.duration_us or 0) / 2)), shot)
    ra = db.get(Asset, cfg.get("reference_asset_id")) if cfg.get("reference_asset_id") else None
    refs = [Path(ra.path)] if ra is not None and ra.deleted_at is None and Path(ra.path).exists() else []
    try:
        res = P.image_edit(cfg, key, prompt, shot, refs)
    except P.AIError as e:
        db.add(AIRequest(kind="image", provider=cfg.get("adapter", ""), model=cfg.get("model", ""),
                         prompt_version="preview", status="error", error=str(e)[:500], request_id=e.request_id))
        db.commit()
        raise APIError(400, f"ai_{e.kind}", str(e), e.retryable)
    raw = prev / f"cover_ai_{tag}.png"
    base = Image.open(io.BytesIO(res.data)).convert("RGB")
    base.save(raw)
    tcfg = settings_store.get(db, "thumbnail")
    final = prev / f"cover_final_{tag}.jpg"
    compose_final(base, "", {}, None, int(tcfg["width"]), int(tcfg["height"]), final, int(tcfg["max_bytes"]),
                  add_text=False)
    db.add(AIRequest(kind="image", provider=cfg.get("adapter", ""), model=cfg.get("model", ""),
                     prompt_version="preview", status="ok", cost_usd=float(cfg.get("cost_per_call_usd", 0)),
                     request_id=res.request_id, latency_ms=res.latency_ms, result_path=str(raw)))
    db.commit()
    url = lambda p: f"/api/v1/system/previews/{p.name}"   # noqa: E731
    return {"screenshot": url(shot), "ai_image": url(raw), "cover": url(final), "used_reference": bool(refs),
            "prompt_sent": prompt, "latency_ms": res.latency_ms}


class SwitchIn(BaseModel):
    base_url: str = Field(min_length=8, max_length=300)
    model: str = Field(min_length=1, max_length=100)
    api_key: str | None = Field(None, max_length=500)    # empty: keep the current key
    adapter: str = Field("openai_edit", pattern="^(openai_edit|openai_generate|qwen_comfy|ark_seedream)$")   # image only
    size: str = Field("1536x1024", pattern=r"^\d{3,4}x\d{3,4}$")                    # image only


@router.post("/ai/{kind}/switch")
def ai_switch(kind: str, body: SwitchIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Try a new text / image API first; only when the test succeeds is it saved
    and used.  Works with an official address, a third-party one, or a link
    generated by the relay panel."""
    from PIL import Image
    from ..ai import providers as P
    if kind not in ("text", "image"):
        raise APIError(404, "not_found", "未知接口类型")
    setting, secret = ("ai_text", "ai_text_key") if kind == "text" else ("ai_image", "ai_image_key")
    base = body.base_url.strip().rstrip("/")
    try:
        check_public_url(base, allowed_schemes=("https",), resolve=False)
    except UnsafeURL as e:
        raise APIError(422, "invalid", f"接口地址必须是 https:// 开头的公网地址（{e}）")
    key = (body.api_key or "").strip() or settings_store.get_secret(db, secret) or ""
    if not key and (kind == "text" or P.needs_key({"adapter": body.adapter})):
        raise APIError(422, "no_key", "请填写 API 密钥（中转链接已保存密钥时可随便填，例如 relay）")
    cfg = {**settings_store.get(db, setting), "base_url": base, "model": body.model.strip(), "enabled": True}
    if kind == "image":
        cfg.update({"adapter": body.adapter, "size": body.size})
    ref = None
    try:
        if kind == "text":
            res = P.capability_test_text(cfg, key)
        else:
            ref = get_settings().previews_dir / f"aitest_{uuid.uuid4().hex[:8]}.png"
            ref.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (512, 512), (180, 150, 120)).save(ref)
            res = P.capability_test_image(cfg, key, ref)
    except P.AIError as e:
        db.add(AIRequest(kind="test", provider=cfg.get("adapter") or cfg.get("provider", ""), model=cfg["model"],
                         status="error", error=str(e)[:500], request_id=e.request_id))
        db.commit()
        raise APIError(400, f"ai_{e.kind}", f"新接口测试失败，仍在使用原来的接口。原因：{e}", e.retryable)
    finally:
        if ref is not None:
            ref.unlink(missing_ok=True)
    keys = ("base_url", "model", "enabled") + (("adapter", "size") if kind == "image" else ())
    settings_store.put(db, setting, {k: cfg[k] for k in keys})
    if body.api_key and body.api_key.strip():
        settings_store.put_secret(db, secret, body.api_key.strip())
    db.add(AIRequest(kind="test", provider=cfg.get("adapter") or cfg.get("provider", ""), model=cfg["model"],
                     status="ok", request_id=res.get("request_id"), latency_ms=res.get("latency_ms"),
                     result_summary={"switched": True, "size": res.get("size")}))
    alerts.resolve_alert(db, "ai_blocked", "ai", kind)
    audit(db, u, "settings", setting, "switch", {"base_url": base, "model": cfg["model"],
                                                 "key_changed": bool(body.api_key and body.api_key.strip())})
    db.commit()
    return {"ok": True, "latency_ms": res.get("latency_ms"), "size": res.get("size"), "sample": res.get("sample")}


@router.get("/ai/requests")
def ai_requests(page: int = 1, size: int = 30, db: Session = Depends(get_db), u: User = Depends(current_user)):
    page, size = page_params(page, size)
    rows = db.scalars(select(AIRequest).order_by(AIRequest.id.desc()).offset((page - 1) * size).limit(size)).all()
    since = utcnow() - timedelta(days=1)
    spend = {k: float(v or 0) for k, v in db.execute(
        select(AIRequest.kind, func.sum(AIRequest.cost_usd)).where(AIRequest.created_at > since)
        .group_by(AIRequest.kind)).all()}
    return {"items": [{"id": r.id, "job_id": r.job_id, "kind": r.kind, "provider": r.provider, "model": r.model,
                       "prompt_version": r.prompt_version, "request_id": r.request_id, "status": r.status,
                       "cost_usd": r.cost_usd, "latency_ms": r.latency_ms, "error": r.error,
                       "created_at": ser.iso(r.created_at)} for r in rows],
            "spend_24h": spend}


# ----------------------------------------------------------------- mail ---
@router.get("/settings/mail")
def get_mail(db: Session = Depends(get_db), u: User = Depends(current_user)):
    m = settings_store.get(db, "mail")
    pwd = settings_store.get_secret(db, "smtp_password")
    return {**m, "password_set": bool(pwd), "password_masked": mask(pwd, 2)}


class MailIn(BaseModel):
    enabled: bool = False
    host: str = Field("", max_length=255)
    port: int = 465
    security: str = "ssl"
    username: str = Field("", max_length=255)
    password: str | None = Field(None, max_length=255)   # None = keep, "" = clear
    from_addr: str = Field("", max_length=255)
    from_name: str = Field("ASMR 自动生产系统", max_length=100)
    recipients: list[str] = []
    timeout_s: int = Field(20, ge=5, le=120)


@router.put("/settings/mail")
def put_mail(body: MailIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    data = body.model_dump(exclude={"password"})
    _validate("mail", data)
    settings_store.put(db, "mail", data)
    if body.password is not None:
        settings_store.put_secret(db, "smtp_password", body.password or None)
    audit(db, u, "settings", "mail", "update", data)
    db.commit()   # saving never sends mail
    return get_mail(db, u)


@router.post("/settings/mail/test")
def mail_test(db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Send a test mail now (synchronously) and record it in the outbox."""
    from ..notify.mailer import MailError, send_mail
    cfg = settings_store.get(db, "mail")
    rec = cfg.get("recipients") or []
    subject = "[ASMR系统][提示] 测试邮件"
    body = (f"这是一封测试邮件。\n\n发送时间：{utcnow().isoformat()}\n管理页面：{get_settings().public_base_url}\n\n"
            "收到即表示 SMTP 配置可用。（SMTP 服务器接受不代表一定进入收件箱，请同时检查垃圾邮件文件夹。）")
    row = NotificationOutbox(event_id=uuid.uuid4().hex, dedupe_key=f"test:{uuid.uuid4().hex[:6]}", severity="info",
                             kind="test", recipient_snapshot=rec, subject=subject, body=body, attempts=1)
    try:
        send_mail(cfg, settings_store.get_secret(db, "smtp_password"), rec, subject, body)
        row.status, row.sent_at = "sent", utcnow()
        db.add(row)
        db.commit()
        return {"ok": True, "recipients": rec}
    except MailError as e:
        row.status, row.last_error = "failed", str(e)
        db.add(row)
        db.commit()
        raise APIError(400, "smtp_failed", f"发送失败：{e}")


# -------------------------------------------------------- notifications ---
@router.get("/notifications")
def notifications(page: int = 1, size: int = 30, db: Session = Depends(get_db), u: User = Depends(current_user)):
    page, size = page_params(page, size)
    rows = db.scalars(select(NotificationOutbox).order_by(NotificationOutbox.id.desc())
                      .offset((page - 1) * size).limit(size)).all()
    return {"items": [{"id": r.id, "kind": r.kind, "severity": r.severity, "subject": r.subject, "status": r.status,
                       "attempts": r.attempts, "recipients": r.recipient_snapshot, "last_error": r.last_error,
                       "sent_at": ser.iso(r.sent_at), "created_at": ser.iso(r.created_at), "body": r.body}
                      for r in rows]}


@router.post("/notifications/{nid}/retry")
def retry_notification(nid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    r = db.get(NotificationOutbox, nid)
    if r is None:
        raise APIError(404, "not_found", "通知不存在")
    if r.status == "sent":
        raise APIError(409, "already_sent", "已发送")
    r.status, r.attempts, r.next_retry_at = "pending", 0, utcnow()
    r.recipient_snapshot = r.recipient_snapshot or settings_store.get(db, "mail").get("recipients") or []
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------- alerts ---
@router.get("/alerts")
def list_alerts(active_only: bool = True, db: Session = Depends(get_db), u: User = Depends(current_user)):
    q = select(AlertState).order_by(AlertState.last_at.desc()).limit(200)
    if active_only:
        q = q.where(AlertState.active.is_(True))
    return {"items": [{"key": a.dedupe_key, "kind": a.kind, "kind_label": alerts.KIND_LABEL.get(a.kind, a.kind),
                       "object_type": a.object_type, "object_id": a.object_id, "object_name": a.object_name,
                       "severity": a.severity, "summary": a.summary, "count": a.count, "active": a.active,
                       "acknowledged": a.acknowledged, "first_at": ser.iso(a.first_at), "last_at": ser.iso(a.last_at),
                       "resolved_at": ser.iso(a.resolved_at), "suggestion": alerts.SUGGESTION.get(a.kind, ""),
                       "detail": a.detail} for a in db.scalars(q)]}


class AckIn(BaseModel):
    key: str


@router.post("/alerts/ack")
def ack_alert(body: AckIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    a = db.get(AlertState, body.key)
    if a is None:
        raise APIError(404, "not_found", "告警不存在")
    a.acknowledged = True
    audit(db, u, "alert", body.key, "ack")
    db.commit()
    return {"ok": True}


@router.post("/alerts/resolve")
def resolve_alert(body: AckIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    a = db.get(AlertState, body.key)
    if a is None:
        raise APIError(404, "not_found", "告警不存在")
    alerts.resolve_alert(db, a.kind, a.object_type, a.object_id, note="已由管理员标记为解决")
    audit(db, u, "alert", body.key, "resolve")
    db.commit()
    return {"ok": True}


# registered last so specific /settings/... routes win
@router.put("/settings/{key}")
def put_setting(key: str, value: dict, db: Session = Depends(get_db), u: User = Depends(current_user)):
    if key not in EDITABLE:
        raise APIError(404, "not_found", "未知设置项")
    _validate(key, value)
    if key == "shorts" and (value.get("title_prompt") or "").strip() == settings_store.LEGACY_SHORTS_TITLE_PROMPT:
        value["title_prompt"] = ""          # the old built-in prompt: follow the title prompt instead
    settings_store.put(db, key, value)
    nulls ={k: None for k, v in value.items() if v is None}
    if nulls:                      # the deep merge ignores None: clear those fields explicitly
        settings_store.replace(db, key, nulls)
    audit(db, u, "settings", key, "update", value)
    db.commit()
    return {"key": key, "value": settings_store.get(db, key)}
