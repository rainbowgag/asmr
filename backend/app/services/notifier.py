"""notifier: delivers the notification outbox (SMTP, optional webhook backup)."""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import or_, select

from .. import settings_store
from ..db import session_scope, utcnow
from ..models import NotificationOutbox
from ..notify.mailer import MailError, send_mail, send_webhook
from .base import install_signals, loop, setup_logging

log = logging.getLogger("notifier")
MAX_ATTEMPTS = 5


def send_one() -> bool:
    now = utcnow()
    with session_scope() as db:
        msg = db.scalars(select(NotificationOutbox).where(
            NotificationOutbox.status == "pending",
            or_(NotificationOutbox.next_retry_at.is_(None), NotificationOutbox.next_retry_at <= now))
            .order_by(NotificationOutbox.id).limit(1).with_for_update(skip_locked=True)).first()
        if msg is None:
            return False
        mail_cfg = settings_store.get(db, "mail")
        notify_cfg = settings_store.get(db, "notify")
        pwd = settings_store.get_secret(db, "smtp_password")
        hook_secret = settings_store.get_secret(db, "webhook_secret")
        mid, rec, subj, body, sev, kind = msg.id, list(msg.recipient_snapshot or []), msg.subject, msg.body, \
            msg.severity, msg.kind
        attempts = msg.attempts
        # claim it: push next_retry_at forward so a parallel notifier does not double send
        msg.next_retry_at = now + timedelta(minutes=10)
    err = None
    sent_any = False
    if mail_cfg.get("enabled") or kind == "test":
        try:
            send_mail(mail_cfg, pwd, rec, subj, body)
            sent_any = True
        except MailError as e:
            err = str(e)
    else:
        err = "邮件通知未启用"
    hook = notify_cfg.get("webhook_url")
    if hook and kind != "test":
        try:
            send_webhook(hook, hook_secret, {"subject": subj, "severity": sev, "kind": kind, "body": body})
            sent_any = sent_any or not mail_cfg.get("enabled")
        except Exception as e:  # noqa: BLE001
            err = (err + " | " if err else "") + f"webhook: {e}"
    with session_scope() as db:
        m = db.get(NotificationOutbox, mid)
        m.attempts = attempts + 1
        if sent_any:
            m.status, m.sent_at, m.last_error = "sent", utcnow(), err
        elif not mail_cfg.get("enabled") and not hook and kind != "test":
            m.status, m.last_error = "skipped", err
        elif m.attempts >= MAX_ATTEMPTS:
            m.status, m.last_error = "failed", err
        else:
            m.last_error = err
            m.next_retry_at = utcnow() + timedelta(seconds=min(3600, 60 * 2 ** m.attempts))
    if err:
        log.warning("notification %s: %s", mid, err)
    return True


def main() -> None:
    setup_logging("notifier")
    install_signals()
    loop("notifier", send_one, idle_s=5)
