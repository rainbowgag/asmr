"""Remote browser for scanning the Douyin login QR code.

A headless Chromium runs on the server only while a login is in progress.
The web page polls screenshots and forwards clicks / typing, so QR login,
slider captchas and SMS verification can all be completed from the admin UI.
When a ``sessionid`` cookie appears the cookies are saved (encrypted) as the
shared Douyin login and the browser closes.

Playwright's sync API runs in one dedicated thread; HTTP handlers talk to it
through a command queue, so it is safe inside the async web server.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import urlparse

log = logging.getLogger(__name__)

START_URL = os.environ.get("DOUYIN_LOGIN_URL", "https://www.douyin.com/")
VIEW_W, VIEW_H = 1280, 800
IDLE_TIMEOUT_S = 300          # close if nobody looks at it for 5 minutes
MAX_SESSION_S = 900           # hard cap 15 minutes
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0.0.0 Safari/537.36")
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
"""
BLOCKED_HOSTS = {"localhost", "db", "web", "caddy", "scheduler", "recorder", "worker", "publisher", "notifier",
                 "metadata.google.internal"}


def _host_blocked(url: str) -> bool:
    """Keep the browser away from the server's own network."""
    try:
        p = urlparse(url)
    except ValueError:
        return True
    if p.scheme in ("data", "blob", "about"):
        return False
    if p.scheme not in ("http", "https", "ws", "wss"):
        return True
    host = (p.hostname or "").lower()
    if host in BLOCKED_HOSTS or host.endswith(".internal") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified
    except ValueError:
        return False


@dataclass
class _Cmd:
    kind: str
    args: dict
    done: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: str | None = None


