from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .. import settings_store
from ..db import get_db, utcnow
from ..models import LoginAttempt, User, WebSession
from ..security import hash_password, password_problems, token_hash, verify_password
from .deps import COOKIE, APIError, audit, client_ip, create_session, current_session, current_user, users_exist

router = APIRouter(prefix="/api/v1", tags=["auth"])


class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.\-]+$")
    password: str = Field(min_length=1, max_length=256)


@router.get("/setup/status")
def setup_status(db: Session = Depends(get_db)):
    return {"needs_admin": not users_exist(db), "setup_completed": bool(settings_store.get(db, "setup_completed"))}


@router.post("/setup/admin")
def setup_admin(body: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    # Only possible while no administrator exists (first start).  Serialised by an advisory lock.
    from sqlalchemy import text
    db.execute(text("SELECT pg_advisory_xact_lock(424242)"))
    if users_exist(db):
        raise APIError(409, "already_setup", "管理员已存在")
    probs = password_problems(body.password)
    if probs:
        raise APIError(422, "weak_password", "密码强度不足：" + "；".join(probs))
    u = User(username=body.username, password_hash=hash_password(body.password))
    db.add(u)
    db.flush()
    ws = create_session(db, u, response, client_ip(request))
    audit(db, u, "user", u.id, "create_admin")
    db.commit()
    return {"username": u.username, "csrf_token": ws.csrf_token}


@router.post("/auth/login")
def login(body: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    ip = client_ip(request)
    since = utcnow() - timedelta(minutes=15)
    fails = db.scalar(select(func.count(LoginAttempt.id)).where(LoginAttempt.ip == ip, LoginAttempt.ok.is_(False),
                                                                 LoginAttempt.at > since)) or 0
    if fails >= 10:
        raise APIError(429, "rate_limited", "登录失败次数过多，请 15 分钟后再试")
    u = db.scalar(select(User).where(User.username == body.username))
    ok = u is not None and verify_password(body.password, u.password_hash)
    db.add(LoginAttempt(ip=ip, ok=ok))
    if not ok:
        db.commit()
        raise APIError(401, "bad_credentials", "用户名或密码错误")
    u.last_login_at = utcnow()
    ws = create_session(db, u, response, ip)
    audit(db, u, "user", u.id, "login", {"ip": ip})
    db.commit()
    return {"username": u.username, "csrf_token": ws.csrf_token}


@router.post("/auth/logout")
def logout(request: Request, response: Response, ws: WebSession = Depends(current_session),
           db: Session = Depends(get_db)):
    db.execute(delete(WebSession).where(WebSession.token_hash == ws.token_hash))
    db.commit()
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
def me(ws: WebSession = Depends(current_session), u: User = Depends(current_user)):
    return {"username": u.username, "csrf_token": ws.csrf_token}


@router.get("/auth/forward")
def forward_auth(u: User = Depends(current_user)):
    """Caddy forward_auth for /browser/: 200 only with a valid panel session."""
    return {"ok": True}


class PasswordChange(BaseModel):
    old_password: str
    new_password: str


@router.post("/auth/password")
def change_password(body: PasswordChange, ws: WebSession = Depends(current_session), u: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    if not verify_password(body.old_password, u.password_hash):
        raise APIError(400, "bad_credentials", "原密码不正确")
    probs = password_problems(body.new_password)
    if probs:
        raise APIError(422, "weak_password", "密码强度不足：" + "；".join(probs))
    u = db.get(User, u.id)
    u.password_hash = hash_password(body.new_password)
    # log out every other session
    db.execute(delete(WebSession).where(WebSession.user_id == u.id, WebSession.token_hash != ws.token_hash))
    audit(db, u, "user", u.id, "change_password")
    db.commit()
    return {"ok": True}
