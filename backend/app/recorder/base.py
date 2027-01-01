"""Recorder adapter interface (plan section 1, "录制引擎采用适配器").

resolve_room / get_live_status are adapter-specific; start_record /
stop_record / list_closed_segments are implemented once in
``recorder.process`` on top of FFmpeg's segment muxer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


class AdapterError(RuntimeError):
    """kind: auth | network | not_found | parse | config"""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


@dataclass
class RoomInfo:
    room_id: str                 # stable identifier (Douyin web_rid, Bilibili / Huya room number)
    display_name: str = ""
    url: str = ""
    candidates: list[dict] = field(default_factory=list)   # when ambiguous


@dataclass
class LiveStatus:
    is_live: bool
    live_key: str = ""           # identifies one broadcast (Douyin room id_str)
    title: str = ""
    anchor: str = ""
    stream_url: str | None = None
    stream_headers: dict = field(default_factory=dict)
    quality: str = ""
    width: int | None = None
    height: int | None = None
    raw_status: str = ""

    def public(self) -> dict:
        """Without the stream URL (it carries signed tokens)."""
        return {"is_live": self.is_live, "live_key": self.live_key, "title": self.title,
                "anchor": self.anchor, "quality": self.quality, "raw_status": self.raw_status}


class RecorderAdapter:
    name = "base"
    platform: str | None = None      # None: works for any platform (external script)

    def __init__(self, config: dict | None = None):
        self.config = config or {}

    def resolve_room(self, url_or_id: str, cookie: str | None) -> RoomInfo:  # pragma: no cover
        raise NotImplementedError

    def get_live_status(self, room_id: str, cookie: str | None) -> LiveStatus:  # pragma: no cover
        raise NotImplementedError


PLATFORM_HOSTS = {"douyin": ("douyin.com", "iesdouyin.com", "amemv.com"),
                  "bilibili": ("bilibili.com", "b23.tv"),
                  "huya": ("huya.com", "hy.fan")}      # hy.fan: short links shared from the app
BUILTIN = {"douyin": "douyin_web", "bilibili": "bilibili_web", "huya": "huya_web"}
PLATFORM_LABEL = {"douyin": "抖音", "bilibili": "哔哩哔哩", "huya": "虎牙"}


def detect_platform(text: str) -> str | None:
    """Platform of a pasted link (or share text); None for a bare room number or an unknown site."""
    for host in re.findall(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", (text or "").lower()):
        for platform, hosts in PLATFORM_HOSTS.items():
            if any(host == h or host.endswith("." + h) for h in hosts):
                return platform
    return None


def platform_for(adapter: str, url: str) -> str:
    """Built-in resolvers belong to one platform; for an external script the link decides."""
    return next((p for p, a in BUILTIN.items() if a == adapter), None) or detect_platform(url) or "douyin"


def get_adapter(name: str, config: dict | None = None) -> RecorderAdapter:
    from .bilibili import BilibiliWebAdapter
    from .command import CommandAdapter
    from .douyin import DouyinWebAdapter
    from .huya import HuyaWebAdapter
    adapters = {a.name: a for a in (DouyinWebAdapter, BilibiliWebAdapter, HuyaWebAdapter, CommandAdapter)}
    if name not in adapters:
        raise AdapterError("config", f"unknown adapter {name}")
    return adapters[name](config)