class LoginSession:
    def __init__(self, on_cookies, start_url: str = START_URL, allow_local: bool = False):
        self.id = uuid.uuid4().hex[:12]
        self.on_cookies = on_cookies          # callable(cookie_header, nickname) -> None
        self.start_url = start_url
        self.allow_local = allow_local        # tests only
        self.state = "starting"               # starting|running|logged_in|closed|error
        self.message = ""
        self.started = time.time()
        self.last_seen = time.time()
        self.url = ""
        self._q: queue.Queue[_Cmd] = queue.Queue()
        self._shot: bytes | None = None
        self._shot_at = 0.0
        self._t = threading.Thread(target=self._run, name=f"douyin-login-{self.id}", daemon=True)

    # ------------------------------------------------------- public API ---
    def start(self) -> "LoginSession":
        self._t.start()
        return self

    def call(self, kind: str, timeout: float = 20.0, **args):
        if self.state in ("closed", "error", "logged_in") or not self._t.is_alive():
            raise RuntimeError("登录浏览器已关闭")
        self.last_seen = time.time()
        c = _Cmd(kind, args)
        self._q.put(c)
        if not c.done.wait(timeout):
            raise TimeoutError("浏览器响应超时")
        if c.error:
            raise RuntimeError(c.error)
        return c.result

    def screenshot(self) -> bytes:
        self.last_seen = time.time()
        if self._shot is not None and time.time() - self._shot_at < 0.6:
            return self._shot
        return self.call("shot")

    def stop(self) -> None:
        if self.state in ("starting", "running") and self._t.is_alive():
            try:
                self.call("stop", timeout=10)
            except Exception:  # noqa: BLE001
                pass

    def info(self) -> dict:
        return {"id": self.id, "state": self.state, "message": self.message, "url": self.url,
                "width": VIEW_W, "height": VIEW_H, "age_s": int(time.time() - self.started)}

    # ----------------------------------------------------- worker thread ---
    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.state, self.message = "error", "服务器未安装浏览器组件（playwright）"
            return
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=[
                    "--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled",
                    "--lang=zh-CN"])
                ctx = browser.new_context(viewport={"width": VIEW_W, "height": VIEW_H}, user_agent=UA,
                                          locale="zh-CN", timezone_id="Asia/Shanghai", device_scale_factor=1)
                ctx.add_init_script(STEALTH_JS)
                if not self.allow_local:
                    ctx.route("**/*", lambda route: route.abort() if _host_blocked(route.request.url)
                              else route.continue_())
                page = ctx.new_page()
                ctx.on("page", lambda p: self._adopt(p))
                self._page = page
                try:
                    page.goto(self.start_url, wait_until="domcontentloaded", timeout=45000)
                except Exception as e:  # noqa: BLE001
                    self.message = f"打开页面较慢：{str(e)[:120]}"
                self.state = "running"
                self._try_open_login(page)
                self._loop(ctx)
                try:
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log.exception("login browser crashed")
            self.state, self.message = "error", f"浏览器启动失败：{str(e)[:200]}"
            self._drain_error()
            return
        if self.state not in ("logged_in", "error"):
            self.state = "closed"
        self._drain_error()

    def _adopt(self, p) -> None:
        # popups (e.g. a login window) become the visible page
        self._page = p

    def _try_open_login(self, page) -> None:
        """Douyin usually shows the login dialog by itself; if not, click 登录."""
        try:
            page.wait_for_timeout(2500)
            for sel in ("text=登录", "[data-e2e='login-button']", "button:has-text('登录')"):
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=3000)
                    break
        except Exception:  # noqa: BLE001
            pass

    def _loop(self, ctx) -> None:
        last_cookie_check = 0.0
        while True:
            now = time.time()
            if now - self.last_seen > IDLE_TIMEOUT_S:
                self.message = "长时间无人操作，已自动关闭"
                return
            if now - self.started > MAX_SESSION_S:
                self.message = "登录超时（15 分钟），已关闭"
                return
            try:
                c = self._q.get(timeout=0.25)
            except queue.Empty:
                c = None
            if c is not None:
                if c.kind == "stop":
                    self.message = "已手动关闭"
                    c.done.set()
                    return
                try:
                    c.result = self._do(c)
                except Exception as e:  # noqa: BLE001
                    c.error = str(e)[:300]
                c.done.set()
            if now - last_cookie_check > 1.5:
                last_cookie_check = now
                try:
                    self.url = self._page.url[:300]
                except Exception:  # noqa: BLE001
                    pass
                header = self._cookie_header(ctx)
                if header:
                    nick = self._nickname()
                    try:
                        self.on_cookies(header, nick)
                        self.state, self.message = "logged_in", f"登录成功{('：' + nick) if nick else ''}，Cookie 已加密保存"
                    except Exception as e:  # noqa: BLE001
                        self.state, self.message = "error", f"保存失败：{e}"
                    return

    def _cookie_header(self, ctx) -> str | None:
        try:
            cookies = ctx.cookies()
        except Exception:  # noqa: BLE001
            return None
        jar = {}
        for ck in cookies:
            dom = ck.get("domain", "")
            if self.allow_local or "douyin.com" in dom:
                jar[ck["name"]] = ck["value"]
        if not (jar.get("sessionid") or jar.get("sessionid_ss")):
            return None
        return "; ".join(f"{k}={v}" for k, v in jar.items())

    def _nickname(self) -> str:
        try:
            return (self._page.evaluate(
                "() => { try { const u = (window.__INITIAL_STATE__||{}).user||{}; return (u.info||u).nickname||''; }"
                " catch(e) { return ''; } }") or "")[:100]
        except Exception:  # noqa: BLE001
            return ""

    def _do(self, c: _Cmd):
        p = self._page
        a = c.args
        if c.kind == "shot":
            img = p.screenshot(type="jpeg", quality=70, timeout=10000)
            self._shot, self._shot_at = img, time.time()
            return img
        if c.kind == "click":
            p.mouse.click(float(a["x"]), float(a["y"]))
            return True
        if c.kind == "type":
            p.keyboard.type(str(a["text"])[:200], delay=40)
            return True
        if c.kind == "key":
            key = str(a["key"])
            allowed = {"Enter", "Backspace", "Tab", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
                       "Delete", "Home", "End"}
            if key not in allowed:
                raise ValueError("不支持的按键")
            p.keyboard.press(key)
            return True
        if c.kind == "scroll":
            p.mouse.wheel(0, max(-2000, min(2000, float(a.get("dy", 0)))))
            return True
        if c.kind == "drag":
            # slider captchas: press, move in small steps, release
            x1, y1, x2, y2 = (float(a[k]) for k in ("x1", "y1", "x2", "y2"))
            p.mouse.move(x1, y1)
            p.mouse.down()
            steps = 25
            for i in range(1, steps + 1):
                p.mouse.move(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps)
                p.wait_for_timeout(15)
            p.mouse.up()
            return True
        if c.kind == "reload":
            p.goto(self.start_url, wait_until="domcontentloaded", timeout=45000)
            self._try_open_login(p)
            return True
        raise ValueError(f"unknown command {c.kind}")

    def _drain_error(self) -> None:
        while True:
            try:
                c = self._q.get_nowait()
            except queue.Empty:
                return
            c.error = "登录浏览器已关闭"
            c.done.set()


# ------------------------------------------------------- one at a time ---
_lock = threading.Lock()
_current: LoginSession | None = None


def current() -> LoginSession | None:
    return _current


def start(on_cookies, **kw) -> LoginSession:
    global _current
    with _lock:
        if _current is not None and _current.state in ("starting", "running"):
            _current.stop()
        _current = LoginSession(on_cookies, **kw).start()
        return _current
