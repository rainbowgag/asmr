from __future__ import annotations

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..db import get_db, utcnow
from ..jobs import states as S
from ..models import Channel, Job, LiveSource, OAuthState, User
from ..notify import alerts
from ..security import decrypt, encrypt, new_token
from ..youtube import client as Y
from ..youtube import creds
from . import public
from . import serializers as ser
from .deps import APIError, audit, current_session, current_user

router = APIRouter(prefix="/api/v1", tags=["channels"])


def _origin(url: str) -> str:
    from urllib.parse import urlparse
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


@router.get("/channels")
def list_channels(db: Session = Depends(get_db), u: User = Depends(current_user)):
    s = get_settings()
    yt = settings_store.get(db, "youtube")
    return {"items": [ser.channel(c) for c in db.scalars(select(Channel).order_by(Channel.id))],
            "oauth": {"client_id_set": bool(yt.get("client_id")),
                      "client_secret_set": bool(settings_store.get_secret(db, "google_client_secret")),
                      "device_client_id_set": bool(yt.get("device_client_id")),
                      "device_client_secret_set": bool(settings_store.get_secret(db, "google_device_client_secret")),
                      "redirect_uri": s.oauth_redirect_uri,
                      "javascript_origin": _origin(s.oauth_redirect_uri)},
            "brand": {**public.brand(db), "settings": settings_store.get(db, "brand")}}


class OAuthClientIn(BaseModel):
    client_id: str = Field(min_length=10, max_length=255)
    client_secret: str | None = Field(None, max_length=255)

    @field_validator("client_id")
    @classmethod
    def _cid(cls, v):
        if not v.strip().endswith(".apps.googleusercontent.com"):
            raise ValueError("Client ID 应以 .apps.googleusercontent.com 结尾")
        return v.strip()


