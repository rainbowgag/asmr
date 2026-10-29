"""Public pages for Google OAuth brand verification: /home, /privacy, /terms.

Google requires the app's home page, privacy policy and terms of service to be
on an authorized (owned) domain and readable without signing in.  They are
rendered from the "brand" settings (editable on the channel page) and include
the disclosures the YouTube API Services policies ask for.
"""
from __future__ import annotations

import html
from urllib.parse import urlparse

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..db import get_db

router = APIRouter(include_in_schema=False)
DEFAULT_APP_NAME = "ASMR Auto Publisher"
EFFECTIVE = "2026-10-30"
_TWO_LEVEL = {"co.uk", "org.uk", "ac.uk", "com.cn", "net.cn", "org.cn", "com.hk", "com.tw", "co.jp", "ne.jp",
              "or.jp", "com.au", "net.au", "co.kr", "com.sg", "com.br", "co.nz", "co.in"}


def public_origin() -> str:
    """Standard-port origin of the panel (the OAuth redirect URI's host)."""
    p = urlparse(get_settings().oauth_redirect_uri)
    return f"{p.scheme}://{p.netloc}"


def authorized_domain(host: str) -> str:
    """Top private domain Google wants under "authorized domains" (a.b.example.com -> example.com)."""
    parts = host.split(":")[0].lower().split(".")
    n = 3 if ".".join(parts[-2:]) in _TWO_LEVEL else 2
    return ".".join(parts[-n:])


def brand(db: Session) -> dict:
    b = settings_store.get(db, "brand")
    origin = public_origin()
    name = (b.get("app_name") or "").strip() or DEFAULT_APP_NAME
    return {"app_name": name, "operator": (b.get("operator") or "").strip() or name,
            "contact_email": (b.get("contact_email") or "").strip() or get_settings().brand_contact_email,
            "intro": (b.get("intro") or "").strip(), "origin": origin,
            "authorized_domain": authorized_domain(urlparse(origin).netloc),
            "urls": {"home": f"{origin}/home", "privacy": f"{origin}/privacy", "terms": f"{origin}/terms"}}


_CSS = """body{margin:0;background:#f6f5f9;color:#1f1b2b;font:16px/1.7 -apple-system,"Segoe UI",
"PingFang SC","Microsoft YaHei",sans-serif}main{max-width:780px;margin:0 auto;padding:40px 18px 70px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:19px;margin:30px 0 6px}.sub{color:#5d5870}
nav{margin:26px 0 0;padding-top:14px;border-top:1px solid #e0dcea;font-size:14px}nav a{margin-right:16px}
a{color:#5a48bd}.zh{color:#5d5870;font-size:15px}
@media(prefers-color-scheme:dark){body{background:#15131c;color:#ece9f5}.sub,.zh{color:#b3adc6}a{color:#a294f5}
nav{border-color:#2f2b3d}}"""


def _page(b: dict, title: str, body: str) -> HTMLResponse:
    e = html.escape
    nav = (f'<nav><a href="/home">Home</a><a href="/privacy">Privacy Policy</a><a href="/terms">Terms of Service</a>'
           + (f'<a href="mailto:{e(b["contact_email"])}">{e(b["contact_email"])}</a>' if b["contact_email"] else "")
           + "</nav>")
    doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
           f'<meta name="viewport" content="width=device-width, initial-scale=1">'
           f"<title>{e(title)} · {e(b['app_name'])}</title><style>{_CSS}</style></head>"
           f"<body><main>{body}{nav}</main></body></html>")
    return HTMLResponse(doc, headers={"Cache-Control": "public, max-age=300"})


def _contact(b: dict) -> str:
    e = html.escape
    if b["contact_email"]:
        return f'<a href="mailto:{e(b["contact_email"])}">{e(b["contact_email"])}</a>'
    return "the contact address shown on our YouTube channel"


@router.get("/home")
def home(db: Session = Depends(get_db)):
    b = brand(db)
    e = html.escape
    intro = f"<p>{e(b['intro'])}</p>" if b["intro"] else ""
    body = f"""<h1>{e(b['app_name'])}</h1>
<p class="sub">Operated by {e(b['operator'])} · {e(b['origin'])}</p>
<p>{e(b['app_name'])} is a private publishing tool used by {e(b['operator'])} to produce relaxing ASMR videos
from its own recordings and to upload them to its own YouTube channel. It is not a public service: only the
operator signs in, and only the operator's YouTube channel is connected.</p>{intro}
<h2>What the app does with Google / YouTube</h2>
<ul><li>Uploads finished videos to the operator's YouTube channel (YouTube Data API, scope
<code>youtube.upload</code>).</li>
<li>Sets the video's title, description, thumbnail and publishing time, and reads the upload / processing status
of those videos (scope <code>youtube</code>).</li></ul>
<p>The app does not read, sell or share any other Google user data. See the <a href="/privacy">Privacy Policy</a>
and the <a href="/terms">Terms of Service</a>. This app uses YouTube API Services; by using it you also agree to the
<a href="https://www.youtube.com/t/terms">YouTube Terms of Service</a>.</p>
<p class="zh">{e(b['app_name'])} 是 {e(b['operator'])} 自用的视频制作与发布工具：把自己的录像制作成 ASMR 视频，
并上传到自己的 YouTube 频道。只连接运营者本人的频道，不向他人提供服务。</p>"""
    return _page(b, "Home", body)


