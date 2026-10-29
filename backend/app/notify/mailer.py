"""SMTP delivery (TLS/STARTTLS with certificate verification) and optional webhook."""
from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import httpx

from ..config import get_settings
from ..security import check_public_url, redact


class MailError(RuntimeError):
    pass


def send_mail(cfg: dict, password: str | None, recipients: list[str], subject: str, body: str) -> str:
    """Returns the Message-ID.  Raises MailError on any failure."""
    if not cfg.get("host") or not recipients:
        raise MailError("SMTP 未配置主机或收件人")
    # several panels may share one mailbox: every mail names the server it came from
    s = get_settings()
    subject = f"[{s.server_tag}] {subject}"
    body = f"服务器：{s.server_tag}\n面板：{s.public_base_url}\n\n{body}"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((cfg.get("from_name") or "", cfg.get("from_addr") or cfg.get("username") or ""))
    msg["To"] = ", ".join(recipients)
    msg["Message-ID"] = make_msgid(domain=(cfg.get("from_addr") or "local").split("@")[-1])
    msg.set_content(body, charset="utf-8")
    ctx = ssl.create_default_context()
    timeout = float(cfg.get("timeout_s", 20))
    port = int(cfg.get("port") or 465)
    try:
        if cfg.get("security", "ssl") == "ssl":
            with smtplib.SMTP_SSL(cfg["host"], port, context=ctx, timeout=timeout) as s:
                if cfg.get("username"):
                    s.login(cfg["username"], password or "")
                s.send_message(msg)
        else:
            with smtplib.SMTP(cfg["host"], port, timeout=timeout) as s:
                s.ehlo()
                s.starttls(context=ctx)   # never send credentials in clear text
                s.ehlo()
                if cfg.get("username"):
                    s.login(cfg["username"], password or "")
                s.send_message(msg)
    except (smtplib.SMTPException, OSError, ssl.SSLError) as e:
        raise MailError(redact(f"{type(e).__name__}: {e}")[:300]) from e
    return msg["Message-ID"]


def send_webhook(url: str, secret: str | None, payload: dict) -> None:
    check_public_url(url, allowed_schemes=("https",))
    body = json.dumps({"server": get_settings().server_tag, **payload}, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-Signature-SHA256"] = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    with httpx.Client(timeout=15, follow_redirects=False) as c:
        r = c.post(url, content=body, headers=headers)
    if r.status_code >= 300:
        raise MailError(f"webhook HTTP {r.status_code}")