@router.put("/channels/oauth-client")
def set_oauth_client(body: OAuthClientIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    creds.put(db, creds.WEB, body.client_id, body.client_secret)
    audit(db, u, "settings", "youtube", "set_oauth_client", {"client_id": body.client_id})
    db.commit()
    return {"ok": True}


@router.put("/channels/device-client")
def set_device_client(body: OAuthClientIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """The "TVs and Limited Input devices" client used for device-code authorisation."""
    creds.put(db, creds.DEVICE, body.client_id, body.client_secret)
    audit(db, u, "settings", "youtube", "set_device_client", {"client_id": body.client_id})
    db.commit()
    return {"ok": True}


def _bind_channels(db: Session, tok: "Y.Tokens", user_id: int, channel_pk: int | None) -> tuple[str, list[int]]:
    """Store the tokens on every channel of the Google account.  Returns (result, channel ids);
    result: ok | no_channel | no_refresh.  Raises YouTubeError when the channel list fails."""
    chans = Y.Client(lambda: tok.access_token).my_channels()
    if not chans:
        return "no_channel", []
    if not tok.refresh_token:
        return "no_refresh", []
    bound = []
    for c in chans:
        ch = db.scalar(select(Channel).where(Channel.yt_channel_id == c["id"]))
        if ch is None and channel_pk:
            pre = db.get(Channel, channel_pk)
            if pre is not None and pre.yt_channel_id in (None, c["id"]):
                ch = pre
        if ch is None:
            ch = Channel(yt_channel_id=c["id"], title=c["title"], confirmed=False)
            db.add(ch)
        ch.yt_channel_id, ch.title = c["id"], c["title"]
        ch.tokens_enc = encrypt(tok.to_json())
        ch.auth_status = "ok"
        ch.last_error = None
        db.flush()
        alerts.resolve_alert(db, "youtube_auth", "channel", ch.id, note="频道已重新授权")
        # jobs that were waiting for re-authorisation continue automatically
        db.execute(update(Job).where(Job.channel_id == ch.id, Job.hold == S.BLOCKED,
                                     Job.error_code.in_(["youtube_auth", "oauth_config"]))
                   .values(hold=None, attempt=0, next_run_at=utcnow(), error_code=None, error_message=None))
        bound.append(ch.id)
    audit(db, db.get(User, user_id), "channel", ",".join(map(str, bound)), "oauth_bind", {"client": tok.client})
    return "ok", bound


# --------------------------------------------------- device-code authorisation ---
DEVICE = "youtube_device"


class DeviceStartIn(BaseModel):
    channel_pk: int | None = None


@router.post("/oauth/youtube/device/start")
def device_start(body: DeviceStartIn, db: Session = Depends(get_db), ws=Depends(current_session)):
    """Get a code for google.com/device.  The device code itself stays on the server."""
    cid, secret = creds.get(db, creds.DEVICE)
    if not cid or not secret:
        raise APIError(422, "oauth_config", "请先填写“电视和受限输入设备”客户端的 ID 和密钥")
    try:
        d = Y.device_start(cid)
    except Y.YouTubeError as e:
        raise APIError(400, f"youtube_{e.kind}", str(e))
    flow = new_token(24)
    db.add(OAuthState(state=flow, user_id=ws.user_id, channel_pk=body.channel_pk, purpose=DEVICE,
                      payload_enc=encrypt(d["device_code"])))
    db.commit()
    return {"flow_id": flow, "user_code": d["user_code"], "verification_url": d["verification_url"],
            "expires_in": d["expires_in"], "interval": d["interval"]}


class DevicePollIn(BaseModel):
    flow_id: str = Field(min_length=8, max_length=64)
    interval: int = Field(5, ge=1, le=60)


@router.post("/oauth/youtube/device/poll")
def device_poll(body: DevicePollIn, db: Session = Depends(get_db), ws=Depends(current_session)):
    """One check whether the user finished on google.com/device.
    status: pending | ok (ids) | denied | expired | no_channel | no_refresh | error (message)."""
    st = db.get(OAuthState, body.flow_id)
    if st is None or st.purpose != DEVICE or st.user_id != ws.user_id:
        return {"status": "expired"}
    if (utcnow() - st.created_at).total_seconds() > 1800:
        db.delete(st)
        db.commit()
        return {"status": "expired"}
    cid, secret = creds.get(db, creds.DEVICE)
    try:
        tok = Y.device_poll(cid or "", secret or "", decrypt(st.payload_enc), body.interval)
    except Y.DevicePending as p:
        return {"status": "pending", "interval": p.interval}
    except Y.YouTubeError as e:
        if e.kind in ("denied", "expired"):
            db.delete(st)
            db.commit()
            return {"status": e.kind}
        return {"status": "error", "message": str(e)}
    user_id, channel_pk = st.user_id, st.channel_pk
    db.delete(st)
    try:
        result, ids = _bind_channels(db, tok, user_id, channel_pk)
    except Y.YouTubeError as e:
        db.commit()
        return {"status": "error", "message": str(e)}
    db.commit()
    return {"status": result, "ids": ids}


def _new_auth_url(db: Session, user_id: int, channel_pk: int | None) -> str:
    yt = settings_store.get(db, "youtube")
    if not creds.configured(db, creds.WEB):
        raise APIError(422, "oauth_config", "请先填写 Google OAuth 客户端 ID 和密钥")
    state = new_token(24)
    db.add(OAuthState(state=state, user_id=user_id, channel_pk=channel_pk))
    db.commit()
    return Y.auth_url(yt["client_id"], get_settings().oauth_redirect_uri, state)


@router.get("/oauth/youtube/start")
def oauth_start(request: Request, channel_pk: int | None = None, db: Session = Depends(get_db),
                ws=Depends(current_session)):
    return RedirectResponse(_new_auth_url(db, ws.user_id, channel_pk), status_code=302)


@router.get("/oauth/youtube/callback")
def oauth_callback(request: Request, state: str = "", code: str = "", error: str = "",
                   db: Session = Depends(get_db)):
    base = get_settings().public_base_url
    st = db.get(OAuthState, state) if state else None
    if st is None or (utcnow() - st.created_at).total_seconds() > 1800:
        return RedirectResponse(f"{base}/#/channels?oauth=bad_state", status_code=302)
    db.delete(st)
    db.commit()
    if error or not code:
        return RedirectResponse(f"{base}/#/channels?oauth=denied", status_code=302)
    cid, secret = creds.get(db, creds.WEB)
    try:
        tok = Y.exchange_code(cid or "", secret or "", get_settings().oauth_redirect_uri, code)
        result, bound = _bind_channels(db, tok, st.user_id, st.channel_pk)
    except Y.YouTubeError as e:
        return RedirectResponse(f"{base}/#/channels?oauth=error&msg={re.sub(r'[^A-Za-z0-9_ ]', '', str(e))[:80]}",
                                status_code=302)
    if result != "ok":
        return RedirectResponse(f"{base}/#/channels?oauth={result}", status_code=302)
    db.commit()
    return RedirectResponse(f"{base}/#/channels?oauth=ok&ids={','.join(map(str, bound))}", status_code=302)


class ChannelIn(BaseModel):
    publish_mode: str = Field("private", pattern="^(public|scheduled|private)$")
    publish_slots: list[str] = ["20:00"]
    daily_limit: int = Field(1, ge=1, le=20)
    timezone: str = "Asia/Shanghai"
    category_id: str = Field("22", pattern=r"^\d{1,3}$")
    description_template: str = Field("", max_length=4000)
    default_tags: list[str] = []
    notify_emails: list[str] = []
    enabled: bool = True

    @field_validator("publish_slots")
    @classmethod
    def _slots(cls, v):
        out = []
        for s in v:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s.strip()):
                raise ValueError(f"时间格式应为 HH:MM：{s}")
            out.append(s.strip())
        return sorted(set(out)) or ["20:00"]

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v):
        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError:
            raise ValueError("未知时区")
        return v

    @field_validator("notify_emails")
    @classmethod
    def _emails(cls, v):
        for e in v:
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e):
                raise ValueError(f"邮箱格式不正确：{e}")
        return v[:10]


