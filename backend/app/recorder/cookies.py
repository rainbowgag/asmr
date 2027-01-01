"""Which cookie to record with, and graceful degradation.

Order tried for a source:
  1. the source's own pasted cookie (manual override), if any
  2. the shared Douyin login (scan-to-login), if the source uses it
  3. an anonymous ``ttwid`` cookie obtained automatically

Other platforms (Bilibili, Huya) use 1 and then no cookie at all; Douyin cookies are never sent
to them.

An auth failure on the login cookie marks the login invalid, alerts once and
falls through to anonymous recording, so a public room keeps recording at a
possibly lower quality instead of stopping.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import httpx
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import DouyinAccount, LiveSource
from ..notify import alerts
from ..security import decrypt, encrypt, redact
from .base import AdapterError, LiveStatus, RecorderAdapter
from .douyin import UA

log = logging.getLogger(__name__)
ACCOUNT_ID = 1

# ------------------------------------------------------------- parsing ---


def parse_cookie(header: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (header or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            if k:
                out[k] = v.strip()
    return out


def normalize_cookie(raw: str) -> str:
    """Accept 'Cookie: a=b; c=d', newline separated pairs, or a JSON export."""
    s = (raw or "").strip()
    if s.lower().startswith("cookie:"):
        s = s[7:].strip()
    if s.startswith("["):   # JSON array from a cookie-export extension
        import json
        try:
            items = json.loads(s)
            return "; ".join(f"{c['name']}={c['value']}" for c in items if c.get("name"))
        except (ValueError, KeyError, TypeError):
            pass
    pairs = parse_cookie(s.replace("\n", ";"))
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def is_logged_in_cookie(header: str) -> bool:
    c = parse_cookie(header)
    return bool(c.get("sessionid") or c.get("sessionid_ss"))


def login_expiry(header: str) -> datetime | None:
    """Douyin's ``sid_guard`` is 'sessionid|issued_ts|max_age|expires string'."""
    c = parse_cookie(header)
    g = c.get("sid_guard")
    if not g:
        return None
    parts = unquote(g).split("|")
    try:
        issued, max_age = int(parts[1]), int(parts[2])
        return datetime.fromtimestamp(issued + max_age, tz=timezone.utc)
    except (IndexError, ValueError):
        return None


# ----------------------------------------------------------- anonymous ---
_anon_lock = threading.Lock()
_anon: dict = {"cookie": None, "at": 0.0}


def fetch_anonymous_cookie(timeout: float = 10.0) -> str:
    """A visitor ``ttwid`` (no account involved)."""
    with httpx.Client(timeout=timeout, follow_redirects=False, headers={"User-Agent": UA}) as c:
        try:
            r = c.get("https://live.douyin.com/")
            t = r.cookies.get("ttwid")
            if t:
                return f"ttwid={t}"
        except httpx.HTTPError:
            pass
        r = c.post("https://ttwid.bytedance.com/ttwid/union/register/", json={
            "region": "cn", "aid": 1768, "needFid": False, "service": "www.ixigua.com",
            "migrate_info": {"ticket": "", "source": "node"}, "cbUrlProtocol": "https", "union": True})
        t = r.cookies.get("ttwid")
        if not t:
            raise AdapterError("network", "无法获取匿名 ttwid")
        return f"ttwid={t}"


def anonymous_cookie(force: bool = False) -> str | None:
    with _anon_lock:
        if not force and _anon["cookie"] and time.time() - _anon["at"] < 6 * 3600:
            return _anon["cookie"]
        try:
            _anon["cookie"] = fetch_anonymous_cookie()
            _anon["at"] = time.time()
        except Exception as e:  # noqa: BLE001
            log.warning("anonymous cookie: %s", e)
            return _anon["cookie"]   # stale is better than none
        return _anon["cookie"]


# ------------------------------------------------------------- account ---
def get_account(db: Session) -> DouyinAccount:
    acc = db.get(DouyinAccount, ACCOUNT_ID)
    if acc is None:
        acc = DouyinAccount(id=ACCOUNT_ID, status="unset")
        db.add(acc)
        db.flush()
    return acc


def save_login(db: Session, cookie: str, source: str, nickname: str = "") -> DouyinAccount:
    cookie = normalize_cookie(cookie)
    if not is_logged_in_cookie(cookie):
        raise ValueError("Cookie 中没有 sessionid，看起来不是已登录状态")
    acc = get_account(db)
    acc.cookie_enc = encrypt(cookie)
    acc.status = "ok"
    acc.source = source
    acc.expires_at = login_expiry(cookie)
    acc.logged_in_at = utcnow()
    acc.last_ok_at = utcnow()
    acc.last_check_at = None          # verify the new login on the next hourly pass
    acc.last_error = None
    if nickname:
        acc.nickname = nickname[:250]
    acc.updated_at = utcnow()
    alerts.resolve_alert(db, "douyin_login", "account", ACCOUNT_ID, note="已重新登录抖音")
    alerts.resolve_alert(db, "douyin_login_expiring", "account", ACCOUNT_ID)
    return acc


