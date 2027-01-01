"""Built-in Douyin web live resolver.

Uses the public web endpoint that live.douyin.com itself calls.  Douyin
changes these endpoints from time to time; when that happens switch the
source to the ``command`` adapter and point it at a resolver script you
maintain (see docs/recorder-adapter.md).  Nothing here bypasses access
control: the account cookie you provide is sent as-is.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlencode, urlparse

import httpx

from ..security import UnsafeURL, check_public_url
from .base import AdapterError, LiveStatus, RecorderAdapter, RoomInfo

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")
ALLOWED_HOSTS = ("douyin.com", "iesdouyin.com", "amemv.com")
QUALITY_ORDER = ["ORIGIN", "FULL_HD1", "HD1", "SD1", "SD2"]
_WEB_RID = re.compile(r"live\.douyin\.com/(\d{3,})")
_REFLOW = re.compile(r"/reflow/(\d{6,})")


def _headers(cookie: str | None) -> dict:
    h = {"User-Agent": UA, "Referer": "https://live.douyin.com/", "Accept-Language": "zh-CN,zh;q=0.9"}
    if cookie:
        h["Cookie"] = cookie
    return h


class DouyinWebAdapter(RecorderAdapter):
    name = "douyin_web"
    platform = "douyin"

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=float(self.config.get("timeout_s", 15)), follow_redirects=False,
                            proxy=self.config.get("proxy") or None)

    # ---------------------------------------------------------- resolve ---
    def resolve_room(self, url_or_id: str, cookie: str | None) -> RoomInfo:
        s = url_or_id.strip()
        if s.isdigit():
            web_rid = s
        else:
            m = re.search(r"https?://\S+", s)        # tolerate pasted share text
            if not m:
                raise AdapterError("not_found", "请输入直播间链接或数字房间号")
            url = m.group(0).rstrip("，。,.")
            try:
                check_public_url(url, allowed_schemes=("https", "http"), allowed_hosts=ALLOWED_HOSTS, resolve=False)
            except UnsafeURL as e:         # also where links of unknown sites end up
                raise AdapterError("not_found", "不认识这个链接。支持抖音、哔哩哔哩和虎牙的直播间链接，"
                                                "也可以选好平台后直接填房间号") from e
            try:
                web_rid = self._web_rid_from_url(url, cookie)
            except httpx.HTTPError as e:
                raise AdapterError("network", f"打开链接失败: {type(e).__name__}") from e
        st = self.get_live_status(web_rid, cookie)
        return RoomInfo(room_id=web_rid, display_name=st.anchor, url=f"https://live.douyin.com/{web_rid}")

    def _web_rid_from_url(self, url: str, cookie: str | None) -> str:
        m = _WEB_RID.search(url)
        if m:
            return m.group(1)
        with self._client() as c:
            loc = url
            for _ in range(5):
                r = c.get(loc, headers=_headers(cookie))
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                    loc = r.headers["location"]
                    m = _WEB_RID.search(loc)
                    if m:
                        return m.group(1)
                    m2 = _REFLOW.search(urlparse(loc).path)
                    if m2:
                        return self._web_rid_from_room_id(c, m2.group(1), cookie)
                    continue
                break
            m = _WEB_RID.search(r.text) if r.status_code == 200 else None
            if m:
                return m.group(1)
        raise AdapterError("not_found", "无法从链接解析直播间号，请改用 live.douyin.com/数字 形式的链接")

    def _web_rid_from_room_id(self, c: httpx.Client, room_id: str, cookie: str | None) -> str:
        q = urlencode({"type_id": 0, "live_id": 1, "room_id": room_id, "sec_user_id": "",
                       "version_code": "99.99.99", "app_id": 1128})
        r = c.get(f"https://webcast.amemv.com/webcast/room/reflow/info/?{q}", headers=_headers(cookie))
        try:
            return str(r.json()["data"]["room"]["owner"]["web_rid"])
        except Exception as e:
            raise AdapterError("parse", "无法把分享链接转换为直播间号") from e

    # ----------------------------------------------------------- status ---
    def get_live_status(self, room_id: str, cookie: str | None) -> LiveStatus:
        params = {
            "aid": "6383", "app_name": "douyin_web", "live_id": "1", "device_platform": "web",
            "language": "zh-CN", "enter_from": "web_live", "cookie_enabled": "true",
            "screen_width": "1920", "screen_height": "1080", "browser_language": "zh-CN",
            "browser_platform": "Win32", "browser_name": "Chrome", "browser_version": "124.0.0.0",
            "web_rid": room_id,
        }
        url = "https://live.douyin.com/webcast/room/web/enter/?" + urlencode(params)
        try:
            with self._client() as c:
                r = c.get(url, headers=_headers(cookie))
        except httpx.HTTPError as e:
            raise AdapterError("network", f"请求失败: {type(e).__name__}") from e
        if r.status_code in (401, 403):
            raise AdapterError("auth", f"HTTP {r.status_code}，Cookie 可能失效")
        if r.status_code != 200:
            raise AdapterError("network", f"HTTP {r.status_code}")
        if not r.text.strip():
            # an empty body is what Douyin returns when the request lacks valid cookies/signature
            raise AdapterError("auth", "接口返回空内容，通常需要有效 Cookie")
        try:
            body = r.json()
        except json.JSONDecodeError as e:
            raise AdapterError("parse", "响应不是 JSON") from e
        return self.parse_enter(body)

    @staticmethod
    def parse_enter(body: dict) -> LiveStatus:
        status_code = body.get("status_code")
        if status_code not in (0, None):
            msg = str((body.get("data") or {}).get("prompts") or body.get("status_msg") or status_code)
            kind = "auth" if any(k in msg for k in ("登录", "login", "验证")) else "parse"
            raise AdapterError(kind, f"接口错误: {msg[:120]}")
        data = body.get("data") or {}
        rooms = data.get("data") or []
        anchor = ((data.get("user") or {}).get("nickname")) or ""
        if not rooms:
            # room not live: data.room_status == 2 means ended
            return LiveStatus(is_live=False, anchor=anchor, raw_status=str(data.get("room_status")))
        room = rooms[0]
        anchor = anchor or ((room.get("owner") or {}).get("nickname") or "")
        live = int(room.get("status", 0)) == 2
        st = LiveStatus(is_live=live, live_key=str(room.get("id_str") or ""), title=room.get("title") or "",
                        anchor=anchor, raw_status=str(room.get("status")))
        if not live:
            return st
        su = room.get("stream_url") or {}
        url, quality = None, ""
        # origin quality hides inside live_core_sdk_data
        try:
            sd = json.loads(su["live_core_sdk_data"]["pull_data"]["stream_data"])
            origin = sd["data"]["origin"]["main"]
            url, quality = origin.get("flv") or origin.get("hls"), "ORIGIN"
        except Exception:
            pass
        if not url:
            flv = su.get("flv_pull_url") or {}
            for q in QUALITY_ORDER:
                if flv.get(q):
                    url, quality = flv[q], q
                    break
        if not url:
            hls = su.get("hls_pull_url_map") or {}
            for q in QUALITY_ORDER:
                if hls.get(q):
                    url, quality = hls[q], q
                    break
        if not url:
            raise AdapterError("parse", "直播中但未找到拉流地址")
        st.stream_url = url
        st.quality = quality
        st.stream_headers = {"User-Agent": UA, "Referer": "https://live.douyin.com/"}
        return st
