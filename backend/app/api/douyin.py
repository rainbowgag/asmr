"""Shared Douyin login: scan-to-login remote browser, manual cookie, status."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..db import get_db, session_scope, utcnow
from ..recorder import cookies, login_browser
from ..security import decrypt
from . import serializers as ser
from .deps import APIError, audit, current_session, current_user

router = APIRouter(prefix="/api/v1/douyin", tags=["douyin"])


def account_json(db: Session) -> dict:
    acc = cookies.get_account(db)
    db.commit()
    days = None
    if acc.expires_at:
        days = round((acc.expires_at - utcnow()).total_seconds() / 86400, 1)
    keys = []
    if acc.cookie_enc:
        keys = sorted(cookies.parse_cookie(decrypt(acc.cookie_enc)).keys())
    return {"status": acc.status, "nickname": acc.nickname, "source": acc.source,
            "expires_at": ser.iso(acc.expires_at), "days_left": days, "logged_in_at": ser.iso(acc.logged_in_at),
            "last_check_at": ser.iso(acc.last_check_at), "last_ok_at": ser.iso(acc.last_ok_at),
            "last_error": acc.last_error, "cookie_keys": keys[:40], "has_cookie": bool(acc.cookie_enc)}


@router.get("/account")
def get_account(db: Session = Depends(get_db), u=Depends(current_user)):
    return account_json(db)


class CookieIn(BaseModel):
    cookie: str = Field(min_length=10, max_length=20000)


@router.put("/account/cookie")
def set_cookie(body: CookieIn, db: Session = Depends(get_db), u=Depends(current_user)):
    """Fallback: paste a cookie copied from a logged-in browser."""
    try:
        cookies.save_login(db, body.cookie, "manual")
    except ValueError as e:
        raise APIError(422, "not_logged_in", str(e))
    audit(db, u, "douyin_account", cookies.ACCOUNT_ID, "set_cookie_manual")
    db.commit()
    return account_json(db)


@router.post("/account/check")
def check_now(db: Session = Depends(get_db), u=Depends(current_user)):
    acc = cookies.get_account(db)
    if not acc.cookie_enc:
        raise APIError(409, "no_login", "还没有登录")
    acc.last_check_at = None
    cookies.daily_check(db)
    db.commit()
    return account_json(db)


@router.delete("/account")
def clear(db: Session = Depends(get_db), u=Depends(current_user)):
    acc = cookies.get_account(db)
    acc.cookie_enc, acc.status, acc.expires_at, acc.nickname, acc.last_error = None, "unset", None, "", None
    audit(db, u, "douyin_account", cookies.ACCOUNT_ID, "clear")
    db.commit()
    return account_json(db)


# ------------------------------------------------------ remote browser ---
def _save(header: str, nickname: str) -> None:
    with session_scope() as db:
        acc = cookies.save_login(db, header, "qr", nickname)
        if not nickname:
            state, nick, _ = cookies.check_login(header, timeout=8)
            if nick:
                acc.nickname = nick[:250]
            if state == "ok":
                acc.last_check_at = utcnow()


def _session() -> login_browser.LoginSession:
    s = login_browser.current()
    if s is None:
        raise APIError(404, "no_session", "没有正在进行的登录")
    return s


@router.post("/login/start")
async def login_start(ws=Depends(current_session)):
    import os
    s = login_browser.start(_save, allow_local=os.environ.get("DOUYIN_LOGIN_ALLOW_LOCAL") == "1")  # dev only
    for _ in range(60):          # wait until the first page is up (or failed)
        if s.state != "starting":
            break
        await asyncio.sleep(0.5)
    return s.info()


@router.get("/login")
def login_info(ws=Depends(current_session)):
    s = login_browser.current()
    return s.info() if s else {"state": "none"}


@router.get("/login/screen")
async def login_screen(ws=Depends(current_session)):
    s = _session()
    if s.state != "running":
        raise APIError(409, "not_running", s.message or "登录浏览器未运行")
    try:
        img = await asyncio.to_thread(s.screenshot)
    except Exception as e:  # noqa: BLE001
        raise APIError(409, "browser", str(e))
    return Response(content=img, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class InputIn(BaseModel):
    kind: str = Field(pattern="^(click|type|key|scroll|drag|reload)$")
    x: float | None = None
    y: float | None = None
    x2: float | None = None
    y2: float | None = None
    text: str | None = Field(None, max_length=200)
    key: str | None = Field(None, max_length=20)
    dy: float | None = None


@router.post("/login/input")
async def login_input(body: InputIn, ws=Depends(current_session)):
    s = _session()
    args: dict = {}
    if body.kind == "click":
        args = {"x": body.x, "y": body.y}
    elif body.kind == "drag":
        args = {"x1": body.x, "y1": body.y, "x2": body.x2, "y2": body.y2}
    elif body.kind == "type":
        args = {"text": body.text or ""}
    elif body.kind == "key":
        args = {"key": body.key or ""}
    elif body.kind == "scroll":
        args = {"dy": body.dy or 0}
    for k, v in args.items():
        if v is None:
            raise APIError(422, "invalid", f"缺少参数 {k}")
    try:
        await asyncio.to_thread(s.call, body.kind, 45 if body.kind == "reload" else 20, **args)
    except Exception as e:  # noqa: BLE001
        raise APIError(409, "browser", str(e))
    return s.info()


@router.post("/login/stop")
async def login_stop(ws=Depends(current_session)):
    s = login_browser.current()
    if s:
        await asyncio.to_thread(s.stop)
        return s.info()
    return {"state": "none"}
