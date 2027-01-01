"""Built-in Huya live resolver.

Room endpoint and URL signing are ported from streamget
(https://github.com/ihmily/streamget), used under the MIT License:

    Copyright (c) 2025 Hmily

    Permission is hereby granted, free of charge, to any person obtaining a copy of this software
    and associated documentation files (the "Software"), to deal in the Software without
    restriction, including without limitation the rights to use, copy, modify, merge, publish,
    distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the
    Software is furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all copies or
    substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING
    BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
    NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM,
    DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import random
import re
import time
from urllib.parse import parse_qs

import httpx

from .base import AdapterError, LiveStatus, RecorderAdapter, RoomInfo
from .douyin import UA
from .web import follow_to_room, get_json

HOSTS = ("huya.com", "hy.fan")
CDN_ORDER = ("TX", "HS", "AL")
HEADERS = {"User-Agent": UA, "Referer": "https://www.huya.com/"}
_ROOM = re.compile(r"huya\.com/(\d+)(?:[/?#]|$)")
_PAGE_ROOM = re.compile(r"""["']?(?:lP|p)rofileRoom["']?\s*[:=]\s*["']?(\d{2,})""")


def sign(anti_code: str, stream_name: str, now: float | None = None) -> str:
    """Query string for a stream URL.  The one the endpoint returns is answered with 403.  ``wsTime``
    (valid for about a day) is kept so that FFmpeg can reconnect to the same URL."""
    try:
        q = {k: v[0] for k, v in parse_qs(anti_code).items()}
        prefix = base64.b64decode(q["fm"]).decode().split("_")[0]
        ctype, fs, ws_time = q["ctype"], q["fs"], q["wsTime"]
    except (KeyError, ValueError, binascii.Error) as e:
        raise AdapterError("parse", "虎牙拉流签名格式已变化") from e
    t = q.get("t", "100")
    ms = int((now or time.time()) * 1000)
    uid = random.randint(1400000000000, 1400009999999)
    seq = uid + ms
    inner = hashlib.md5(f"{seq}|{ctype}|{t}".encode()).hexdigest()
    secret = hashlib.md5(f"{prefix}_{uid}_{stream_name}_{inner}_{ws_time}".encode()).hexdigest()
    return (f"wsSecret={secret}&wsTime={ws_time}&seqid={seq}&ctype={ctype}&ver=1&fs={fs}&u={uid}&t={t}"
            f"&sv=2403051612&sdk_sid={ms}&codec=264")


class HuyaWebAdapter(RecorderAdapter):
    name = "huya_web"
    platform = "huya"

    def _client(self, cookie: str | None) -> httpx.Client:
        h = {**HEADERS, "Accept-Language": "zh-CN,zh;q=0.9"}
        if cookie:
            h["Cookie"] = cookie
        return httpx.Client(timeout=float(self.config.get("timeout_s", 15)), follow_redirects=False,
                            headers=h, proxy=self.config.get("proxy") or None)

    @staticmethod
    def _room(c: httpx.Client, room_id: str) -> dict:
        body = get_json(c, "https://mp.huya.com/cache.php",
                        {"m": "Live", "do": "profileRoom", "roomid": room_id, "showSecret": 1})
        data = body.get("data")
        if body.get("status") != 200 or not isinstance(data, dict):
            msg = str(body.get("message") or body.get("status"))[:120]
            raise AdapterError("not_found" if "不存在" in msg else "parse", f"虎牙：{msg}")
        return data

    def resolve_room(self, url_or_id: str, cookie: str | None) -> RoomInfo:
        with self._client(None) as c:
            rid = follow_to_room(c, url_or_id, HOSTS, _ROOM,
                                 "无法从链接解析直播间号，请使用 www.huya.com/数字 形式的链接", _PAGE_ROOM)
            info = self._room(c, rid).get("profileInfo") or {}
        return RoomInfo(room_id=rid, display_name=info.get("nick") or "", url=f"https://www.huya.com/{rid}")

    def get_live_status(self, room_id: str, cookie: str | None) -> LiveStatus:
        with self._client(cookie) as c:
            st, streams = self.parse_room(self._room(c, room_id))
        if st.is_live:
            st.stream_url = self._pick(streams)
            st.stream_headers = dict(HEADERS)
        return st

    @staticmethod
    def parse_room(data: dict) -> tuple[LiveStatus, list[dict]]:
        live = data.get("liveData") or {}
        state = str(data.get("realLiveStatus") or "")      # ON | OFF (a replay is not ON either)
        st = LiveStatus(is_live=state == "ON", title=live.get("introduction") or "", raw_status=state,
                        anchor=(data.get("profileInfo") or {}).get("nick") or "")
        if not st.is_live:
            return st, []
        st.live_key = str(live.get("liveId") or live.get("startTime") or "")
        st.quality = f"原画 {live['bitRate']}k" if live.get("bitRate") else "原画"
        streams = [s for s in (data.get("stream") or {}).get("baseSteamInfoList") or []
                   if s.get("sFlvUrl") and s.get("sStreamName") and s.get("sFlvAntiCode")]
        if not streams:
            raise AdapterError("parse", "直播中但未找到拉流地址")
        rank = {n: i for i, n in enumerate(CDN_ORDER)}
        streams.sort(key=lambda s: rank.get(s.get("sCdnType"), len(rank)))
        return st, streams

    @staticmethod
    def _url(s: dict) -> str:
        base = s["sFlvUrl"].replace("http://", "https://", 1)
        return f"{base}/{s['sStreamName']}.flv?{sign(s['sFlvAntiCode'], s['sStreamName'])}"

    def _pick(self, streams: list[dict]) -> str:
        """First CDN that answers: single ones refuse a stream (403) now and then."""
        with httpx.Client(timeout=6, follow_redirects=True, headers=HEADERS,
                          proxy=self.config.get("proxy") or None) as c:
            for s in streams[:4]:
                try:
                    with c.stream("GET", self._url(s)) as r:
                        if r.status_code == 200:
                            return self._url(s)
                except httpx.HTTPError:
                    continue
        return self._url(streams[0])       # let FFmpeg report the reason
