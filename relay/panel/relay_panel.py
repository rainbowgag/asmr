"""API 中转面板（部署在美国 VPS，只用 Python 标准库）。

- 管理页面：  https://<域名>:18443/panel/     （密码登录）
- 中转链接：  https://<域名>:18443/r/<链接ID>  →  转发到你填写的上游 API 地址

每条中转链接可以保存上游 API 密钥（保存后，调用方填任意密钥即可，由这里替换），
也可以不保存（调用方自己带密钥，这里原样转发）。默认只允许香港服务器的 IP 调用。

运行：  python3 relay_panel.py      （环境变量见下方 CONFIG）
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import socket
import ssl
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
LISTEN = os.environ.get("LISTEN", "127.0.0.1:8090")
PUBLIC_BASE = os.environ.get("PUBLIC_BASE", "https://m.yaml.uk:18443").rstrip("/")
DEFAULT_ALLOW = [x.strip() for x in os.environ.get("DEFAULT_ALLOW_IPS", "154.12.17.159").split(",") if x.strip()]
TRUSTED_PROXIES = {"127.0.0.1", "::1"}
ALLOW_PRIVATE = os.environ.get("RELAY_ALLOW_PRIVATE") == "1"      # tests only
UPSTREAM_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "600"))
SESSION_TTL = 12 * 3600
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "host", "content-length", "x-forwarded-for", "x-forwarded-proto",
       "x-forwarded-host", "x-real-ip", "via", "forwarded", "cookie"}

_lock = threading.Lock()
_sessions: dict[str, float] = {}
_login_fails: dict[str, list[float]] = {}


# ------------------------------------------------------------------ store ---
def _cfg_path() -> Path:
    return DATA_DIR / "config.json"


def load() -> dict:
    p = _cfg_path()
    if p.exists():
        return json.loads(p.read_text("utf-8"))
    return {"admin": None, "links": []}


def save(cfg: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _cfg_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), "utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, _cfg_path())


def _hash(pw: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


def set_password(cfg: dict, pw: str) -> None:
    salt = secrets.token_hex(16)
    cfg["admin"] = {"salt": salt, "hash": _hash(pw, salt)}


def ensure_admin() -> None:
    with _lock:
        cfg = load()
        if cfg.get("admin"):
            return
        pw = os.environ.get("ADMIN_PASSWORD") or secrets.token_urlsafe(12)
        set_password(cfg, pw)
        save(cfg)
        f = DATA_DIR / "initial_password.txt"
        f.write_text(pw + "\n")
        os.chmod(f, 0o600)
        print(f"[relay-panel] 初始管理密码已写入 {f}（登录后请在面板里修改）", flush=True)


# --------------------------------------------------------------- security ---
class Unsafe(ValueError):
    pass


def check_upstream(url: str) -> urllib.parse.SplitResult:
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme != "https" and not (ALLOW_PRIVATE and u.scheme == "http"):
        raise Unsafe("上游地址必须以 https:// 开头")
    if not u.hostname:
        raise Unsafe("上游地址缺少域名")
    if u.query or u.fragment:
        raise Unsafe("上游地址不要带 ? 或 # 参数")
    if not ALLOW_PRIVATE:
        try:
            infos = socket.getaddrinfo(u.hostname, u.port or 443, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            raise Unsafe(f"无法解析域名 {u.hostname}")
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast \
                    or ip.is_unspecified:
                raise Unsafe("上游地址不能指向内网或本机")
    return u


def client_ip(handler: BaseHTTPRequestHandler) -> str:
    peer = handler.client_address[0]
    if peer in TRUSTED_PROXIES:
        xff = handler.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
    return peer


def ip_allowed(ip: str, allow: list[str]) -> bool:
    if not allow:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for a in allow:
        try:
            if addr in ipaddress.ip_network(a, strict=False):
                return True
        except ValueError:
            continue
    return False


def public_link(link: dict) -> dict:
    return {"id": link["id"], "name": link["name"], "upstream": link["upstream"],
            "relay_url": f"{PUBLIC_BASE}/r/{link['id']}", "key_saved": bool(link.get("api_key")),
            "key_hint": (link["api_key"][:3] + "…" + link["api_key"][-4:]) if link.get("api_key") else "",
            "allow_ips": link.get("allow_ips", []), "enabled": link.get("enabled", True),
            "created": link.get("created"), "hits": link.get("hits", 0), "last_used": link.get("last_used"),
            "last_status": link.get("last_status")}


# ---------------------------------------------------------------- handler ---
class Handler(BaseHTTPRequestHandler):
    server_version = "relay-panel"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):     # path only (link ids shortened), never bodies or keys
        status = args[1] if len(args) > 1 else ""
        print(f"[relay-panel] {client_ip(self)} {self.command} {self._log_path()} {status}", flush=True)

    def _log_path(self) -> str:
        p = self.path.split("?")[0]
        if p.startswith("/r/"):
            parts = p.split("/")
            if len(parts) > 2:
                parts[2] = parts[2][:4] + "…"
            p = "/".join(parts)
        return p[:100]

    # -- helpers
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj, headers=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), headers=headers)

    def _read_body(self, limit: int = 64 * 1024 * 1024) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = bytearray()
            while True:
                line = self.rfile.readline()
                size = int(line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    break
                out += self.rfile.read(size)
                self.rfile.readline()
                if len(out) > limit:
                    raise ValueError("body too large")
            return bytes(out)
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("body too large")
        return self.rfile.read(n) if n else b""

    def _session_ok(self) -> bool:
        raw = self.headers.get("Cookie", "")
        tok = None
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "rp_session":
                tok = v
        if not tok:
            return False
        with _lock:
            exp = _sessions.get(tok)
            if not exp or exp < time.time():
                _sessions.pop(tok, None)
                return False
            _sessions[tok] = time.time() + SESSION_TTL
        return True

    # -- dispatch
    def do_GET(self):
        self._route()

    def do_HEAD(self):
        self._route()

    def do_POST(self):
        self._route()

    def do_PUT(self):
        self._route()

    def do_PATCH(self):
        self._route()

    def do_DELETE(self):
        self._route()

    def do_OPTIONS(self):
        self._route()

    def _route(self):
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path.startswith("/r/"):
                return self._relay(path)
            if path in ("/panel", "/panel/"):
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8",
                                  {"Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; "
                                                              "script-src 'unsafe-inline'; frame-ancestors 'none'",
                                   "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})
            if path.startswith("/panel/api/"):
                return self._api(path[len("/panel/api/"):])
            self._json(404, {"error": "not found"})
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            print(f"[relay-panel] error {type(e).__name__}: {e}", flush=True)
            try:
                self._json(500, {"error": "内部错误"})
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------- panel api ---
    def _api(self, sub: str):
        m = self.command
        if m != "GET" and self.headers.get("X-Panel") != "1":
            return self._json(403, {"error": "缺少请求头"})
        if sub == "login" and m == "POST":
            return self._login()
        if sub == "me" and m == "GET":
            return self._json(200, {"logged_in": self._session_ok()})
        if not self._session_ok():
            return self._json(401, {"error": "请先登录"})
        try:
            body = json.loads(self._read_body(1024 * 1024) or b"{}") if m in ("POST", "PUT", "PATCH") else {}
        except (ValueError, json.JSONDecodeError):
            return self._json(400, {"error": "请求格式不正确"})
        if sub == "logout" and m == "POST":
            return self._json(200, {"ok": True}, {"Set-Cookie": "rp_session=; Path=/panel; Max-Age=0; Secure; HttpOnly; SameSite=Strict"})
        if sub == "password" and m == "POST":
            return self._change_password(body)
        if sub == "links" and m == "GET":
            cfg = load()
            return self._json(200, {"links": [public_link(x) for x in cfg["links"]], "default_allow": DEFAULT_ALLOW})
        if sub == "links" and m == "POST":
            return self._create_link(body)
        if sub.startswith("links/"):
            rest = sub[len("links/"):].split("/")
            lid = rest[0]
            if len(rest) == 2 and rest[1] == "test" and m == "POST":
                return self._test_link(lid)
            if len(rest) == 1 and m in ("PUT", "PATCH"):
                return self._update_link(lid, body)
            if len(rest) == 1 and m == "DELETE":
                with _lock:
                    cfg = load()
                    n = len(cfg["links"])
                    cfg["links"] = [x for x in cfg["links"] if x["id"] != lid]
                    save(cfg)
                return self._json(200 if len(cfg["links"]) < n else 404, {"ok": len(cfg["links"]) < n})
        self._json(404, {"error": "not found"})

    def _login(self):
        ip = client_ip(self)
        now = time.time()
        with _lock:
            fails = [t for t in _login_fails.get(ip, []) if now - t < 900]
            _login_fails[ip] = fails
        if len(fails) >= 8:
            return self._json(429, {"error": "尝试次数过多，请 15 分钟后再试"})
        try:
            body = json.loads(self._read_body(4096) or b"{}")
        except (ValueError, json.JSONDecodeError):
            body = {}
        cfg = load()
        adm = cfg.get("admin") or {}
        pw = str(body.get("password", ""))
        if not adm or not hmac.compare_digest(_hash(pw, adm["salt"]), adm["hash"]):
            with _lock:
                _login_fails.setdefault(ip, []).append(now)
            time.sleep(0.5)
            return self._json(401, {"error": "密码不正确"})
        tok = secrets.token_urlsafe(32)
        with _lock:
            _sessions[tok] = now + SESSION_TTL
            _login_fails.pop(ip, None)
        return self._json(200, {"ok": True},
                          {"Set-Cookie": f"rp_session={tok}; Path=/panel; Max-Age={SESSION_TTL}; Secure; HttpOnly; SameSite=Strict"})

    def _change_password(self, body):
        new = str(body.get("new_password", ""))
        if len(new) < 10:
            return self._json(422, {"error": "新密码至少 10 位"})
        with _lock:
            cfg = load()
            adm = cfg["admin"]
            if not hmac.compare_digest(_hash(str(body.get("old_password", "")), adm["salt"]), adm["hash"]):
                return self._json(401, {"error": "原密码不正确"})
            set_password(cfg, new)
            save(cfg)
            (DATA_DIR / "initial_password.txt").unlink(missing_ok=True)
            _sessions.clear()
        return self._json(200, {"ok": True})

    @staticmethod
    def _clean_ips(v) -> list[str]:
        out = []
        for x in (v or []):
            x = str(x).strip()
            if not x:
                continue
            ipaddress.ip_network(x, strict=False)      # raises ValueError if bad
            out.append(x)
        return out[:20]

    def _create_link(self, body):
        name = str(body.get("name", "")).strip()[:60] or "未命名"
        try:
            up = check_upstream(str(body.get("upstream", "")))
            allow = self._clean_ips(body.get("allow_ips", DEFAULT_ALLOW) if body.get("allow_ips") is not None
                                    else DEFAULT_ALLOW)
        except Unsafe as e:
            return self._json(422, {"error": str(e)})
        except ValueError:
            return self._json(422, {"error": "允许的 IP 格式不正确"})
        key = str(body.get("api_key") or "").strip()
        link = {"id": secrets.token_urlsafe(12), "name": name, "upstream": urllib.parse.urlunsplit(up).rstrip("/"),
                "api_key": key or None, "allow_ips": allow, "enabled": True, "created": int(time.time()),
                "hits": 0, "last_used": None, "last_status": None}
        with _lock:
            cfg = load()
            if len(cfg["links"]) >= 100:
                return self._json(422, {"error": "最多 100 条中转链接"})
            cfg["links"].append(link)
            save(cfg)
        return self._json(200, public_link(link))

    def _update_link(self, lid, body):
        with _lock:
            cfg = load()
            link = next((x for x in cfg["links"] if x["id"] == lid), None)
            if link is None:
                return self._json(404, {"error": "链接不存在"})
            try:
                if "name" in body:
                    link["name"] = str(body["name"]).strip()[:60] or link["name"]
                if "upstream" in body:
                    link["upstream"] = urllib.parse.urlunsplit(check_upstream(str(body["upstream"]))).rstrip("/")
                if "allow_ips" in body:
                    link["allow_ips"] = self._clean_ips(body["allow_ips"])
                if "enabled" in body:
                    link["enabled"] = bool(body["enabled"])
                if body.get("clear_key"):
                    link["api_key"] = None
                elif body.get("api_key"):
                    link["api_key"] = str(body["api_key"]).strip()
            except Unsafe as e:
                return self._json(422, {"error": str(e)})
            except ValueError:
                return self._json(422, {"error": "允许的 IP 格式不正确"})
            save(cfg)
        return self._json(200, public_link(link))

    def _test_link(self, lid):
        link = next((x for x in load()["links"] if x["id"] == lid), None)
        if link is None:
            return self._json(404, {"error": "链接不存在"})
        if not link.get("api_key"):
            return self._json(200, {"ok": None, "message": "这条链接没有保存密钥，无法从面板测试；请在 ASMR 面板里用“保存并测试”。"})
        try:
            up = check_upstream(link["upstream"])
            status, data = _fetch(up, "GET", "/models", {"Authorization": f"Bearer {link['api_key']}"}, b"", 30)
        except Unsafe as e:
            return self._json(200, {"ok": False, "message": str(e)})
        except OSError as e:
            return self._json(200, {"ok": False, "message": f"连接上游失败：{e}"})
        msg = f"上游返回 HTTP {status}"
        if status == 200:
            try:
                n = len(json.loads(data).get("data", []))
                msg += f"，可用模型 {n} 个"
            except ValueError:
                pass
        elif status in (401, 403):
            msg += "（密钥无效或没有权限）"
        return self._json(200, {"ok": status == 200, "message": msg})

    # ----------------------------------------------------------------- relay ---
    def _relay(self, path: str):
        parts = path.split("/", 3)          # '', 'r', id, rest
        lid = parts[2] if len(parts) > 2 else ""
        rest = "/" + parts[3] if len(parts) > 3 else ""
        link = next((x for x in load()["links"] if x["id"] == lid), None)
        if link is None or not link.get("enabled", True):
            return self._json(404, {"error": {"message": "relay link not found or disabled"}})
        ip = client_ip(self)
        if not ip_allowed(ip, link.get("allow_ips", [])):
            return self._json(403, {"error": {"message": f"IP {ip} is not allowed for this relay link"}})
        try:
            up = check_upstream(link["upstream"])
        except Unsafe as e:
            return self._json(502, {"error": {"message": str(e)}})
        body = self._read_body()
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        if link.get("api_key"):
            headers["Authorization"] = f"Bearer {link['api_key']}"
            headers.pop("x-api-key", None)
        query = urllib.parse.urlsplit(self.path).query
        target = rest + (("?" + query) if query else "")
        conn = _connect(up, UPSTREAM_TIMEOUT)
        try:
            conn.request(self.command, (up.path.rstrip("/") + target) or "/", body=body or None,
                         headers={**headers, "Host": up.netloc})
            resp = conn.getresponse()
            self.send_response(resp.status)
            length = resp.getheader("Content-Length")
            for k, v in resp.getheaders():
                if k.lower() not in HOP and k.lower() != "set-cookie":
                    self.send_header(k, v)
            if length is not None:
                self.send_header("Content-Length", length)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if self.command != "HEAD":
                while True:
                    chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            status = resp.status
        except OSError as e:
            status = 502
            try:
                self._json(502, {"error": {"message": f"upstream connection failed: {e}"}})
            except OSError:
                pass
        finally:
            conn.close()
        with _lock:
            cfg = load()
            for x in cfg["links"]:
                if x["id"] == lid:
                    x["hits"] = x.get("hits", 0) + 1
                    x["last_used"] = int(time.time())
                    x["last_status"] = status
            save(cfg)


def _connect(up: urllib.parse.SplitResult, timeout: float) -> http.client.HTTPConnection:
    if up.scheme == "https":
        return http.client.HTTPSConnection(up.hostname, up.port or 443, timeout=timeout,
                                           context=ssl.create_default_context())
    return http.client.HTTPConnection(up.hostname, up.port or 80, timeout=timeout)


def _fetch(up, method, sub, headers, body, timeout):
    conn = _connect(up, timeout)
    try:
        conn.request(method, up.path.rstrip("/") + sub, body=body or None, headers={**headers, "Host": up.netloc})
        r = conn.getresponse()
        return r.status, r.read(2_000_000)
    finally:
        conn.close()


PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>API 中转面板</title>
<style>
:root{--bg:#14141b;--panel:#1d1d27;--line:#2c2c3a;--text:#e8e8f0;--muted:#9a9ab0;--accent:#8b7cf6;--ok:#3ecf8e;--err:#f06a6a}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:960px;margin:0 auto;padding:24px 16px}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:0 0 12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px;margin:16px 0}
.muted{color:var(--muted)}.small{font-size:12px}label{display:block;margin:10px 0 4px;color:var(--muted);font-size:13px}
input{width:100%;padding:9px 11px;border-radius:8px;border:1px solid var(--line);background:#111118;color:var(--text);font:inherit}
button{padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:#262633;color:var(--text);font:inherit;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}button.danger{color:var(--err)}button:disabled{opacity:.5}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 16px}
@media(max-width:640px){.grid{grid-template-columns:1fr}}
.link{border-top:1px solid var(--line);padding:14px 0}.link:first-child{border-top:0}
.url{font-family:ui-monospace,Consolas,monospace;background:#111118;border:1px solid var(--line);border-radius:8px;padding:8px 10px;word-break:break-all;flex:1}
.badge{font-size:12px;padding:2px 8px;border-radius:99px;background:#262633;color:var(--muted)}.on{color:var(--ok)}.off{color:var(--err)}
.msg{margin-top:10px;padding:8px 12px;border-radius:8px;background:#262633}.msg.ok{color:var(--ok)}.msg.err{color:var(--err)}
</style></head><body><div class="wrap" id="app">加载中…</div>
<script>
const $=s=>document.querySelector(s);const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(p,m='GET',b){const r=await fetch('/panel/api/'+p,{method:m,headers:{'Content-Type':'application/json','X-Panel':'1'},body:b?JSON.stringify(b):undefined,credentials:'same-origin'});let j={};try{j=await r.json()}catch{}if(!r.ok)throw new Error(j.error||('HTTP '+r.status));return j}
function fmt(t){if(!t)return'从未';const d=new Date(t*1000);return d.toLocaleString('zh-CN',{hour12:false})}
async function boot(){const me=await api('me');me.logged_in?main():login()}
function login(){$('#app').innerHTML=`<div class="card" style="max-width:380px;margin:80px auto"><h1>API 中转面板</h1><p class="muted small">输入管理密码登录</p>
<input id="pw" type="password" autocomplete="current-password" placeholder="管理密码"><div class="row" style="margin-top:12px"><button class="primary" id="go">登录</button></div><div id="m"></div></div>`;
const go=async()=>{try{await api('login','POST',{password:$('#pw').value});main()}catch(e){$('#m').innerHTML=`<div class="msg err">${esc(e.message)}</div>`}};$('#go').onclick=go;$('#pw').onkeydown=e=>{if(e.key==='Enter')go()}}
async function main(){const d=await api('links');
$('#app').innerHTML=`<div class="row"><div style="flex:1"><h1>API 中转面板</h1><div class="muted small">粘贴官方或第三方 API 地址，生成中转链接，复制到 ASMR 面板的“接口地址”里。</div></div>
<button id="pwbtn">修改密码</button><button id="out">退出</button></div>
<div class="card"><h2>添加中转</h2><div class="grid">
<div><label>名称</label><input id="n" placeholder="例如：OpenAI 生图"></div>
<div><label>上游 API 地址</label><input id="u" placeholder="https://api.openai.com/v1"></div>
<div><label>API 密钥（可选）</label><input id="k" type="password" autocomplete="new-password" placeholder="sk-...  保存后 ASMR 那边填任意值即可"></div>
<div><label>允许调用的 IP（逗号分隔，留空=任何 IP）</label><input id="ips" value="${esc(d.default_allow.join(', '))}"></div></div>
<div class="row" style="margin-top:12px"><button class="primary" id="add">生成中转链接</button></div><div id="am"></div></div>
<div class="card"><h2>中转链接（${d.links.length}）</h2><div id="list">${d.links.length?'':'<div class="muted">还没有中转链接</div>'}</div></div>
<div class="card small muted">用法：在 ASMR 面板“AI 设置 → 更换接口”里，接口地址填中转链接（不用再加 /v1），模型照常填。
如果这里保存了密钥，ASMR 那边的密钥随便填（例如 relay）；没保存密钥，就在 ASMR 那边填真实密钥。默认只允许香港服务器调用。</div>`;
$('#list').innerHTML+=d.links.map(l=>`<div class="link" data-id="${esc(l.id)}"><div class="row"><b>${esc(l.name)}</b>
<span class="badge ${l.enabled?'on':'off'}">${l.enabled?'启用':'停用'}</span><span class="badge">${l.key_saved?'已存密钥 '+esc(l.key_hint):'未存密钥'}</span>
<span class="muted small">调用 ${l.hits} 次 · 最近 ${fmt(l.last_used)}${l.last_status?' · HTTP '+l.last_status:''}</span></div>
<div class="muted small" style="margin:4px 0">上游：${esc(l.upstream)} · 允许 IP：${esc(l.allow_ips.join(', ')||'任何 IP')}</div>
<div class="row"><div class="url">${esc(l.relay_url)}</div><button class="primary" data-a="copy">复制</button></div>
<div class="row" style="margin-top:8px"><button data-a="test">测试</button><button data-a="toggle">${l.enabled?'停用':'启用'}</button>
<button data-a="key">${l.key_saved?'更换密钥':'保存密钥'}</button><button class="danger" data-a="del">删除</button></div><div class="lm"></div></div>`).join('');
$('#out').onclick=async()=>{await api('logout','POST',{});login()};
$('#pwbtn').onclick=async()=>{const o=prompt('原密码');if(o===null)return;const n=prompt('新密码（至少 10 位）');if(!n)return;try{await api('password','POST',{old_password:o,new_password:n});alert('已修改，请重新登录');login()}catch(e){alert(e.message)}};
$('#add').onclick=async()=>{try{await api('links','POST',{name:$('#n').value,upstream:$('#u').value,api_key:$('#k').value,allow_ips:$('#ips').value.split(',').map(s=>s.trim()).filter(Boolean)});main()}catch(e){$('#am').innerHTML=`<div class="msg err">${esc(e.message)}</div>`}};
document.querySelectorAll('.link').forEach(el=>{const id=el.dataset.id;const l=d.links.find(x=>x.id===id);const m=el.querySelector('.lm');
el.querySelectorAll('button').forEach(b=>b.onclick=async()=>{const a=b.dataset.a;try{
if(a==='copy'){await navigator.clipboard.writeText(l.relay_url);b.textContent='已复制';setTimeout(()=>b.textContent='复制',1500)}
if(a==='test'){m.innerHTML='<div class="msg">测试中…</div>';const r=await api('links/'+id+'/test','POST',{});m.innerHTML=`<div class="msg ${r.ok?'ok':r.ok===false?'err':''}">${esc(r.message)}</div>`}
if(a==='toggle'){await api('links/'+id,'PATCH',{enabled:!l.enabled});main()}
if(a==='key'){const k=prompt('输入新的 API 密钥（留空=删除已保存的密钥）');if(k===null)return;await api('links/'+id,'PATCH',k?{api_key:k}:{clear_key:true});main()}
if(a==='del'){if(!confirm('删除这条中转链接？用它的服务会立即失效。'))return;await api('links/'+id,'DELETE');main()}
}catch(e){m.innerHTML=`<div class="msg err">${esc(e.message)}</div>`}})})}
boot().catch(e=>{$('#app').textContent=e.message});
</script></body></html>"""


def main() -> None:
    ensure_admin()
    host, port = LISTEN.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    print(f"[relay-panel] listening on {LISTEN}, public {PUBLIC_BASE}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
