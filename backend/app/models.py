"""Persistent model.  The database is the single source of truth for state."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, String, Text,
    UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, utcnow

JSON = JSONB


def _ts(nullable: bool = True, default: bool = False):
    if default:
        return mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    return mapped_column(DateTime(timezone=True), nullable=nullable)


# ----------------------------------------------------------------- auth ---
class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = _ts(default=True)
    last_login_at: Mapped[datetime | None] = _ts()


class WebSession(Base):
    __tablename__ = "web_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = _ts(default=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(String(64))


class LoginAttempt(Base):
    __tablename__ = "login_attempts"
    id: Mapped[int] = mapped_column(primary_key=True)
    ip: Mapped[str] = mapped_column(String(64), index=True)
    at: Mapped[datetime] = _ts(default=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)


class OAuthState(Base):
    __tablename__ = "oauth_states"
    state: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = _ts(default=True)
    purpose: Mapped[str] = mapped_column(String(32), default="youtube")
    channel_pk: Mapped[int | None] = mapped_column(Integer)


# ------------------------------------------------------------- settings ---
class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[datetime] = _ts(default=True)


class Secret(Base):
    """Encrypted secrets that do not belong to a specific row (AI keys, SMTP password)."""
    __tablename__ = "secrets"
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = _ts(default=True)


# --------------------------------------------------------------- assets ---
class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))   # background|sticker|font|video|thumbnail|frame
    filename: Mapped[str] = mapped_column(String(255))
    path: Mapped[str] = mapped_column(String(512))
    mime: Mapped[str] = mapped_column(String(64))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    has_alpha: Mapped[bool] = mapped_column(Boolean, default=False)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger)     # audio assets
    created_at: Mapped[datetime] = _ts(default=True)
    deleted_at: Mapped[datetime | None] = _ts()


# ------------------------------------------------------------ templates ---
class Template(Base):
    __tablename__ = "templates"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    current_version_id: Mapped[int | None] = mapped_column(Integer)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _ts(default=True)


class TemplateVersion(Base):
    __tablename__ = "template_versions"
    __table_args__ = (UniqueConstraint("template_id", "version"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    template_id: Mapped[int] = mapped_column(ForeignKey("templates.id"))
    version: Mapped[int] = mapped_column(Integer)
    spec: Mapped[dict] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = _ts(default=True)


# ------------------------------------------------------------- channels ---
class Channel(Base):
    __tablename__ = "channels"
    id: Mapped[int] = mapped_column(primary_key=True)
    yt_channel_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    tokens_enc: Mapped[str | None] = mapped_column(Text)
    auth_status: Mapped[str] = mapped_column(String(32), default="unauthorized")  # ok|unauthorized|AUTH_REQUIRED
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai")
    publish_mode: Mapped[str] = mapped_column(String(16), default="private")  # public|scheduled|private
    publish_slots: Mapped[list] = mapped_column(JSON, default=lambda: ["20:00"])
    daily_limit: Mapped[int] = mapped_column(Integer, default=1)
    category_id: Mapped[str] = mapped_column(String(8), default="22")
    description_template: Mapped[str] = mapped_column(Text, default="")
    default_tags: Mapped[list] = mapped_column(JSON, default=list)
    notify_emails: Mapped[list] = mapped_column(JSON, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _ts(default=True)


# --------------------------------------------------------- live sources ---
class LiveSource(Base):
    __tablename__ = "live_sources"
    __table_args__ = (UniqueConstraint("platform", "room_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), default="douyin")
    room_id: Mapped[str] = mapped_column(String(64))          # stable web_rid
    url: Mapped[str] = mapped_column(String(512))
    display_name: Mapped[str] = mapped_column(String(255), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[list] = mapped_column(JSON, default=list)            # free labels for the UI
    content_tags_ja: Mapped[list] = mapped_column(JSON, default=list)  # real trigger-sound tags
    content_tags_en: Mapped[list] = mapped_column(JSON, default=list)
    description: Mapped[str] = mapped_column(Text, default="")         # 内容简介 for AI
    adapter: Mapped[str] = mapped_column(String(32), default="douyin_web")
    adapter_config: Mapped[dict] = mapped_column(JSON, default=dict)
    cookie_enc: Mapped[str | None] = mapped_column(Text)
    cookie_status: Mapped[str] = mapped_column(String(32), default="unset")  # unset|ok|invalid|unknown
    use_account: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"))
    short_template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"))   # portrait, for Shorts
    channel_id: Mapped[int | None] = mapped_column(ForeignKey("channels.id"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    state: Mapped[str] = mapped_column(String(32), default="OFFLINE")  # OFFLINE|LIVE|RECORDING|AUTH_REQUIRED|PAUSED
    check_interval_s: Mapped[int] = mapped_column(Integer, default=60)
    next_check_at: Mapped[datetime | None] = _ts()
    last_check_at: Mapped[datetime | None] = _ts()
    last_live_at: Mapped[datetime | None] = _ts()
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    live_info: Mapped[dict] = mapped_column(JSON, default=dict)  # last resolver output (no secrets)
    vad_threshold: Mapped[float] = mapped_column(Float, default=0.5)
    qc_speech_ratio: Mapped[float] = mapped_column(Float, default=0.02)
    # False: talking stays in -- material is picked without cutting speech and QC skips the speech check
    remove_speech: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = _ts(default=True)
    deleted_at: Mapped[datetime | None] = _ts()      # soft delete keeps job / title history


class RecordingSession(Base):
    """One live broadcast of a source (may contain several recorder runs)."""
    __tablename__ = "recording_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("live_sources.id"), index=True)
    live_key: Mapped[str] = mapped_column(String(128))   # platform live/room session id
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = _ts()
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|ended
    run_count: Mapped[int] = mapped_column(Integer, default=0)
    is_upload: Mapped[bool] = mapped_column(Boolean, default=False)   # local file upload
    title: Mapped[str] = mapped_column(String(255), default="")
    # local library: the template made / chosen for this video (None: the library default)
    upload_template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id", ondelete="SET NULL"))
    # local library: "full" = published as a whole video, "shorts" = only Shorts are cut from it
    upload_mode: Mapped[str] = mapped_column(String(16), default="full", server_default="full")
    # Shorts-only options: {"seconds": 30, "template_id": 5, "max": 0 (no limit), "remove_speech": true}
    upload_shorts: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")


class MediaFile(Base):
    __tablename__ = "media_files"
    __table_args__ = (UniqueConstraint("session_id", "run_no", "seq"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("live_sources.id"), index=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("recording_sessions.id"), index=True)
    run_no: Mapped[int] = mapped_column(Integer)          # continuity group; a new run = after a gap
    seq: Mapped[int] = mapped_column(Integer)
    path: Mapped[str] = mapped_column(String(512))
    session_offset_us: Mapped[int] = mapped_column(BigInteger)  # where this file starts on the session timeline
    duration_us: Mapped[int | None] = mapped_column(BigInteger)
    size: Mapped[int | None] = mapped_column(BigInteger)
    sha256: Mapped[str | None] = mapped_column(String(64))
    probe_json: Mapped[dict | None] = mapped_column(JSON)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    audio_channels: Mapped[int | None] = mapped_column(Integer)
    gap_before: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="recording")  # recording|closed|ok|bad|deleted
    vad_status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|done|failed|skipped
    vad_attempts: Mapped[int] = mapped_column(Integer, default=0)
    vad_error: Mapped[str | None] = mapped_column(Text)
    vad_state: Mapped[bytes | None] = mapped_column(LargeBinary)   # model state at end of file
    vad_model: Mapped[str | None] = mapped_column(String(64))
    vad_config_hash: Mapped[str | None] = mapped_column(String(64))
    closed_at: Mapped[datetime | None] = _ts()
    created_at: Mapped[datetime] = _ts(default=True)
    deleted_at: Mapped[datetime | None] = _ts()


Index("ix_media_vad_pending", MediaFile.vad_status, MediaFile.status)


class SpeechInterval(Base):
    __tablename__ = "speech_intervals"
    id: Mapped[int] = mapped_column(primary_key=True)
    media_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[int] = mapped_column(Integer, index=True)
    start_us: Mapped[int] = mapped_column(BigInteger)   # session timeline
    end_us: Mapped[int] = mapped_column(BigInteger)
    confidence: Mapped[float] = mapped_column(Float)


class Exclusion(Base):
    """Damaged or manually excluded spans (session timeline)."""
    __tablename__ = "exclusions"
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("recording_sessions.id"), index=True)
    start_us: Mapped[int] = mapped_column(BigInteger)
    end_us: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(String(64))   # manual|damaged|qc_speech
    created_at: Mapped[datetime] = _ts(default=True)


class LibraryDownload(Base):
    """A video fetched from a link into the local library (worker-download)."""
    __tablename__ = "library_downloads"
    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(2000))
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)  # queued|downloading|done|failed|canceled
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    downloaded_bytes: Mapped[int | None] = mapped_column(BigInteger)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger)
    title: Mapped[str] = mapped_column(String(255), default="")
    error: Mapped[str | None] = mapped_column(Text)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("recording_sessions.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=True)
    updated_at: Mapped[datetime] = _ts(default=True)


class LibraryMerge(Base):
    """Several library videos joined into one new library video (worker-download).
    The source videos are locked (session status "merging") until it finishes;
    on success they are deleted, on failure / cancel they go back to the library."""
    __tablename__ = "library_merges"
    id: Mapped[int] = mapped_column(primary_key=True)
    item_ids: Mapped[list] = mapped_column(JSON, default=list)      # in playing order
    names: Mapped[list] = mapped_column(JSON, default=list)         # their file names, for the list
    title: Mapped[str] = mapped_column(String(255), default="")     # file name of the new video
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)  # queued|merging|done|failed|canceled
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str | None] = mapped_column(Text)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("recording_sessions.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=True)
    updated_at: Mapped[datetime] = _ts(default=True)


# ------------------------------------------------------------------ jobs ---
class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("live_sources.id"), index=True)
    channel_id: Mapped[int | None] = mapped_column(ForeignKey("channels.id"))
    kind: Mapped[str] = mapped_column(String(16), default="long", server_default="long", index=True)  # long|short
    stage: Mapped[str] = mapped_column(String(32), default="WAITING_MATERIAL")
    hold: Mapped[str | None] = mapped_column(String(32))   # RETRY_WAIT|BLOCKED|FAILED|CANCELED|UNKNOWN_REMOTE_RESULT
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    replan_count: Mapped[int] = mapped_column(Integer, default=0)
    next_run_at: Mapped[datetime | None] = _ts()
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_until: Mapped[datetime | None] = _ts()
    heartbeat_at: Mapped[datetime | None] = _ts()
    priority: Mapped[int] = mapped_column(Integer, default=100)
    config_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    template_version_id: Mapped[int | None] = mapped_column(ForeignKey("template_versions.id"))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    manual_redo: Mapped[bool] = mapped_column(Boolean, default=False)
    work_dir: Mapped[str | None] = mapped_column(String(512))
    output: Mapped[dict] = mapped_column(JSON, default=dict)   # completion evidence per stage
    title: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = _ts(default=True)
    updated_at: Mapped[datetime] = _ts(default=True)

    @property
    def status(self) -> str:
        return self.hold or self.stage


Index("ix_jobs_claim", Job.stage, Job.hold, Job.next_run_at)


class JobStep(Base):
    __tablename__ = "job_steps"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    stage: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16))   # running|ok|error|retry|blocked
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = _ts(default=True)
    finished_at: Mapped[datetime | None] = _ts()
    duration_s: Mapped[float | None] = mapped_column(Float)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)


class RangeReservation(Base):
    """Material reserved/consumed by a job.  A GiST exclusion constraint
    (created in the migration) forbids overlapping active reservations."""
    __tablename__ = "range_reservations"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), index=True)
    source_id: Mapped[int] = mapped_column(Integer)
    session_id: Mapped[int] = mapped_column(Integer, index=True)
    start_us: Mapped[int] = mapped_column(BigInteger)
    end_us: Mapped[int] = mapped_column(BigInteger)
    timeline_order: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16), default="reserved")  # reserved|consumed|released
    created_at: Mapped[datetime] = _ts(default=True)


class Publication(Base):
    __tablename__ = "publications"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), unique=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id"))
    publication_key: Mapped[str] = mapped_column(String(64), unique=True)
    file_path: Mapped[str] = mapped_column(String(512))
    file_sha256: Mapped[str] = mapped_column(String(64))
    file_size: Mapped[int] = mapped_column(BigInteger)
    metadata_json: Mapped[dict] = mapped_column(JSON)
    session_url_enc: Mapped[str | None] = mapped_column(Text)
    session_created_at: Mapped[datetime | None] = _ts()
    confirmed_offset: Mapped[int] = mapped_column(BigInteger, default=0)
    video_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    thumbnail_set: Mapped[bool] = mapped_column(Boolean, default=False)
    privacy_applied: Mapped[str | None] = mapped_column(String(16))
    publish_at: Mapped[datetime | None] = _ts()
    published_at: Mapped[datetime | None] = _ts()
    remote_status: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(32), default="intent")
    created_at: Mapped[datetime] = _ts(default=True)
    updated_at: Mapped[datetime] = _ts(default=True)


class TitleRecord(Base):
    __tablename__ = "title_records"
    __table_args__ = (UniqueConstraint("channel_id", "normalized"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(Integer, index=True)
    job_id: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(255))
    normalized: Mapped[str] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(16), default="ai")  # ai|fallback|manual|import
    created_at: Mapped[datetime] = _ts(default=True)


class AIRequest(Base):
    __tablename__ = "ai_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int | None] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(16))   # text|image|test
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    prompt_version: Mapped[str] = mapped_column(String(64), default="")
    request_id: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    result_path: Mapped[str | None] = mapped_column(String(512))
    result_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _ts(default=True)


# ---------------------------------------------------------- notification ---
class NotificationOutbox(Base):
    __tablename__ = "notification_outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    dedupe_key: Mapped[str] = mapped_column(String(255), index=True)
    severity: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16), default="alert")  # alert|recovery|reminder|test|digest
    recipient_snapshot: Mapped[list] = mapped_column(JSON, default=list)
    subject: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = _ts()
    sent_at: Mapped[datetime | None] = _ts()
    last_error: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|sent|failed|skipped
    created_at: Mapped[datetime] = _ts(default=True)


class AlertState(Base):
    __tablename__ = "alert_states"
    dedupe_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64))
    object_type: Mapped[str] = mapped_column(String(32))
    object_id: Mapped[str] = mapped_column(String(64))
    object_name: Mapped[str] = mapped_column(String(255), default="")
    severity: Mapped[str] = mapped_column(String(16))
    summary: Mapped[str] = mapped_column(Text)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_at: Mapped[datetime] = _ts(default=True)
    last_at: Mapped[datetime] = _ts(default=True)
    last_notified_at: Mapped[datetime | None] = _ts()
    notified_count: Mapped[int] = mapped_column(Integer, default=0)
    resolved_at: Mapped[datetime | None] = _ts()
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(64))
    object_type: Mapped[str] = mapped_column(String(32))
    object_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    diff: Mapped[dict] = mapped_column(JSON, default=dict)
    at: Mapped[datetime] = _ts(default=True)


class ServiceHeartbeat(Base):
    __tablename__ = "service_heartbeats"
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    at: Mapped[datetime] = _ts(default=True)
    info: Mapped[dict] = mapped_column(JSON, default=dict)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(128))
    status_code: Mapped[int] = mapped_column(Integer)
    response: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = _ts(default=True)


class DouyinAccount(Base):
    """The Douyin login used for recording (one shared account; id=1)."""
    __tablename__ = "douyin_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    nickname: Mapped[str] = mapped_column(String(255), default="")
    cookie_enc: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="unset")  # unset|ok|unknown|invalid
    source: Mapped[str] = mapped_column(String(16), default="")       # qr|manual
    expires_at: Mapped[datetime | None] = _ts()
    logged_in_at: Mapped[datetime | None] = _ts()
    last_check_at: Mapped[datetime | None] = _ts()
    last_ok_at: Mapped[datetime | None] = _ts()
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = _ts(default=True)