def mark_invalid(db: Session, reason: str) -> None:
    acc = get_account(db)
    if acc.status == "invalid":
        return
    acc.status = "invalid"
    acc.last_error = redact(reason)[:500]
    acc.updated_at = utcnow()
    alerts.raise_alert(db, "douyin_login", "account", ACCOUNT_ID, f"抖音登录已失效：{reason}", severity="warning",
                       object_name=acc.nickname or "抖音登录账号",
                       detail={"action": "公开直播间已自动改用匿名身份继续录制（画质可能降低）", "paused": False})


# --------------------------------------------------------------- chain ---
def candidates(db: Session, src: LiveSource) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    if src.cookie_enc:
        out.append(("source", decrypt(src.cookie_enc)))
    if src.platform != "douyin":
        return [*out, ("anonymous", "")]      # "": a plain visitor, nothing to fetch
    if src.use_account:
        acc = db.get(DouyinAccount, ACCOUNT_ID)
        if acc and acc.cookie_enc and acc.status != "invalid":
            out.append(("account", decrypt(acc.cookie_enc)))
    out.append(("anonymous", None))   # resolved lazily
    return out


MODE_LABEL = {"source": "直播源 Cookie", "account": "抖音登录", "anonymous": "匿名"}


def status_with_fallback(db_factory, src_id: int, adapter: RecorderAdapter, room_id: str,
                         cands: list[tuple[str, str | None]]) -> tuple[LiveStatus, str]:
    """Try each cookie in turn.  Returns (status, mode).  Raises the last
    AdapterError if every candidate failed.  ``db_factory`` is a context
    manager yielding a session (used to record login failures)."""
    last: AdapterError | None = None
    for mode, cookie in cands:
        fetch_visitor = mode == "anonymous" and cookie is None
        if fetch_visitor:
            cookie = anonymous_cookie()
        try:
            st = adapter.get_live_status(room_id, cookie)
            if mode == "account":
                with db_factory() as db:
                    acc = get_account(db)
                    acc.last_ok_at = utcnow()
            return st, mode
        except AdapterError as e:
            last = e
            if e.kind != "auth":
                raise          # network etc.: not a cookie problem, don't fall through
            if mode == "account":
                with db_factory() as db:
                    mark_invalid(db, str(e))
            elif mode == "source":
                with db_factory() as db:
                    s = db.get(LiveSource, src_id)
                    if s is not None:
                        s.cookie_status = "invalid"
            elif fetch_visitor:
                anonymous_cookie(force=True)
            log.info("source %s: cookie mode %s rejected (%s); trying next", src_id, mode, e)
    assert last is not None
    raise last


# --------------------------------------------------------- daily check ---
def check_login(cookie: str, timeout: float = 15.0) -> tuple[str, str, str]:
    """('ok'|'invalid'|'unknown', nickname, message).  Never alerts by itself."""
    h = {"User-Agent": UA, "Referer": "https://www.douyin.com/", "Cookie": cookie}
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as c:
            r = c.get("https://www.douyin.com/passport/web/account/info/", headers=h)
    except httpx.HTTPError as e:
        return "unknown", "", f"网络错误：{type(e).__name__}"
    try:
        j = r.json()
    except ValueError:
        return "unknown", "", f"HTTP {r.status_code}（非 JSON）"
    data = j.get("data") or {}
    if isinstance(data, dict) and (data.get("user_id") or data.get("user_id_str") or data.get("screen_name")):
        return "ok", str(data.get("screen_name") or data.get("name") or ""), ""
    msg = str(j.get("message") or "")
    code = data.get("error_code") if isinstance(data, dict) else None
    desc = str(data.get("description") or "") if isinstance(data, dict) else ""
    if msg == "error" and (code in (1, 4, 6, 7, 1001, 2046) or "登录" in desc or "login" in desc.lower()):
        return "invalid", "", desc or f"error_code {code}"
    return "unknown", "", (desc or msg or f"HTTP {r.status_code}")[:200]


def daily_check(db: Session) -> dict:
    """Validity + expiry check for the shared login (called by the scheduler)."""
    acc = db.get(DouyinAccount, ACCOUNT_ID)
    if acc is None or not acc.cookie_enc:
        return {"status": "unset"}
    now = utcnow()
    acc.last_check_at = now
    if acc.expires_at and acc.expires_at <= now:
        mark_invalid(db, "登录已到期")
        return {"status": "invalid"}
    state, nick, msg = check_login(decrypt(acc.cookie_enc))
    if state == "ok":
        acc.status, acc.last_ok_at, acc.last_error = "ok", now, None
        if nick:
            acc.nickname = nick[:250]
        alerts.resolve_alert(db, "douyin_login", "account", ACCOUNT_ID, note="抖音登录有效")
    elif state == "invalid":
        mark_invalid(db, msg or "登录状态检测失败")
    else:
        if acc.status != "invalid":
            acc.status = "unknown" if acc.status == "unset" else acc.status
        acc.last_error = f"无法确认：{msg}"
    if acc.expires_at and acc.status != "invalid":
        days = (acc.expires_at - now).total_seconds() / 86400
        if days <= 3:
            alerts.raise_alert(db, "douyin_login_expiring", "account", ACCOUNT_ID,
                               f"抖音登录将在 {max(0, days):.1f} 天后到期", severity="warning",
                               object_name=acc.nickname or "抖音登录账号",
                               detail={"action": "到期后自动改用匿名录制；建议提前扫码重新登录"})
    return {"status": acc.status, "nickname": acc.nickname}
