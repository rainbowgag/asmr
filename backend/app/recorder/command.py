"""External-command adapter: plug in your own resolver script.

The script lives in the plugins directory (``$DATA_DIR/plugins``, only
writable from the server shell, never from the web UI).  It is executed
without a shell:

    <script> status <room_id>     -> prints one JSON object on stdout
    <script> resolve <url_or_id>  -> prints one JSON object on stdout

The cookie, if any, is passed in the DOUYIN_COOKIE environment variable (for every platform).

status JSON:  {"is_live": true, "live_key": "...", "title": "...", "anchor": "...",
               "stream_url": "https://...flv", "headers": {"Referer": "..."}}
resolve JSON: {"room_id": "...", "display_name": "...", "url": "...",
               "candidates": [{"room_id": "...", "display_name": "..."}]}
errors:       exit code 2 = auth problem, 3 = not found, other non-zero = network/other;
              stderr text is shown (redacted) in the UI.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from ..config import get_settings
from ..security import redact
from .base import AdapterError, LiveStatus, RecorderAdapter, RoomInfo


def plugins_dir() -> Path:
    return get_settings().data_dir / "plugins"


class CommandAdapter(RecorderAdapter):
    name = "command"

    def _script(self) -> list[str]:
        script = self.config.get("script")
        if not script:
            raise AdapterError("config", "未配置脚本文件名")
        base = plugins_dir().resolve()
        path = (base / script).resolve()
        if base not in path.parents:
            raise AdapterError("config", "脚本必须位于插件目录内")
        if not path.exists():
            raise AdapterError("config", f"脚本不存在: {script}")
        interp = self.config.get("interpreter")
        if interp not in (None, "", "python3", "node", "bash"):
            raise AdapterError("config", "interpreter 只能是 python3 / node / bash")
        return ([interp] if interp else []) + [str(path)]

    def _run(self, args: list[str], cookie: str | None) -> dict:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
               "HOME": str(plugins_dir())}
        if cookie:
            env["DOUYIN_COOKIE"] = cookie
        try:
            p = subprocess.run(self._script() + args, capture_output=True, text=True, env=env,
                               timeout=float(self.config.get("timeout_s", 30)), cwd=str(plugins_dir()))
        except subprocess.TimeoutExpired as e:
            raise AdapterError("network", "解析脚本超时") from e
        if p.returncode != 0:
            kind = {2: "auth", 3: "not_found"}.get(p.returncode, "network")
            raise AdapterError(kind, redact(p.stderr.strip()[-300:]) or f"exit {p.returncode}")
        try:
            out = json.loads(p.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError) as e:
            raise AdapterError("parse", "脚本输出不是 JSON") from e
        if not isinstance(out, dict):
            raise AdapterError("parse", "脚本输出必须是 JSON 对象")
        return out

    def resolve_room(self, url_or_id: str, cookie: str | None) -> RoomInfo:
        d = self._run(["resolve", url_or_id], cookie)
        return RoomInfo(room_id=str(d.get("room_id") or ""), display_name=d.get("display_name") or "",
                        url=d.get("url") or url_or_id, candidates=d.get("candidates") or [])

    def get_live_status(self, room_id: str, cookie: str | None) -> LiveStatus:
        d = self._run(["status", room_id], cookie)
        url = d.get("stream_url")
        if d.get("is_live") and not url:
            raise AdapterError("parse", "直播中但脚本未返回 stream_url")
        if url and not str(url).startswith(("https://", "http://", "rtmp://")):
            raise AdapterError("parse", "stream_url 协议不受支持")
        return LiveStatus(is_live=bool(d.get("is_live")), live_key=str(d.get("live_key") or ""),
                          title=d.get("title") or "", anchor=d.get("anchor") or "", stream_url=url,
                          stream_headers={k: str(v) for k, v in (d.get("headers") or {}).items()},
                          quality=d.get("quality") or "")