@router.put("/channels/{cid}")
def update_channel(cid: int, body: ChannelIn, db: Session = Depends(get_db), u: User = Depends(current_user)):
    ch = db.get(Channel, cid)
    if ch is None:
        raise APIError(404, "not_found", "频道不存在")
    for k, v in body.model_dump().items():
        setattr(ch, k, v)
    audit(db, u, "channel", cid, "update", body.model_dump())
    db.commit()
    return ser.channel(ch)


@router.post("/channels/{cid}/confirm")
def confirm_channel(cid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    ch = db.get(Channel, cid)
    if ch is None:
        raise APIError(404, "not_found", "频道不存在")
    ch.confirmed = True
    audit(db, u, "channel", cid, "confirm", {"yt_channel_id": ch.yt_channel_id, "title": ch.title})
    db.commit()
    return ser.channel(ch)


@router.post("/channels/{cid}/test")
def test_channel(cid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    """Refresh the token and read the channel back (no upload, ~1 quota unit)."""
    ch = db.get(Channel, cid)
    if ch is None or not ch.tokens_enc:
        raise APIError(404, "not_found", "频道未授权")
    old = Y.Tokens.from_json(decrypt(ch.tokens_enc))
    cid, secret = creds.get(db, old.client)
    if not cid or not secret:
        raise APIError(422, "oauth_config", "这个频道授权时用的 Google OAuth 客户端没有配置（或已删除）")
    try:
        tok = Y.refresh(cid, secret, old)
        ch.tokens_enc = encrypt(tok.to_json())
        chans = Y.Client(lambda: tok.access_token).my_channels()
    except Y.YouTubeError as e:
        if e.kind == "auth":
            ch.auth_status = "AUTH_REQUIRED"
            db.commit()
        raise APIError(400, f"youtube_{e.kind}", str(e))
    ch.auth_status = "ok"
    db.commit()
    match = next((c for c in chans if c["id"] == ch.yt_channel_id), None)
    return {"ok": match is not None, "channels": chans, "long_uploads": (match or {}).get("longUploadsStatus")}


@router.delete("/channels/{cid}")
def delete_channel(cid: int, db: Session = Depends(get_db), u: User = Depends(current_user)):
    ch = db.get(Channel, cid)
    if ch is None:
        raise APIError(404, "not_found", "频道不存在")
    if db.scalar(select(Job.id).where(Job.channel_id == cid).limit(1)):
        ch.enabled = False
        ch.tokens_enc = None
        ch.auth_status = "unauthorized"
        db.execute(update(LiveSource).where(LiveSource.channel_id == cid).values(channel_id=None))
        audit(db, u, "channel", cid, "unbind")
        db.commit()
        return {"ok": True, "archived": True}
    db.execute(update(LiveSource).where(LiveSource.channel_id == cid).values(channel_id=None))
    db.delete(ch)
    audit(db, u, "channel", cid, "delete")
    db.commit()
    return {"ok": True}
