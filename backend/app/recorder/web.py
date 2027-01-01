"""Small HTTP helpers shared by the Bilibili and Huya adapters."""
from __future__ import annotations

import json
import re
from urllib.parse import urljoin

import httpx

from ..security import UnsafeURL, check_public_url
from .base import AdapterError


def request(c: httpx.Client, url: str, params: dict | None = None) -> httpx.Response:
    try:
        return c.get(url, params=params)
    except httpx.HTTPError as e:
        raise AdapterError("network", f"请求失败: {type(e).__name__}") from e


def get_json(c: httpx.Client, url: str, params: dict) -> dict:
    r = request(c, url, params)
    if r.status_code != 200:
        raise AdapterError("network", f"HTTP {r.status_code}")
    try:
        body = r.json()
    except json.JSONDecodeError as e:
        raise AdapterError("parse", "响应不是 JSON") from e
    if not isinstance(body, dict):
        raise AdapterError("parse", "响应格式不正确")
    return body


def follow_to_room(c: httpx.Client, text: str, hosts: tuple[str, ...], pattern: re.Pattern, hint: str,
                   page_pattern: re.Pattern | None = None) -> str:
    """Room number from a number, a link or pasted share text.  Redirects are followed by hand so
    that every hop stays on the platform's own hosts."""
    s = text.strip()
    if s.isdigit():
        return s
    m = re.search(r"https?://[^\s，。]+", s)
    if not m:
        m = re.search(r"(?:[\w-]+\.)+(?:com|tv|fan)/[^\s，。]+", s)      # pasted without https://
        if not m:
            raise AdapterError("not_found", "请输入直播间链接或数字房间号")
    url = m.group(0) if m.group(0).startswith("http") else "https://" + m.group(0)
    for _ in range(5):
        try:
            check_public_url(url, allowed_schemes=("https", "http"), allowed_hosts=hosts, resolve=False)
        except UnsafeURL as e:
            raise AdapterError("not_found", "链接不属于所选的直播平台") from e
        hit = pattern.search(url)
        if hit:
            return hit.group(1)
        r = request(c, url)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            url = urljoin(url, r.headers["location"])
            continue
        hit = page_pattern.search(r.text) if page_pattern and r.status_code == 200 else None
        if hit:
            return hit.group(1)
        break
    raise AdapterError("not_found", hint)
