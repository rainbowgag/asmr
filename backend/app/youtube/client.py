"""YouTube Data API v3 over plain HTTPS (no SDK) so every recoverable step
(session URL, confirmed byte offset) can be persisted by the caller."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode

import httpx

from ..security import redact

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube"]
# device ("TVs and Limited Input devices") clients: no redirect URI, no authorised domain.
# The device flow only allows the "youtube" scope, which covers uploads, thumbnails and
# privacy changes.
DEVICE_CODE_URL = "https://oauth2.googleapis.com/device/code"
DEVICE_SCOPES = ["https://www.googleapis.com/auth/youtube"]
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class YouTubeError(RuntimeError):
    """kind: auth | quota | rate_limit | server | bad_request | not_found | upload_limit | network"""

    def __init__(self, kind: str, message: str, retryable: bool, status: int | None = None, reason: str = ""):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable
        self.status = status
        self.reason = reason


def classify(r: httpx.Response) -> YouTubeError:
    reason, msg = "", r.text[:300]
    try:
        err = r.json().get("error", {})
        if isinstance(err, dict):
            msg = err.get("message", msg)
            errs = err.get("errors") or [{}]
            reason = errs[0].get("reason", "") or err.get("status", "")
        else:  # token endpoint style {"error": "invalid_grant"}
            reason = str(err)
            msg = r.json().get("error_description", msg)
    except Exception:
        pass
    msg = redact(msg)
    s = r.status_code
    if s == 401 or reason in ("invalid_grant", "unauthorized_client", "authError"):
        return YouTubeError("auth", f"授权失效: {msg}", False, s, reason)
    if reason in ("quotaExceeded", "dailyLimitExceeded"):
        return YouTubeError("quota", f"API 配额耗尽: {msg}", True, s, reason)
    if reason == "uploadLimitExceeded":
        return YouTubeError("upload_limit", f"频道上传次数达到上限: {msg}", True, s, reason)
    if s == 403 and reason in ("rateLimitExceeded", "userRateLimitExceeded"):
        return YouTubeError("rate_limit", msg, True, s, reason)
    if s == 403:
        return YouTubeError("auth", f"权限不足: {msg}", False, s, reason)
    if s == 404:
        return YouTubeError("not_found", msg, False, s, reason)
    if s == 429:
        return YouTubeError("rate_limit", msg, True, s, reason)
    if 500 <= s < 600:
        return YouTubeError("server", f"HTTP {s}: {msg}", True, s, reason)
    return YouTubeError("bad_request", f"HTTP {s}: {msg}", False, s, reason)


# ------------------------------------------------------------------ OAuth ---
def auth_url(client_id: str, redirect_uri: str, state: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent select_account",
        "include_granted_scopes": "true", "state": state,
    })


@dataclass
class Tokens:
    access_token: str
    refresh_token: str | None
    expires_at: float
    scope: str = ""
    client: str = "web"        # which OAuth client issued it: "web" | "device" (refresh needs the same one)

    def to_json(self) -> str:
        return json.dumps(self.__dict__)

    @classmethod
    def from_json(cls, s: str) -> "Tokens":
        d = json.loads(s)
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


class DevicePending(Exception):
    """The user has not finished on google.com/device yet; poll again after ``interval`` seconds."""

    def __init__(self, interval: int):
        super().__init__("authorization_pending")
        self.interval = interval


def device_start(client_id: str) -> dict:
    """Ask Google for a device code.  Returns device_code (keep on the server), user_code and
    verification_url (show to the user), expires_in and interval (seconds)."""
    try:
        with httpx.Client(timeout=30) as c:
            r = c.post(DEVICE_CODE_URL, data={"client_id": client_id, "scope": " ".join(DEVICE_SCOPES)})
    except httpx.HTTPError as e:
        raise YouTubeError("network", f"连接 Google 失败: {type(e).__name__}", True) from e
    if r.status_code != 200:
        e = classify(r)
        if e.reason in ("invalid_client", "unauthorized_client", "invalid_scope", "restricted_client"):
            raise YouTubeError("config", "Google 拒绝了这个客户端：请确认创建的是“电视和受限输入设备”类型的客户端，"
                                         f"并且项目已启用 YouTube Data API v3（{e.reason}）", False, r.status_code, e.reason)
        raise e
    j = r.json()
    return {"device_code": j["device_code"], "user_code": j["user_code"],
            "verification_url": j.get("verification_url") or j.get("verification_uri") or "https://www.google.com/device",
            "expires_in": int(j.get("expires_in", 1800)), "interval": int(j.get("interval", 5))}


def device_poll(client_id: str, client_secret: str, device_code: str, interval: int = 5) -> Tokens:
    """One poll of the token endpoint.  Raises DevicePending while the user is not done,
    YouTubeError("denied") / ("expired") when the flow is over."""
    try:
        with httpx.Client(timeout=30) as c:
            r = c.post(TOKEN_URL, data={"client_id": client_id, "client_secret": client_secret,
                                        "device_code": device_code, "grant_type": DEVICE_GRANT})
    except httpx.HTTPError as e:
        raise DevicePending(interval) from e      # transient: just try again
    if r.status_code == 200:
        j = r.json()
        return Tokens(j["access_token"], j.get("refresh_token"), time.time() + int(j.get("expires_in", 3600)) - 60,
                      j.get("scope", ""), client="device")
    try:
        err = r.json().get("error", "")
    except Exception:
        err = ""
    if err == "authorization_pending":
        raise DevicePending(interval)
    if err == "slow_down":
        raise DevicePending(interval + 5)
    if err == "access_denied":
        raise YouTubeError("denied", "你在 Google 页面上拒绝了授权", False, r.status_code, err)
    if err == "expired_token":
        raise YouTubeError("expired", "授权码已过期，请重新开始", False, r.status_code, err)
    raise classify(r)


def exchange_code(client_id: str, client_secret: str, redirect_uri: str, code: str) -> Tokens:
    with httpx.Client(timeout=30) as c:
        r = c.post(TOKEN_URL, data={"code": code, "client_id": client_id, "client_secret": client_secret,
                                    "redirect_uri": redirect_uri, "grant_type": "authorization_code"})
    if r.status_code != 200:
        raise classify(r)
    j = r.json()
    return Tokens(j["access_token"], j.get("refresh_token"), time.time() + int(j.get("expires_in", 3600)) - 60,
                  j.get("scope", ""))


def refresh(client_id: str, client_secret: str, tok: Tokens) -> Tokens:
    if not tok.refresh_token:
        raise YouTubeError("auth", "没有 refresh token，需要重新授权", False)
    try:
        with httpx.Client(timeout=30) as c:
            r = c.post(TOKEN_URL, data={"client_id": client_id, "client_secret": client_secret,
                                        "refresh_token": tok.refresh_token, "grant_type": "refresh_token"})
    except httpx.HTTPError as e:
        raise YouTubeError("network", f"刷新令牌时网络错误: {type(e).__name__}", True) from e
    if r.status_code != 200:
        e = classify(r)
        if r.status_code == 400:
            e = YouTubeError("auth", "refresh token 已失效，需要重新授权", False, 400, e.reason)
        raise e
    j = r.json()
    return Tokens(j["access_token"], j.get("refresh_token") or tok.refresh_token,
                  time.time() + int(j.get("expires_in", 3600)) - 60, j.get("scope", tok.scope), client=tok.client)


class Client:
    """Thin API wrapper.  ``token_getter`` returns a valid access token."""

    def __init__(self, token_getter: Callable[[], str], timeout: float = 60):
        self._tok = token_getter
        self.timeout = timeout

    def _h(self, extra: dict | None = None) -> dict:
        h = {"Authorization": f"Bearer {self._tok()}"}
        if extra:
            h.update(extra)
        return h

    def _req(self, method: str, url: str, **kw) -> httpx.Response:
        try:
            with httpx.Client(timeout=self.timeout) as c:
                r = c.request(method, url, headers=self._h(kw.pop("headers", None)), **kw)
        except httpx.HTTPError as e:
            raise YouTubeError("network", f"网络错误: {type(e).__name__}", True) from e
        if r.status_code >= 400:
            raise classify(r)
        return r

    # ---- reads ----
    def my_channels(self) -> list[dict]:
        r = self._req("GET", f"{API}/channels", params={"part": "snippet,status", "mine": "true"})
        return [{"id": i["id"], "title": i["snippet"]["title"],
                 "longUploadsStatus": i.get("status", {}).get("longUploadsStatus")}
                for i in r.json().get("items", [])]

    def video_status(self, video_id: str) -> dict | None:
        r = self._req("GET", f"{API}/videos", params={"part": "status,processingDetails,snippet", "id": video_id})
        items = r.json().get("items", [])
        return items[0] if items else None

    # ---- resumable upload ----
    def create_upload_session(self, metadata: dict, size: int, mime: str = "video/mp4") -> str:
        r = self._req("POST", f"{UPLOAD}/videos",
                      params={"uploadType": "resumable", "part": "snippet,status"},
                      headers={"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": mime,
                               "Content-Type": "application/json; charset=UTF-8"},
                      content=json.dumps(metadata).encode())
        loc = r.headers.get("location")
        if not loc:
            raise YouTubeError("server", "未返回上传会话地址", True)
        return loc

    def query_offset(self, session_url: str, size: int) -> tuple[int, dict | None]:
        """Return (bytes confirmed, video resource if already complete)."""
        try:
            with httpx.Client(timeout=self.timeout) as c:
                r = c.put(session_url, headers=self._h({"Content-Range": f"bytes */{size}", "Content-Length": "0"}))
        except httpx.HTTPError as e:
            raise YouTubeError("network", f"查询上传进度失败: {type(e).__name__}", True) from e
        if r.status_code in (200, 201):
            return size, r.json()
        if r.status_code == 308:
            rng = r.headers.get("range")
            return (int(rng.split("-")[1]) + 1 if rng else 0), None
        if r.status_code in (404, 410):
            raise YouTubeError("not_found", "上传会话已过期", False, r.status_code)
        raise classify(r)

    def upload_chunks(self, session_url: str, path: Path, size: int, start: int, chunk: int,
                      on_offset: Callable[[int], None], cancel_check: Callable[[], bool] | None = None) -> dict:
        """Upload from ``start``; call ``on_offset`` after every confirmed chunk."""
        off = start
        with open(path, "rb") as f:
            while off < size:
                if cancel_check and cancel_check():
                    raise YouTubeError("network", "cancelled", True)
                f.seek(off)
                data = f.read(chunk)
                end = off + len(data) - 1
                try:
                    with httpx.Client(timeout=httpx.Timeout(300, connect=30)) as c:
                        r = c.put(session_url, content=data,
                                  headers=self._h({"Content-Length": str(len(data)),
                                                   "Content-Range": f"bytes {off}-{end}/{size}"}))
                except httpx.HTTPError as e:
                    raise YouTubeError("network", f"上传中断: {type(e).__name__}", True) from e
                if r.status_code in (200, 201):
                    on_offset(size)
                    return r.json()
                if r.status_code == 308:
                    rng = r.headers.get("range")
                    off = int(rng.split("-")[1]) + 1 if rng else 0
                    on_offset(off)
                    continue
                if r.status_code in (404, 410):
                    raise YouTubeError("not_found", "上传会话已过期", False, r.status_code)
                raise classify(r)
        # all bytes sent but no final response: ask the server
        got, video = self.query_offset(session_url, size)
        if video:
            return video
        raise YouTubeError("server", f"上传未完成 (已确认 {got}/{size})", True)

    # ---- after upload ----
    def set_thumbnail(self, video_id: str, jpeg: Path) -> dict:
        r = self._req("POST", f"{UPLOAD}/thumbnails/set", params={"videoId": video_id, "uploadType": "media"},
                      headers={"Content-Type": "image/jpeg"}, content=jpeg.read_bytes())
        return r.json()

    def update_status(self, video_id: str, privacy: str, publish_at: datetime | None,
                      made_for_kids: bool = False) -> dict:
        status: dict = {"privacyStatus": privacy, "selfDeclaredMadeForKids": made_for_kids}
        if publish_at is not None:
            status["privacyStatus"] = "private"
            status["publishAt"] = publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        r = self._req("PUT", f"{API}/videos", params={"part": "status"},
                      headers={"Content-Type": "application/json"},
                      content=json.dumps({"id": video_id, "status": status}).encode())
        return r.json()


def build_metadata(title: str, description: str, tags: list[str], category_id: str, language: str,
                   made_for_kids: bool) -> dict:
    clean_tags, total = [], 0
    for t in tags:
        t = t.replace("<", "").replace(">", "").strip()
        if not t or t in clean_tags:
            continue
        cost = len(t) + (2 if " " in t else 0) + 1
        if total + cost > 480:
            break
        clean_tags.append(t)
        total += cost
    return {
        "snippet": {"title": title, "description": description[:4900].replace("<", "＜").replace(">", "＞"),
                    "tags": clean_tags, "categoryId": category_id,
                    "defaultLanguage": language, "defaultAudioLanguage": language},
        "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": made_for_kids,
                   "embeddable": True},
    }


def next_publish_slot(now_local: datetime, slots: list[str], taken_local_days: dict[str, int],
                      daily_limit: int) -> datetime:
    """First slot time >= now+15min on a day with fewer than ``daily_limit`` items.

    ``now_local`` must be timezone-aware in the channel timezone;
    ``taken_local_days`` maps 'YYYY-MM-DD' -> count already scheduled/published.
    """
    slots = sorted(slots or ["20:00"])
    earliest = now_local + timedelta(minutes=15)
    for day in range(0, 400):
        d = (now_local + timedelta(days=day)).date()
        if taken_local_days.get(d.isoformat(), 0) >= daily_limit:
            continue
        for s in slots:
            hh, mm = (int(x) for x in s.split(":"))
            cand = datetime(d.year, d.month, d.day, hh, mm, tzinfo=now_local.tzinfo)
            if cand >= earliest:
                return cand
    raise ValueError("no publish slot available")
