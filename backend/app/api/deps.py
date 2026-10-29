"""Auth, CSRF, error shape, idempotency and audit helpers for the REST API."""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db, utcnow
from ..models import AuditEvent, IdempotencyKey, User, WebSession
from ..security import redact, token_hash

COOKIE = "asmr_session"
SESSION_TTL = timedelta(days=7)


class APIError(HTTPException):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False):
        super().__init__(status_code=status, detail=message)
        self.code = code
        self.message = message
        self.retryable = retryable


def error_body(request: Request, code: str, message: str, retryable: bool = False) -> dict:
    return {"code": code, "message": redact(message), "retryable": retryable,
            "request_id": getattr(request.state, "request_id", "")}


async def api_error_handler(request: Request, exc: APIError):
    return JSONResponse(error_body(request, exc.code, exc.message, exc.retryable), status_code=exc.status_code)


async def http_error_handler(request: Request, exc: HTTPException):
    code = {401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "method_not_allowed",
            413: "too_large", 422: "invalid", 429: "rate_limited"}.get(exc.status_code, "error")
    return JSONResponse(error_body(request, code, str(exc.detail)), status_code=exc.status_code)


async def validation_error_handler(request: Request, exc):
    errs = []
    for e in exc.errors()[:10]:
        loc = ".".join(str(x) for x in e.get("loc", []) if x != "body")
        errs.append(f"{loc}: {e.get('msg')}")
    return JSONResponse(error_body(request, "invalid", "；".join(errs) or "参数不正确"), status_code=422)


async def unhandled_error_handler(request: Request, exc: Exception):
    import logging
    logging.getLogger("api").exception("unhandled error %s", getattr(request.state, "request_id", ""))
    return JSONResponse(error_body(request, "internal", "服务器内部错误，请查看日志", True), status_code=500)


# ------------------------------------------------------------- sessions ---
def create_session(db: Session, user: User, response: Response, ip: str) -> WebSession:
    from ..security import new_token
    raw = new_token()
    ws = WebSession(token_hash=token_hash(raw), user_id=user.id, csrf_token=new_token(24),
                    expires_at=utcnow() + SESSION_TTL, ip=ip)
    db.add(ws)
    response.set_cookie(COOKIE, raw, max_age=int(SESSION_TTL.total_seconds()), httponly=True,
                        secure=get_settings().cookie_secure, samesite="lax", path="/")
    return ws


def current_session(request: Request, db: Session = Depends(get_db)) -> WebSession:
    raw = request.cookies.get(COOKIE)
    if not raw:
        raise APIError(401, "unauthorized", "请先登录")
    ws = db.get(WebSession, token_hash(raw))
    if ws is None or ws.expires_at < utcnow():
        raise APIError(401, "unauthorized", "登录已过期，请重新登录")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sent = request.headers.get("x-csrf-token", "")
        import hmac
        if not hmac.compare_digest(sent, ws.csrf_token):
            raise APIError(403, "csrf", "CSRF 校验失败，请刷新页面后重试")
    # sliding expiry
    if ws.expires_at - utcnow() < SESSION_TTL / 2:
        ws.expires_at = utcnow() + SESSION_TTL
        db.commit()
    request.state.user_id = ws.user_id
    return ws


def current_user(ws: WebSession = Depends(current_session), db: Session = Depends(get_db)) -> User:
    u = db.get(User, ws.user_id)
    if u is None:
        raise APIError(401, "unauthorized", "用户不存在")
    return u


# ---------------------------------------------------------- idempotency ---
def idem_lookup(db: Session, request: Request, endpoint: str) -> JSONResponse | None:
    key = request.headers.get("idempotency-key")
    if not key:
        return None
    row = db.get(IdempotencyKey, f"{endpoint}:{key}"[:128])
    if row is None:
        return None
    return JSONResponse(row.response, status_code=row.status_code, headers={"Idempotent-Replay": "true"})


def idem_store(db: Session, request: Request, endpoint: str, status: int, body: Any) -> None:
    key = request.headers.get("idempotency-key")
    if not key:
        return
    db.merge(IdempotencyKey(key=f"{endpoint}:{key}"[:128], endpoint=endpoint, status_code=status,
                            response=json.loads(json.dumps(body, default=str))))
    db.commit()


# ---------------------------------------------------------------- audit ---
def audit(db: Session, user: User | None, object_type: str, object_id, action: str, diff: dict | None = None):
    clean = {}
    for k, v in (diff or {}).items():
        if any(s in k.lower() for s in ("key", "secret", "password", "cookie", "token")):
            clean[k] = "***"
        else:
            clean[k] = v
    db.add(AuditEvent(actor=user.username if user else "system", object_type=object_type, object_id=str(object_id),
                      action=action, diff=json.loads(json.dumps(clean, default=str, ensure_ascii=False))))


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "")[:64]


def request_id() -> str:
    return uuid.uuid4().hex[:12]


def page_params(page: int = 1, size: int = 20) -> tuple[int, int]:
    page = max(1, page)
    size = max(1, min(100, size))
    return page, size


def users_exist(db: Session) -> bool:
    return db.scalar(select(User.id).limit(1)) is not None