@router.get("/privacy")
def privacy(db: Session = Depends(get_db)):
    b = brand(db)
    e = html.escape
    body = f"""<h1>Privacy Policy</h1>
<p class="sub">{e(b['app_name'])} · effective {EFFECTIVE}</p>
<p>This policy explains how {e(b['app_name'])} ("the app"), operated by {e(b['operator'])}, accesses, uses,
stores and shares Google user data.</p>
<h2>Data the app accesses</h2>
<ul><li>OAuth access and refresh tokens for the YouTube channel the operator connects.</li>
<li>Basic channel information (channel ID and title) to confirm the right channel is connected.</li>
<li>Upload and processing status, privacy status and publishing time of videos the app itself uploaded.</li></ul>
<h2>How the data is used</h2>
<p>Only to upload the operator's own videos, set their metadata and thumbnail, schedule or publish them, and show
their status in the operator's private dashboard. The app does not use Google user data for advertising, does not
sell it, and does not use it to train AI or machine-learning models.</p>
<h2>Storage and protection</h2>
<p>Tokens are stored encrypted (AES, Fernet) in the app's own database on the operator's server, reachable only
over HTTPS after signing in. No Google user data is transferred to third parties, except as needed to call
Google / YouTube APIs.</p>
<h2>Retention and deletion</h2>
<p>Tokens are kept while the channel stays connected. Removing the channel in the app deletes its tokens
immediately. You can also revoke the app's access at any time at
<a href="https://myaccount.google.com/permissions">https://myaccount.google.com/permissions</a>
(<a href="https://security.google.com/settings/security/permissions">security settings</a>). To ask for deletion of
any remaining data, contact {_contact(b)}; requests are handled within 30 days.</p>
<h2>YouTube API Services</h2>
<p>The app uses YouTube API Services. See the <a href="https://www.youtube.com/t/terms">YouTube Terms of Service</a>
and the <a href="https://policies.google.com/privacy">Google Privacy Policy</a>.</p>
<h2>Limited Use</h2>
<p>The app's use and transfer of information received from Google APIs adheres to the
<a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services User Data Policy</a>,
including the Limited Use requirements.</p>
<h2>Contact</h2><p>{_contact(b)}</p>
<p class="zh">中文摘要：本应用只用于把运营者自己的视频上传到运营者自己的 YouTube 频道；授权令牌加密保存在运营者自己的服务器上，
不出售、不共享、不用于广告或训练 AI；在应用中解除频道绑定会立即删除令牌，也可在 Google 账号权限页面随时撤销授权。</p>"""
    return _page(b, "Privacy Policy", body)


@router.get("/terms")
def terms(db: Session = Depends(get_db)):
    b = brand(db)
    e = html.escape
    body = f"""<h1>Terms of Service</h1>
<p class="sub">{e(b['app_name'])} · effective {EFFECTIVE}</p>
<p>{e(b['app_name'])} ("the app") is a private tool operated by {e(b['operator'])} to publish the operator's own
videos to the operator's own YouTube channel. Access is limited to the operator.</p>
<h2>Use</h2>
<ul><li>The app may only be used to upload content the operator owns or has the right to publish.</li>
<li>Uploaded content must follow the <a href="https://www.youtube.com/t/terms">YouTube Terms of Service</a> and the
YouTube Community Guidelines. By connecting a YouTube channel you agree to the YouTube Terms of Service.</li>
<li>The app is provided as is, without warranty; the operator is responsible for the content it publishes.</li></ul>
<h2>Google data</h2><p>How Google user data is handled is described in the <a href="/privacy">Privacy Policy</a>.
Access can be revoked at any time at <a href="https://myaccount.google.com/permissions">
https://myaccount.google.com/permissions</a>.</p>
<h2>Changes</h2><p>These terms may be updated; the effective date above changes when they do.</p>
<h2>Contact</h2><p>{_contact(b)}</p>
<p class="zh">中文摘要：本应用仅供运营者本人发布自己拥有版权的内容到自己的 YouTube 频道，内容须遵守 YouTube 服务条款与社区准则。</p>"""
    return _page(b, "Terms of Service", body)
