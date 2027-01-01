"""Alert lifecycle -> notification outbox (same DB transaction as the state change).

raise_alert(): first occurrence -> immediate mail; repeats inside the cooldown
only bump the counter; an unresolved alert is re-sent as a reminder every
``reminder_hours``.  resolve_alert(): one recovery mail.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings_store
from ..config import get_settings
from ..db import utcnow
from ..models import AlertState, Channel, LiveSource, NotificationOutbox
from ..security import redact

SEVERITY_LABEL = {"critical": "严重", "error": "错误", "warning": "警告", "info": "提示"}

KIND_LABEL = {
    "cookie_invalid": "直播间无法访问（登录与匿名均被拒绝）",
    "douyin_login": "抖音登录失效",
    "douyin_login_expiring": "抖音登录即将到期",
    "youtube_auth": "YouTube 授权失效",
    "record_failing": "录制持续失败",
    "job_failed": "任务失败",
    "qc_blocked": "质量检查未通过",
    "disk_low": "磁盘空间不足",
    "memory_pressure": "内存压力过高",
    "ai_blocked": "AI 调用受阻",
    "remote_unknown": "上传结果无法确认",
    "material_short": "素材不足",
    "material_discarded": "直播素材不足，已放弃这一场",
    "service_down": "后台服务停止",
    "quota": "YouTube 配额耗尽",
    "smtp_test": "测试邮件",
}

SUGGESTION = {
    "cookie_invalid": "抖音直播间：在“抖音登录”页面扫码重新登录；哔哩哔哩、虎牙：在直播源详情更新专用 Cookie。若直播间需要登录才能观看，请确认账号有权限。",
    "douyin_login": "公开直播间已自动用匿名身份继续录制。打开“抖音登录”页面扫码重新登录即可恢复原画质。",
    "douyin_login_expiring": "打开“抖音登录”页面扫码重新登录。",
    "youtube_auth": "在“频道”页面点击“重新授权”。",
    "record_failing": "检查直播源链接、Cookie 和服务器网络；系统会自动退避重试。",
    "job_failed": "在“任务”页面查看失败阶段的日志，修复原因后点击“重试”。",
    "qc_blocked": "在任务详情查看质检报告；可调低该直播源的讲话阈值或手动排除片段后重试。",
    "disk_low": "清理磁盘或缩短保留时间；空间恢复后系统自动继续。",
    "memory_pressure": "新合成已暂停；考虑升级服务器内存或降低并发。",
    "ai_blocked": "在“AI 设置”检查密钥、余额与预算；备用标题/封面已自动启用（如允许）。",
    "remote_unknown": "到 YouTube Studio 核对是否已有该视频，然后在任务页选择“已存在”或“重新上传”。",
    "quota": "等待配额在太平洋时间午夜重置，系统会自动继续。",
    "material_discarded": "无需处理，下一场直播会单独制作。如果经常不够，可以在首页“录制设置”里把每条成片时长调短，"
                          "或改成“下播后有多少做多少”；不想放弃的话，关闭“只用同一场直播的素材”。",
    "service_down": "在服务器执行 docker compose ps 检查服务状态。",
}


def _recipients(db: Session, object_type: str, object_id: str) -> list[str]:
    mail = settings_store.get(db, "mail")
    rec = list(mail.get("recipients") or [])
    try:
        if object_type == "channel":
            ch = db.get(Channel, int(object_id))
            if ch and ch.notify_emails:
                rec = list(ch.notify_emails)
        elif object_type == "source":
            src = db.get(LiveSource, int(object_id))
            if src and src.channel_id:
                ch = db.get(Channel, src.channel_id)
                if ch and ch.notify_emails:
                    rec = list(ch.notify_emails)
    except (ValueError, TypeError):
        pass
    return rec


def _fmt_local(dt) -> str:
    tz = ZoneInfo(get_settings().timezone)
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S (%Z)")


def _body(st: AlertState, kind_msg: str, extra: str = "") -> str:
    s = get_settings()
    dur = utcnow() - st.first_at
    mins = int(dur.total_seconds() // 60)
    d = st.detail or {}
    lines = [
        f"{kind_msg}",
        "",
        f"对象：{st.object_name or st.object_type + ' #' + st.object_id}",
        f"严重级别：{SEVERITY_LABEL.get(st.severity, st.severity)}",
        f"首次发生：{_fmt_local(st.first_at)}",
        f"持续时长：约 {mins} 分钟（累计 {st.count} 次）",
    ]
    if d.get("job_id"):
        lines.append(f"任务编号：#{d['job_id']}")
    if d.get("stage"):
        lines.append(f"失败阶段：{d['stage']}")
    lines += [
        f"错误摘要：{redact(st.summary)}",
        f"自动处理：{d.get('action', '已记录，系统将按策略自动重试')}",
        f"是否暂停：{'是' if d.get('paused') else '否'}",
        f"修复建议：{SUGGESTION.get(st.kind, '请登录管理页面查看详情。')}",
    ]
    if extra:
        lines += ["", extra]
    lines += ["", f"管理页面：{s.public_base_url}/#/alerts", "", "（本邮件由系统自动发送，不包含任何密钥或 Cookie。）"]
    return "\n".join(lines)


def _enqueue(db: Session, st: AlertState, kind: str, subject_prefix: str, body: str) -> None:
    rec = _recipients(db, st.object_type, st.object_id)
    subj = f"[ASMR系统][{SEVERITY_LABEL.get(st.severity, st.severity)}] {subject_prefix} - " \
           f"{st.object_name or st.object_id}: {redact(st.summary)[:60]}"
    db.add(NotificationOutbox(
        event_id=uuid.uuid4().hex, dedupe_key=st.dedupe_key, severity=st.severity, kind=kind,
        recipient_snapshot=rec, subject=subj[:250], body=body, next_retry_at=utcnow(),
        status="pending" if rec else "skipped",
        last_error=None if rec else "未配置收件人",
    ))
    st.last_notified_at = utcnow()
    st.notified_count += 1


def raise_alert(db: Session, kind: str, object_type: str, object_id: str | int, summary: str, *,
                severity: str = "error", object_name: str = "", detail: dict | None = None,
                notify: bool = True) -> AlertState:
    """Record (or bump) an active alert; enqueue mail per the dedupe policy."""
    object_id = str(object_id)
    key = f"{kind}:{object_type}:{object_id}"
    cfg = settings_store.get(db, "notify")
    cooldown = timedelta(minutes=int(cfg.get("cooldown_min", 30)))
    st = db.get(AlertState, key, with_for_update=True)
    now = utcnow()
    summary = redact(summary)[:1000]
    if st is None or not st.active:
        if st is None:
            st = AlertState(dedupe_key=key, kind=kind, object_type=object_type, object_id=object_id,
                            object_name=object_name, severity=severity, summary=summary,
                            detail=detail or {}, active=True, count=1, first_at=now, last_at=now,
                            notified_count=0)
            db.add(st)
        else:
            # re-fired after a recovery; if we mailed recently, hold off (flapping guard)
            recent = st.last_notified_at is not None and now - st.last_notified_at < cooldown
            st.active, st.count, st.first_at, st.last_at = True, 1, now, now
            st.summary, st.detail, st.severity, st.resolved_at = summary, detail or {}, severity, None
            st.acknowledged, st.notified_count, st.object_name = False, 0, object_name or st.object_name
            st.last_notified_at = None
            if recent:
                db.flush()
                return st   # remind_due() mails it once the cooldown has passed, if still active
        db.flush()
        if notify:
            _enqueue(db, st, "alert", KIND_LABEL.get(kind, kind), _body(st, KIND_LABEL.get(kind, kind)))
        return st
    # repeat of an active alert
    st.count += 1
    st.last_at = now
    st.summary = summary
    if detail:
        st.detail = {**(st.detail or {}), **detail}
    if notify and st.last_notified_at is None:
        _enqueue(db, st, "alert", KIND_LABEL.get(kind, kind), _body(st, KIND_LABEL.get(kind, kind)))
    # inside the cooldown nothing is sent; reminders are produced by remind_due()
    _ = cooldown
    return st


def resolve_alert(db: Session, kind: str, object_type: str, object_id: str | int, note: str = "") -> bool:
    key = f"{kind}:{object_type}:{object_id}"
    st = db.get(AlertState, key, with_for_update=True)
    if st is None or not st.active:
        return False
    st.active = False
    st.resolved_at = utcnow()
    if st.notified_count > 0:
        body = _body(st, f"已恢复：{KIND_LABEL.get(kind, kind)}", extra=note or "系统检测到问题已经解决，任务将自动继续。")
        rec = _recipients(db, st.object_type, st.object_id)
        db.add(NotificationOutbox(
            event_id=uuid.uuid4().hex, dedupe_key=key, severity="info", kind="recovery",
            recipient_snapshot=rec,
            subject=f"[ASMR系统][已恢复] {KIND_LABEL.get(kind, kind)} - {st.object_name or st.object_id}"[:250],
            body=body, next_retry_at=utcnow(), status="pending" if rec else "skipped",
        ))
    return True


def remind_due(db: Session) -> int:
    """Send a merged reminder for alerts unresolved for ``reminder_hours``."""
    cfg = settings_store.get(db, "notify")
    every = timedelta(hours=float(cfg.get("reminder_hours", 6)))
    cooldown = timedelta(minutes=int(cfg.get("cooldown_min", 30)))
    now = utcnow()
    n = 0
    for st in db.scalars(select(AlertState).where(AlertState.active.is_(True),
                                                  AlertState.acknowledged.is_(False)).with_for_update(skip_locked=True)):
        last = st.last_notified_at
        if last is None:
            if now - st.first_at >= cooldown:   # alert was created with notify=False earlier
                _enqueue(db, st, "alert", KIND_LABEL.get(st.kind, st.kind), _body(st, KIND_LABEL.get(st.kind, st.kind)))
                n += 1
            continue
        if now - last >= every:
            _enqueue(db, st, "reminder", "持续未解决 " + KIND_LABEL.get(st.kind, st.kind),
                     _body(st, f"提醒：{KIND_LABEL.get(st.kind, st.kind)} 仍未解决",
                           extra=f"自上次通知以来又发生 {st.count} 次（累计）。"))
            n += 1
    return n
