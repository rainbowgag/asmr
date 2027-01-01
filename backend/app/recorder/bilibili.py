"""Built-in Bilibili live resolver (public web endpoints).

Endpoint choice follows streamget (https://github.com/ihmily/streamget, MIT, (c) 2025 Hmily).
Anonymous visitors get at most 超清 (720p); a logged-in cookie (SESSDATA) unlocks 原画.
"""
from __future__ import annotations

import random
import re

import httpx

from .base import AdapterError, LiveStatus, RecorderAdapter, RoomInfo
from .douyin import UA
from .web import follow_to_room, get_json

API = "https://api.live.bilibili.com"
HOSTS = ("bilibili.com", "b23.tv")
QN_LABEL = {30000: "杜比", 20000: "4K", 10000: "原画", 400: "蓝光", 250: "超清", 150: "高清", 80: "流畅"}
_ROOM = re.compile(r"live\.bilibili\.com/(?:h5/|blanc/|blackboard/live/)?(\d+)")


class BilibiliWebAdapter(RecorderAdapter):
    name = "bilibili_web"
    platform = "bilibili"

    def _client(self, cookie: str | None) -> httpx.Client:
        h = {"User-Agent": UA, "Referer": "https://live.bilibili.com/", "Accept-Language": "zh-CN,zh;q=0.9"}
        if cookie:
            h["Cookie"] = cookie
        return httpx.Client(timeout=float(self.config.get("timeout_s", 15)), follow_redirects=False,
                            headers=h, proxy=self.config.get("proxy") or None)

    @staticmethod
    def _data(body: dict, what: str) -> dict:
        code = body.get("code")
        if code != 0:
            msg = str(body.get("message") or body.get("msg") or code)[:120]
            if code in (1, 60004, 19002000) or "未找到" in msg or "不存在" in msg:
                raise AdapterError("not_found", f"B站：{msg}")
            if code in (-352, -412):       # risk control on this server's address, not a cookie problem
                raise AdapterError("network", f"B站暂时限制了本服务器的访问（{code}），稍后自动重试")
            raise AdapterError("parse", f"B站{what}接口错误：{msg}")
        return body.get("data") or {}

    def _room(self, c: httpx.Client, room_id: str) -> dict:
        return self._data(get_json(c, f"{API}/room/v1/Room/get_info", {"room_id": room_id}), "房间")

    def _anchor(self, c: httpx.Client, uid) -> str:
        try:
            body = get_json(c, f"{API}/live_user/v1/Master/info", {"uid": uid})
            return str(self._data(body, "主播")["info"]["uname"])
        except (AdapterError, KeyError, TypeError):
            return ""                      # only a display name

    def resolve_room(self, url_or_id: str, cookie: str | None) -> RoomInfo:
        with self._client(None) as c:
            rid = follow_to_room(c, url_or_id, HOSTS, _ROOM,
                                 "无法从链接解析直播间号，请使用 live.bilibili.com/数字 形式的链接")
            room = self._room(c, rid)
            rid = str(room.get("room_id") or rid)          # short number -> real room number
            return RoomInfo(room_id=rid, display_name=self._anchor(c, room.get("uid")),
                            url=f"https://live.bilibili.com/{rid}")

    def get_live_status(self, room_id: str, cookie: str | None) -> LiveStatus:
        with self._client(cookie) as c:
            room = self._room(c, room_id)
            status = room.get("live_status")               # 0 offline, 1 live, 2 replaying old videos
            st = LiveStatus(is_live=status == 1, title=room.get("title") or "",
                            anchor=self._anchor(c, room.get("uid")), raw_status=str(status))
            if not st.is_live:
                return st
            st.live_key = f"{room_id}-{room.get('live_time') or ''}"
            body = get_json(c, f"{API}/xlive/web-room/v2/index/getRoomPlayInfo",
                            {"room_id": room_id, "protocol": "0,1", "format": "0,1,2", "codec": "0", "qn": 10000,
                             "platform": "web", "ptype": 8})
            urls, qn, best = self.parse_play(self._data(body, "拉流"))
            if cookie and qn < min(best, 10000) and self._logged_out(c):
                # recording would silently drop to the visitor quality: report it, then go on anonymously
                raise AdapterError("auth", "B站 Cookie 已失效")
            with self._client(None) as plain:              # the CDN gets no cookie
                st.stream_url = self._pick(plain, urls)
            st.quality = QN_LABEL.get(qn, str(qn))
            st.stream_headers = {"User-Agent": UA, "Referer": "https://live.bilibili.com/"}
            return st

    @staticmethod
    def _logged_out(c: httpx.Client) -> bool:
        try:
            return get_json(c, "https://api.bilibili.com/x/web-interface/nav", {}).get("code") == -101
        except AdapterError:
            return False

    @staticmethod
    def parse_play(data: dict) -> tuple[list[tuple[str, str]], int, int]:
        """([(format, url)] in the order to try, quality number, best quality number of the room).
        H.264 only; the nodes of a format are shuffled so that a retry can reach another one."""
        order, found = ("flv", "fmp4", "ts"), []
        try:
            for s in data["playurl_info"]["playurl"]["stream"]:
                for f in s["format"]:
                    for k in f["codec"]:
                        if k["codec_name"] == "avc" and k.get("url_info") and f["format_name"] in order:
                            found.append((-int(k["current_qn"]), order.index(f["format_name"]), k))
        except (KeyError, TypeError) as e:
            raise AdapterError("parse", "直播中但未找到拉流地址") from e
        if not found:
            raise AdapterError("parse", "直播中但未找到拉流地址")
        found.sort(key=lambda x: x[:2])
        urls = []
        for _, fmt, k in found:
            nodes = [n["host"] + k["base_url"] + n.get("extra", "") for n in k["url_info"]]
            urls += [(order[fmt], u) for u in random.sample(nodes, len(nodes))]
        qn = -found[0][0]
        return urls, qn, max([qn, *found[0][2].get("accept_qn", [])])

    @staticmethod
    def _pick(c: httpx.Client, urls: list[tuple[str, str]]) -> str:
        """First stream that answers and has a picture: some nodes serve an audio-only FLV
        (bit 0 of the flags in its header is clear) while HLS of the same room is complete."""
        for fmt, url in urls:
            try:
                with c.stream("GET", url, timeout=6) as r:
                    head = next(r.iter_bytes(), b"") if r.status_code == 200 else b""
            except httpx.HTTPError:
                continue
            if head and (fmt != "flv" or (head[:3] == b"FLV" and len(head) > 4 and head[4] & 1)):
                return url
        return next((u for fmt, u in urls if fmt != "flv"), urls[0][1])     # let FFmpeg report the reason
