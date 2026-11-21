"""Local uploads: one uploaded file -> one published video (real media, YouTube faked)."""
import json
import time as _time
from pathlib import Path

import pytest
from sqlalchemy import select

from .media_fixtures import make_broadcast
from .test_pipeline import FakeYT, _drain, _fake_chat

US = 1_000_000
PW = "Str0ng!Passw0rd"


@pytest.fixture(autouse=True)
def _roomy_disk(monkeypatch):
    """Uploads check free disk space; don't depend on the test machine's disk."""
    from app.api import uploads as api_up
    monkeypatch.setattr(api_up, "disk_free_gb", lambda: 100.0)


@pytest.fixture(scope="module")
def up_world(database, tmp_path_factory):
    from app import settings_store
    from app.core.template_schema import TemplateSpec
    from app.db import session_scope
    from app.models import Channel, Template, TemplateVersion
    from app.security import encrypt
    from app.youtube.client import Tokens

    d = tmp_path_factory.mktemp("uploads")
    with session_scope() as db:
        settings_store.put(db, "encode", {"preset": "ultrafast"})
        settings_store.put(db, "qc", {"speech_windows": 3, "window_s": 4, "decode_check": "sample"})
        settings_store.put(db, "youtube", {"client_id": "cid.apps.googleusercontent.com"})
        settings_store.put_secret(db, "google_client_secret", "secret")
        settings_store.put_secret(db, "ai_text_key", "sk-test-aaaaaaaaaaaa")
        settings_store.put(db, "auto_publication", True)
        ch = Channel(yt_channel_id="UC_uploads", title="アップロード", confirmed=True, auth_status="ok",
                     tokens_enc=encrypt(Tokens("at", "rt", _time.time() + 3600).to_json()),
                     publish_mode="public", publish_slots=["20:00"], daily_limit=1)
        db.add(ch)
        tpl = Template(name="横屏")
        db.add(tpl)
        db.flush()
        spec = TemplateSpec(**{
            "background": {"color": "#202020"},
            "video": {"source_width": 540, "source_height": 960,
                      "crop_source_px": {"x": 0, "y": 0, "w": 540, "h": 960},
                      "x": 656, "y": 0, "width": 608, "height": 1080},
        }).model_dump()
        tv = TemplateVersion(template_id=tpl.id, version=1, spec=spec)
        db.add(tv)
        db.flush()
        tpl.current_version_id = tv.id
        settings_store.put(db, "uploads", {"channel_id": ch.id, "template_id": tpl.id, "per_day": 2,
                                           "publish_slots": ["09:00", "21:00"], "content_tags_ja": ["タッピング"],
                                           "min_total_seconds": 10})
        ids = {"channel": ch.id, "template": tpl.id}
    ids["plain"] = make_broadcast(d / "plain.ts", 20, speech_at=[5])
    ids["talky"] = make_broadcast(d / "talky.ts", 40, speech_at=[15])
    return ids


def _upload(path, **kw):
    from app.db import session_scope
    from app.jobs import uploads as U
    from app.media.ffmpeg import ffprobe
    with session_scope() as db:
        job = U.create_upload_job(db, Path(path), ffprobe(path).duration_us, Path(path).name, **kw)
        return job.id


def _run_media():
    from app.services import worker
    while worker.media_tick():
        pass


def test_upload_as_is_keeps_frame_and_speech(up_world, monkeypatch):
    from app.db import session_scope, utcnow
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.media.ffmpeg import ffprobe
    from app.models import Job, MediaFile, Publication
    from zoneinfo import ZoneInfo

    jid = _upload(up_world["plain"], use_template=False, template_id=None, remove_speech=False, title="私の動画")
    _run_media()
    with session_scope() as db:
        job = db.get(Job, jid)
        mf = db.scalars(select(MediaFile).where(MediaFile.session_id == job.config_snapshot["upload"]["session_id"])).one()
        assert mf.status == "ok" and mf.vad_status == "skipped"     # no speech analysis requested
        job.next_run_at = utcnow()
    _drain("planner", H.handlers_for("planner"))
    _drain("render", H.handlers_for("render"))
    with session_scope() as db:
        job = db.get(Job, jid)
        assert job.stage == S.GENERATING, (job.stage, job.hold, job.error_message)
        assert len(job.output["plan"]["pieces"]) == 1
        final = job.output["final"]["path"]
        assert job.output["qc"]["speech_ratio"] is None              # speech kept on purpose, not checked
    info = ffprobe(final)
    assert (info.width, info.height) == (540, 960)                   # original frame, no template
    assert abs(info.duration_us - 20 * US) < 0.5 * US

    monkeypatch.setattr("app.ai.providers.chat_json", _fake_chat)
    yt = FakeYT()
    yt.videos.update({f"other{i}": {} for i in range(100)})   # ids must not clash with other test modules
    monkeypatch.setattr(H, "_yt_client", lambda db, ch: (yt, {"chunk_mb": 1}))
    _drain("publish", H.handlers_for("publish"))
    with session_scope() as db:
        job = db.get(Job, jid)
        assert job.stage == S.SCHEDULED, (job.stage, job.hold, job.error_message)
        assert job.title == "私の動画"
        pub = db.scalars(select(Publication).where(Publication.job_id == jid)).one()
        # the batch's "scheduled" mode publishes at its own time slots
        assert pub.publish_at.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%H:%M") in ("09:00", "21:00")
        # once published, the library file and the render are deleted automatically
        job.stage = S.PUBLISHED
        sid = job.config_snapshot["upload"]["session_id"]
        final = Path(job.output["final"]["path"])
    from app.jobs import cleanup
    cleanup.run()
    with session_scope() as db:
        mf = db.scalars(select(MediaFile).where(MediaFile.session_id == sid)).one()
        assert mf.status == "deleted" and not Path(mf.path).exists() and not final.exists()
        assert db.get(Job, jid).output.get("source_deleted_at")


def test_upload_with_template_removes_speech(up_world, monkeypatch):
    from app.core import intervals as iv
    from app.db import session_scope, utcnow
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.media.ffmpeg import ffprobe
    from app.models import Job, RangeReservation, SpeechInterval

    jid = _upload(up_world["talky"], use_template=True, template_id=up_world["template"], remove_speech=True)
    _run_media()
    with session_scope() as db:
        db.get(Job, jid).next_run_at = utcnow()
    _drain("planner", H.handlers_for("planner"))
    with session_scope() as db:
        job = db.get(Job, jid)
        assert job.stage == S.RENDERING, (job.stage, job.hold, job.error_message)
        sid = job.config_snapshot["upload"]["session_id"]
        speech = [(s.start_us, s.end_us) for s in db.scalars(select(SpeechInterval).where(SpeechInterval.session_id == sid))]
        assert iv.total(iv.intersect(speech, [(15 * US, 19 * US)])) > 2.5 * US
        pieces = [(p["start_us"], p["end_us"]) for p in job.output["plan"]["pieces"]]
        assert len(pieces) >= 2 and not iv.intersect(pieces, speech)
        total = job.output["plan"]["total_us"]
        assert 25 * US < total < 37 * US
        # the whole file stays reserved for this job (retention must not delete it)
        r = db.scalars(select(RangeReservation).where(RangeReservation.job_id == jid)).one()
        assert (r.start_us, r.state) == (0, "reserved")
    _drain("render", H.handlers_for("render"))
    with session_scope() as db:
        job = db.get(Job, jid)
        assert job.stage == S.GENERATING, (job.stage, job.hold, job.error_message)
        assert job.output["qc"]["speech_ratio"] is not None           # residual speech was checked
        final = job.output["final"]["path"]
    info = ffprobe(final)
    assert (info.width, info.height) == (1920, 1080)                 # the template's canvas
    assert abs(info.duration_us - total) < 0.5 * US


def test_upload_fails_cleanly_when_everything_is_talk(up_world):
    from app import settings_store
    from app.db import session_scope, utcnow
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.models import Job
    with session_scope() as db:
        settings_store.put(db, "uploads", {"min_total_seconds": 3600})
    try:
        jid = _upload(up_world["talky"], use_template=False, template_id=None, remove_speech=True)
    finally:
        with session_scope() as db:
            settings_store.put(db, "uploads", {"min_total_seconds": 10})
    _run_media()
    with session_scope() as db:
        db.get(Job, jid).next_run_at = utcnow()
    _drain("planner", H.handlers_for("planner"))
    with session_scope() as db:
        job = db.get(Job, jid)
        assert job.hold == S.BLOCKED and job.error_code == "upload_all_speech", (job.stage, job.hold, job.error_message)


@pytest.fixture(scope="module")
def client(database):
    from fastapi.testclient import TestClient
    from app.main import create_app
    c = TestClient(create_app())
    st = c.get("/api/v1/setup/status").json()
    if st["needs_admin"]:
        r = c.post("/api/v1/setup/admin", json={"username": "admin", "password": PW})
    else:
        r = c.post("/api/v1/auth/login", json={"username": "admin", "password": PW})
    assert r.status_code == 200, r.text
    c.headers.update({"X-CSRF-Token": r.json()["csrf_token"]})
    return c


def test_upload_api(up_world, client, tmp_path):
    """Upload into the library, publish a batch, cancel, delete."""
    r = client.put("/api/v1/uploads/settings", json={"publish_slots": ["25:00"]})
    assert r.status_code == 422
    r = client.put("/api/v1/uploads/settings", json={"bogus": 1})
    assert r.status_code == 422
    r = client.put("/api/v1/uploads/settings", json={"channel_id": None})     # clearing must work
    assert r.status_code == 200 and r.json()["settings"]["channel_id"] is None
    data = make_broadcast(tmp_path / "api.ts", 12, speech_at=[]).read_bytes()
    r = client.post("/api/v1/uploads", files={"file": ("notes.txt", b"x", "text/plain")})
    assert r.status_code == 422 and r.json()["code"] == "bad_type"
    # uploading needs no channel: it only adds to the library
    r = client.post("/api/v1/uploads", files={"file": ("夜のタッピング.ts", data, "video/mp2t")})
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    from app.services import worker
    while worker.media_tick():
        pass
    item = next(i for i in client.get("/api/v1/uploads").json()["items"] if i["id"] == sid)
    assert item["state"] == "idle" and item["file_ok"] and item["job"] is None
    th = client.get(f"/api/v1/uploads/{sid}/thumb.jpg")
    assert th.status_code == 200 and th.headers["content-type"] == "image/jpeg"
    assert client.get(f"/api/v1/uploads/{sid}/frame").headers["x-source-width"] == "540"
    body = {"ids": [sid], "privacy": "private", "title_mode": "filename", "per_day": 3, "publish_slots": ["08:00"]}
    r = client.post("/api/v1/uploads/publish", json={**body, "channel_id": 999999})
    assert r.status_code == 422 and r.json()["code"] == "not_ready"
    r = client.post("/api/v1/uploads/publish", json={**body, "channel_id": up_world["channel"], "ids": [sid, 999999]})
    assert r.status_code == 200, r.text
    res = {x["id"]: x for x in r.json()["results"]}
    assert res[sid]["ok"] and not res[999999]["ok"] and r.json()["queued"] == 1
    from app.db import session_scope
    from app.jobs import uploads as U
    from app.models import Job, MediaFile
    with session_scope() as db:
        snap = db.get(Job, res[sid]["job_id"]).config_snapshot["upload"]
        assert snap["title"] == "夜のタッピング" and snap["privacy"] == "private" and snap["per_day"] == 3
        assert db.get(Job, res[sid]["job_id"]).config_snapshot["manual"] is True     # clicked by hand
    again = client.post("/api/v1/uploads/publish", json={**body, "channel_id": up_world["channel"]}).json()
    assert again["queued"] == 0                       # already queued
    item = next(i for i in again["items"] if i["id"] == sid)
    assert item["state"] == "publishing" and item["publish"]["privacy"] == "private"
    # "做模板": a new template sized for this (portrait 540x960) video
    r = client.post("/api/v1/templates", json={"name": "from upload", "upload_id": sid})
    assert r.status_code == 200, r.text
    spec = r.json()["spec"]
    own_tid = r.json()["id"]
    assert (spec["canvas"]["width"], spec["canvas"]["height"]) == (1080, 1920)
    assert (spec["video"]["source_width"], spec["video"]["source_height"]) == (540, 960)
    # a template made for a landscape frame is refused before anything is queued
    from app.core.template_schema import default_template
    land = client.post("/api/v1/templates", json={"name": "landscape", "spec": default_template(1920, 1080)}).json()
    with session_scope() as db:
        other = U.add_library_item(db, Path(up_world["talky"]), 40 * 1_000_000, "x.ts")
        mf = db.scalars(select(MediaFile).where(MediaFile.session_id == other.id)).one()
        mf.status, mf.width, mf.height = "ok", 540, 960
        oid = other.id
    r = client.post("/api/v1/uploads/publish", json={**body, "ids": [oid], "channel_id": up_world["channel"],
                                                      "use_template": True, "template_id": land["id"]})
    bad = r.json()["results"][0]
    assert not bad["ok"] and "画面比例不同" in bad["error"], bad
    r = client.post(f"/api/v1/uploads/{sid}/cancel")
    assert r.status_code == 200 and next(i for i in r.json()["items"] if i["id"] == sid)["state"] == "idle"
    # the template made from this video is now its own; a landscape one is refused for it
    item = next(i for i in client.get("/api/v1/uploads").json()["items"] if i["id"] == sid)
    assert item["template_id"] == own_tid and item["template_source"] == "item"
    assert client.put(f"/api/v1/uploads/{sid}/template", json={"template_id": land["id"]}).status_code == 422
    # "per video" publishing uses it; without an own template the library default is used
    r = client.post("/api/v1/uploads/publish", json={**body, "channel_id": up_world["channel"], "template_mode": "item"})
    jid = r.json()["results"][0]["job_id"]
    with session_scope() as db:
        from app.models import Template
        assert db.get(Job, jid).template_version_id == db.get(Template, own_tid).current_version_id
    client.post(f"/api/v1/uploads/{sid}/cancel")
    r = client.put(f"/api/v1/uploads/{sid}/template", json={"template_id": None})
    item = next(i for i in r.json()["items"] if i["id"] == sid)
    assert item["template_source"] in ("default", "")
    client.put("/api/v1/uploads/settings", json={"template_id": up_world["template"]})
    item = next(i for i in client.get("/api/v1/uploads").json()["items"] if i["id"] == sid)
    assert item["template_source"] == "default" and item["template_name"] == "横屏"
    with session_scope() as db:
        assert db.get(Job, res[sid]["job_id"]).hold == "CANCELED"
    # the hidden upload source never shows up as a live source
    assert all(s["platform"] != "upload" for s in client.get("/api/v1/sources").json()["items"])
    r = client.delete(f"/api/v1/uploads/{sid}")
    assert r.status_code == 200 and all(i["id"] != sid for i in r.json()["items"])


def test_update_check_and_request(up_world, client, monkeypatch, tmp_path):
    import httpx
    from app.api import system as sysapi
    from app.config import get_settings

    class R:
        def __init__(self, d): self.d = d
        def raise_for_status(self): pass
        def json(self): return self.d
    monkeypatch.setattr(httpx, "get", lambda url, **kw: R({"version": "99.0.0", "sha256": "a" * 64,
                                                           "file": "asmr-autopub-99.0.0.tar.gz", "notes": "x"}))
    sysapi._latest_cache.update(at=0.0, data=None)
    run = tmp_path / "run"
    object.__setattr__(get_settings(), "host_run_dir", run)      # Settings is a frozen dataclass
    try:
        r = client.get("/api/v1/system/update?refresh=true").json()
        assert r["update_available"] and r["latest"]["version"] == "99.0.0" and not r["updater_ok"]
        assert client.post("/api/v1/system/update").status_code == 409      # no updater installed
        run.mkdir()
        (run / "updater.heartbeat").touch()
        r = client.post("/api/v1/system/update")
        assert r.status_code == 200, r.text
        assert json.loads((run / "update-request.json").read_text())["version"] == "99.0.0"
        assert client.post("/api/v1/system/update").status_code == 409      # already requested
        assert client.get("/api/v1/system/update").json()["requested"] is True
    finally:
        object.__setattr__(get_settings(), "host_run_dir", Path("/run/asmr"))
        sysapi._latest_cache.update(at=0.0, data=None)


def test_mail_names_the_server(monkeypatch):
    """Several panels share one mailbox: every mail says which server sent it."""
    from app.config import get_settings
    from app.notify import mailer
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): pass
        def send_message(self, msg): sent.append(msg)
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTP)
    s = get_settings()
    old = s.panel_name
    object.__setattr__(s, "panel_name", "user7")
    try:
        mailer.send_mail({"host": "smtp.example.com", "from_addr": "a@example.com"}, None, ["b@example.com"],
                         "[ASMR系统][错误] 任务失败", "正文")
    finally:
        object.__setattr__(s, "panel_name", old)
    host = s.public_base_url.split("://")[1].split(":")[0].split("/")[0]
    assert sent[0]["Subject"].startswith(f"[user7@{host}] [ASMR系统]")
    assert f"服务器：user7@{host}" in sent[0].get_content()


def test_library_shorts(up_world, tmp_path):
    """Daily Shorts cut from library videos: a quiet clip, rendered on a portrait template."""
    from app import settings_store
    from app.core import intervals as iv
    from app.core.template_schema import default_template
    from app.db import session_scope
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.jobs import uploads as U
    from app.media.ffmpeg import ffprobe
    from app.models import Job, MediaFile, SpeechInterval, Template, TemplateVersion
    from app.services import scheduler
    clip = make_broadcast(tmp_path / "lib_short.ts", 40, speech_at=[15])
    with session_scope() as db:
        sess = U.add_library_item(db, clip, ffprobe(clip).duration_us, "lib_short.ts")
        tpl = Template(name="Shorts 竖屏")
        db.add(tpl)
        db.flush()
        tv = TemplateVersion(template_id=tpl.id, version=1, spec=default_template(540, 960, portrait=True))
        db.add(tv)
        db.flush()
        tpl.current_version_id = tv.id
        settings_store.put(db, "auto_run", True)
        settings_store.replace(db, "library_shorts", {"enabled": True, "per_day": 1, "clip_seconds": 6,
                                                      "template_id": tpl.id, "channel_id": up_world["channel"],
                                                      "publish_slots": ["12:00"], "remove_speech": True})
        sid = sess.id
    _run_media()                                     # probe -> ok (speech detection not needed yet)
    try:
        assert scheduler.create_library_short_jobs() == 1
        assert scheduler.create_library_short_jobs() == 0          # one per day (per_day=1)
        with session_scope() as db:
            mf = db.scalars(select(MediaFile).where(MediaFile.session_id == sid)).one()
            assert mf.vad_status == "pending"                      # queued for speech detection
            jid = db.scalars(select(Job).where(Job.kind == "short", Job.source_id == mf.source_id)
                             .order_by(Job.id.desc())).first().id
        _run_media()
        _drain("planner", H.handlers_for("planner"))
        with session_scope() as db:
            job = db.get(Job, jid)
            assert job.stage == S.RENDERING, (job.stage, job.hold, job.error_message)
            p = job.output["plan"]["pieces"][0]
            assert p["end_us"] - p["start_us"] == 6 * US
            speech = [(s.start_us, s.end_us) for s in db.scalars(
                select(SpeechInterval).where(SpeechInterval.session_id == p["session_id"]))]
            assert not iv.intersect([(p["start_us"], p["end_us"])], speech)
        _drain("render", H.handlers_for("render"))
        with session_scope() as db:
            job = db.get(Job, jid)
            assert job.stage == S.GENERATING, (job.stage, job.hold, job.error_message)
            info = ffprobe(job.output["final"]["path"])
            assert (info.width, info.height) == (1080, 1920)
            job.hold = S.CANCELED
    finally:
        with session_scope() as db:
            settings_store.put(db, "auto_run", False)
            settings_store.replace(db, "library_shorts", {"enabled": False})


def test_mail_error_explains_login_problems(monkeypatch):
    """Gmail closing the connection after a bad login gets a readable reason."""
    import smtplib
    from app.notify import mailer

    class Closing:
        def __init__(self, *a, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", Closing)
    cfg = {"host": "smtp.gmail.com", "port": 465, "security": "ssl", "from_addr": "a@gmail.com"}
    with pytest.raises(mailer.MailError) as e:
        mailer.send_mail({**cfg, "username": "qiushui"}, "x", ["b@example.com"], "s", "b")
    assert "不是完整邮箱地址" in str(e.value) and "应用专用密码" in str(e.value)
    with pytest.raises(mailer.MailError) as e:
        mailer.send_mail({**cfg, "username": "a@gmail.com"}, "x", ["b@example.com"], "s", "b")
    assert "用户名或密码不被接受" in str(e.value)


def test_resumable_upload(up_world, client, tmp_path):
    """Pieces, a wrong offset (paused / reloaded page), resume by re-announcing the file, finish."""
    data = make_broadcast(tmp_path / "chunked.ts", 8, speech_at=[]).read_bytes()
    r = client.post("/api/v1/uploads/chunked", json={"filename": "chunked.ts", "size": len(data)})
    uid = r.json()["id"]
    half = len(data) // 2
    h = {"Content-Type": "application/octet-stream"}
    assert client.put(f"/api/v1/uploads/chunked/{uid}?offset=0", content=data[:half], headers=h).json()["received"] == half
    assert client.put(f"/api/v1/uploads/chunked/{uid}?offset=0", content=data[half:], headers=h).status_code == 409
    again = client.post("/api/v1/uploads/chunked", json={"filename": "chunked.ts", "size": len(data)}).json()
    assert again == {"id": uid, "received": half}                   # resume where it stopped
    assert client.post(f"/api/v1/uploads/chunked/{uid}/finish").status_code == 409   # not complete yet
    client.put(f"/api/v1/uploads/chunked/{uid}?offset={half}", content=data[half:], headers=h)
    r = client.post(f"/api/v1/uploads/chunked/{uid}/finish")
    assert r.status_code == 200, r.text
    assert any(i["id"] == r.json()["id"] for i in client.get("/api/v1/uploads").json()["items"])
    assert all(x["id"] != uid for x in client.get("/api/v1/uploads/chunked").json()["items"])
    # the same file again (once the media worker has measured it) is refused, not stored twice
    from app.db import session_scope
    from app.models import MediaFile
    with session_scope() as db:
        db.scalar(select(MediaFile).where(MediaFile.session_id == r.json()["id"])).size = len(data)
    dup = client.post("/api/v1/uploads/chunked", json={"filename": "chunked.ts", "size": len(data)})
    assert dup.status_code == 409 and "已经有这个视频" in dup.text
    # cancelling an unfinished one removes it
    uid2 = client.post("/api/v1/uploads/chunked", json={"filename": "other.mp4", "size": 10}).json()["id"]
    assert client.delete(f"/api/v1/uploads/chunked/{uid2}").status_code == 200
    assert client.post(f"/api/v1/uploads/chunked/{uid2}/finish").status_code == 404


def test_upload_refused_when_disk_low(up_world, client, monkeypatch):
    """An upload must not fill the disk: renders (and so all publishing) stop when it is full."""
    from app.api import uploads as api_up
    from app.services import scheduler
    from app.db import session_scope
    from app.models import AlertState
    gb = 1024 ** 3
    monkeypatch.setattr(api_up, "disk_free_gb", lambda: 20.0)      # floor: 10 GB min_free + 6 GB headroom
    assert client.post("/api/v1/uploads/chunked", json={"filename": "a.mp4", "size": 3 * gb}).status_code == 200
    r = client.post("/api/v1/uploads/chunked", json={"filename": "b.mp4", "size": 5 * gb})
    assert r.status_code == 507 and "磁盘空间不足" in r.text
    # a library-only panel (no live source) still gets the disk alert
    monkeypatch.setattr(scheduler, "disk_free_gb", lambda: 0.7)
    scheduler.health_checks()
    with session_scope() as db:
        st = db.get(AlertState, "disk_low:system:disk")
        assert st is not None and st.active


def test_download_from_link(up_world, client, monkeypatch, tmp_path):
    from app.jobs import downloads
    r = client.post("/api/v1/uploads/downloads", json={"urls": ["http://127.0.0.1/x.mp4"]})
    assert r.status_code == 422                                     # internal addresses are refused
    r = client.post("/api/v1/uploads/downloads", json={"urls": ["https://example.com/v.mp4"]})
    assert r.status_code == 200 and r.json()["added"] == 1
    src = make_broadcast(tmp_path / "net.ts", 6, speech_at=[])

    def fake_fetch(row_id, url, dest_dir):
        out = dest_dir / "dl_test.ts"
        out.write_bytes(src.read_bytes())
        return out, "网络上的视频"
    monkeypatch.setattr(downloads, "_fetch", fake_fetch)
    monkeypatch.setattr(downloads, "disk_free_gb", lambda: 100.0)
    assert downloads.run_one() is True
    d = client.get("/api/v1/uploads").json()
    row = next(x for x in d["downloads"] if x["url"] == "https://example.com/v.mp4")
    assert row["status"] == "done" and row["item_id"], row
    item = next(i for i in d["items"] if i["id"] == row["item_id"])
    assert item["filename"] == "网络上的视频.mp4"                    # stored as a standard MP4
    from app.db import session_scope
    from app.media.ffmpeg import ffprobe
    from app.models import MediaFile
    with session_scope() as db:
        stored = db.scalar(select(MediaFile).where(MediaFile.session_id == item["id"])).path
    info = ffprobe(stored)
    assert stored.endswith(".mp4") and (info.vcodec, info.acodec) == ("h264", "aac")
    assert downloads.run_one() is False                             # nothing left


def test_download_passes_ffmpeg_to_ytdlp(tmp_path, monkeypatch):
    """耳边: bilibili failed with "merging of multiple formats but ffmpeg is not installed":
    yt-dlp got the bare name "ffmpeg", which it treats as a path."""
    import shutil
    import yt_dlp
    from app.jobs import downloads
    seen = {}

    class FakeYDL:
        def __init__(self, opts):
            seen.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            (tmp_path / "dl_x.mp4").write_bytes(b"x")
            return {"title": "B站视频"}
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(downloads.uuid, "uuid4", lambda: type("U", (), {"hex": "x" * 32})())
    (tmp_path / "dl_xxxxxxxxxxxx.mp4").write_bytes(b"x")
    downloads._fetch(1, "https://www.bilibili.com/video/BV1J44y1J7wc/", tmp_path)
    assert seen["ffmpeg_location"] == shutil.which("ffmpeg") and seen["ffmpeg_location"]
    assert seen["format"].startswith("bv*[vcodec^=avc1]+ba[acodec^=mp4a]")
    assert seen["merge_output_format"] == "mp4" and seen["noplaylist"] is True
    assert seen["http_chunk_size"] == 10 * 1024 * 1024        # bilibili: HTTP 567 without byte ranges


def test_trim_intro_and_auto_publish(up_world, client, tmp_path):
    from app import settings_store
    from app.db import session_scope
    from app.jobs import handlers as H
    from app.jobs import uploads as U
    from app.media.ffmpeg import ffprobe
    from app.models import Job
    from app.services import scheduler
    clip = make_broadcast(tmp_path / "intro.ts", 20, speech_at=[])
    with session_scope() as db:
        sid = U.add_library_item(db, clip, ffprobe(clip).duration_us, "intro.ts").id
    _run_media()
    r = client.post("/api/v1/uploads/trim", json={"ids": [sid], "seconds": 5})
    assert next(i for i in r.json()["items"] if i["id"] == sid)["intro_s"] == 5
    assert client.post("/api/v1/uploads/trim", json={"ids": [sid], "seconds": 30}).json()["skipped"]  # longer than the video
    # auto-publish: today's share of unpublished videos is queued with the library defaults
    with session_scope() as db:
        settings_store.put(db, "auto_run", True)
        settings_store.replace(db, "uploads", {"auto_publish": True, "per_day": 50, "channel_id": up_world["channel"],
                                               "template_mode": "none", "remove_speech": False, "privacy": "private"})
    try:
        assert scheduler.create_library_publish_jobs() >= 1
        with session_scope() as db:
            mine = [j for jobs in U.item_jobs(db, [sid]).values() for j in jobs]
            assert len(mine) == 1 and mine[0].template_version_id is None
            mine[0].next_run_at = None
            jid = mine[0].id
        _drain("planner", H.handlers_for("planner"))
        with session_scope() as db:
            plan = db.get(Job, jid).output["plan"]
            assert plan["pieces"][0]["start_us"] == 5 * US                # the intro is skipped
            assert abs(plan["total_us"] - (ffprobe(clip).duration_us - 5 * US)) < US
            db.get(Job, jid).hold = "CANCELED"
    finally:
        with session_scope() as db:
            settings_store.put(db, "auto_run", False)
            settings_store.replace(db, "uploads", {"auto_publish": False, "per_day": 2})


def test_manual_publish_outside_daily_limit(up_world, client, tmp_path):
    """Videos published by hand ("发布所选") do not use up the automatic daily share, and the two
    are counted separately when picking publish days.  Auto-publish only tops the queue up to
    per_day, so a day that could not upload leaves no lasting backlog."""
    from datetime import timedelta
    from app import settings_store
    from app.db import session_scope, utcnow
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.jobs import uploads as U
    from app.media.ffmpeg import ffprobe
    from app.models import Channel, Job, Publication, RangeReservation
    from app.services import scheduler
    sids = []
    with session_scope() as db:
        for n in range(3):
            clip = make_broadcast(tmp_path / f"m{n}.ts", 12, speech_at=[])
            sids.append(U.add_library_item(db, clip, ffprobe(clip).duration_us, f"m{n}.ts").id)
    _run_media()
    with session_scope() as db:
        settings_store.put(db, "auto_run", True)
        settings_store.replace(db, "uploads", {"auto_publish": True, "per_day": 1, "channel_id": up_world["channel"],
                                               "template_mode": "none", "remove_speech": False, "privacy": "scheduled"})
        for j in db.scalars(select(Job).where(Job.kind == "upload")):
            j.hold = S.CANCELED                      # start from an empty queue today (also failed ones)
            for rr in db.scalars(select(RangeReservation).where(RangeReservation.job_id == j.id)):
                rr.state = "released"
    try:
        r = client.post("/api/v1/uploads/publish", json={"ids": [sids[0]], "channel_id": up_world["channel"],
                                                          "privacy": "scheduled", "per_day": 1})
        manual_id = r.json()["results"][0]["job_id"]
        # the hand-published video does not take today's automatic slot
        assert scheduler.create_library_publish_jobs() == 1
        assert scheduler.create_library_publish_jobs() == 0           # per_day=1 automatic
        with session_scope() as db:
            auto = db.scalars(select(Job).where(Job.kind == "upload", Job.hold.is_(None),
                                                Job.id != manual_id)).one()
            assert not S.is_manual(auto) and S.is_manual(db.get(Job, manual_id))
            auto_id = auto.id
            # publish days: a scheduled manual video does not fill the automatic day, and vice versa
            ch = db.get(Channel, up_world["channel"])
            before_m = sum(H._taken_days(db, ch, "upload", manual=True).values())
            before_a = sum(H._taken_days(db, ch, "upload", manual=False).values())   # earlier tests' videos
            when = utcnow() + timedelta(days=3)
            db.add(Publication(job_id=manual_id, channel_id=ch.id, publication_key=f"m-{manual_id}",
                               file_path="/x", file_sha256="0" * 64, file_size=1, metadata_json={},
                               status="scheduled", privacy_applied="scheduled", publish_at=when))
            db.flush()
            assert sum(H._taken_days(db, ch, "upload", manual=True).values()) == before_m + 1
            assert sum(H._taken_days(db, ch, "upload", manual=False).values()) == before_a
            db.rollback()
        # next day, yesterday's automatic video is still waiting to upload: no new one (no backlog)
        with session_scope() as db:
            db.get(Job, auto_id).created_at = utcnow() - timedelta(days=1)
        assert scheduler.create_library_publish_jobs() == 0
        # once it is uploaded, the next one is queued
        with session_scope() as db:
            db.get(Job, auto_id).stage = S.PUBLISHED
        assert scheduler.create_library_publish_jobs() == 1
    finally:
        with session_scope() as db:
            settings_store.put(db, "auto_run", False)
            settings_store.replace(db, "uploads", {"auto_publish": False, "per_day": 2})
            for j in db.scalars(select(Job).where(Job.kind == "upload", Job.hold.is_(None))):
                j.hold = S.CANCELED
                for rr in db.scalars(select(RangeReservation).where(RangeReservation.job_id == j.id)):
                    rr.state = "released"


def test_merge_library_videos(up_world, client, tmp_path, monkeypatch):
    """Several library videos -> one new library video; the old ones are deleted afterwards.
    Same format: streams copied; different frame sizes / an intro cut: re-encoded."""
    from app.db import session_scope
    from app.jobs import merges as M
    from app.jobs import uploads as U
    from app.media.ffmpeg import ffprobe
    from app.models import LibraryMerge, MediaFile, RecordingSession
    monkeypatch.setattr(M, "disk_free_gb", lambda: 100.0)

    def add(name, secs, **kw):
        clip = make_broadcast(tmp_path / name, secs, speech_at=[], **kw)
        with session_scope() as db:
            return U.add_library_item(db, clip, ffprobe(clip).duration_us, name).id

    def files(sid):
        with session_scope() as db:
            return [f.path for f in db.scalars(select(MediaFile).where(MediaFile.session_id == sid))]

    a, b = add("ma.ts", 6), add("mb.ts", 5)
    _run_media()
    old_paths = files(a) + files(b)
    assert client.post("/api/v1/uploads/merge", json={"ids": [a]}).status_code == 422      # at least two
    r = client.post("/api/v1/uploads/merge", json={"ids": [b, a], "title": "夜の合集"})
    assert r.status_code == 200, r.text
    d = r.json()
    mid = d["merge_id"]
    assert {i["id"]: i["state"] for i in d["items"]}[a] == "merging"
    row = next(m for m in d["merges"] if m["id"] == mid)
    assert row["status"] == "queued" and row["title"] == "夜の合集.mp4" and row["names"] == ["mb.ts", "ma.ts"]
    # locked while merging: no publishing, no edits, no second merge, not picked automatically
    r = client.post("/api/v1/uploads/publish", json={"ids": [a], "channel_id": up_world["channel"]})
    assert r.json()["results"][0]["ok"] is False
    assert client.delete(f"/api/v1/uploads/{a}").status_code == 409
    assert client.post("/api/v1/uploads/merge", json={"ids": [a, b]}).status_code == 422
    with session_scope() as db:
        assert db.scalar(select(RecordingSession.id).where(RecordingSession.id.in_([a, b]),
                                                           RecordingSession.status.not_in(U.GONE))) is None
    assert M.run_one() is True
    d = client.get("/api/v1/uploads").json()
    row = next(m for m in d["merges"] if m["id"] == mid)
    assert row["status"] == "done" and row["item_id"], row
    new = next(i for i in d["items"] if i["id"] == row["item_id"])
    assert new["filename"] == "夜の合集.mp4" and new["state"] == "checking" and new["intro_s"] == 0
    assert a not in {i["id"] for i in d["items"]} and b not in {i["id"] for i in d["items"]}
    assert not any(Path(p).exists() for p in old_paths)              # old files deleted
    _run_media()
    info = ffprobe(files(row["item_id"])[0])
    assert abs(info.duration_us - 11 * US) < US and (info.width, info.height) == (540, 960)

    # different frame size + an intro cut: re-encoded to the first video's frame, intro left out
    c, e = add("mc.ts", 6), add("md.ts", 4, w=360, h=640, fps=25)
    _run_media()
    client.post("/api/v1/uploads/trim", json={"ids": [c], "seconds": 2})
    mid = client.post("/api/v1/uploads/merge", json={"ids": [c, e]}).json()["merge_id"]
    assert M.run_one() is True
    with session_scope() as db:
        m = db.get(LibraryMerge, mid)
        assert m.status == "done", m.error
        assert m.title == "mc（合并2个）.mp4"
        path = db.scalar(select(MediaFile).where(MediaFile.session_id == m.session_id)).path
    info = ffprobe(path)
    assert (info.width, info.height) == (540, 960) and abs(info.duration_us - 8 * US) < US

    # a failed merge gives the videos back; retry locks them again; cancel releases them
    f, g = add("mf.ts", 3), add("mg.ts", 3)
    _run_media()
    mid = client.post("/api/v1/uploads/merge", json={"ids": [f, g]}).json()["merge_id"]

    def boom(*a, **k):
        raise M.FFmpegError("ffmpeg exited 1: broken", "", 1)
    monkeypatch.setattr(M, "run_ffmpeg", boom)
    assert M.run_one() is True
    d = client.get("/api/v1/uploads").json()
    assert next(m for m in d["merges"] if m["id"] == mid)["status"] == "failed"
    assert {i["id"]: i["state"] for i in d["items"]}[f] == "idle"
    assert all(Path(p).exists() for p in files(f) + files(g))
    d = client.post(f"/api/v1/uploads/merges/{mid}/retry").json()
    assert next(m for m in d["merges"] if m["id"] == mid)["status"] == "queued"
    assert {i["id"]: i["state"] for i in d["items"]}[g] == "merging"
    d = client.post(f"/api/v1/uploads/merges/{mid}/cancel").json()
    assert next(m for m in d["merges"] if m["id"] == mid)["status"] == "canceled"
    assert {i["id"]: i["state"] for i in d["items"]}[g] == "idle"
    assert M.run_one() is False


def test_image_edit_sends_screenshot_and_reference(tmp_path, monkeypatch):
    """Image 1 = screenshot, image 2 = reference; the prompt is sent unchanged."""
    import base64
    import httpx
    from PIL import Image
    from app.ai import providers as P
    shot, ref = tmp_path / "shot.png", tmp_path / "ref.jpg"
    Image.new("RGB", (32, 18), (10, 20, 30)).save(shot)
    Image.new("RGB", (32, 18), (200, 100, 0)).save(ref)
    seen = {}

    def handler(request):
        seen["body"] = request.content
        png = base64.b64encode(shot.read_bytes()).decode()
        return httpx.Response(200, json={"data": [{"b64_json": png}]})
    monkeypatch.setattr(P, "_client", lambda timeout: httpx.Client(transport=httpx.MockTransport(handler)))
    cfg = {"adapter": "openai_edit", "base_url": "https://api.example.com/v1", "model": "gpt-image-2"}
    P.image_edit(cfg, "sk-x", "我的提示词：图1 的人物放进图2 的风格", shot, [ref])
    body = seen["body"]
    assert body.count(b'name="image[]"') == 2 and b'filename="ref.jpg"' in body
    assert "我的提示词：图1 的人物放进图2 的风格".encode() in body and "重要".encode() not in body


def test_default_intro_trim(up_world, tmp_path):
    from app import settings_store
    from app.db import session_scope
    from app.jobs import uploads as U
    from app.media.ffmpeg import ffprobe
    clip = make_broadcast(tmp_path / "def_trim.ts", 20, speech_at=[])
    dur = ffprobe(clip).duration_us
    with session_scope() as db:
        settings_store.replace(db, "uploads", {"auto_trim": True, "trim_seconds": 7})
    try:
        with session_scope() as db:
            sid = U.add_library_item(db, clip, dur, "def_trim.ts").id
            assert U.intro_seconds(db, sid) == 7                      # new videos get the default cut
            U.set_intro(db, sid, 0)                                   # "不去片头" for this one
            U.apply_default_intro(db, sid, dur)
            assert U.intro_seconds(db, sid) == 0                      # the explicit choice wins
            U.set_intro(db, sid, 3)
            assert U.intro_seconds(db, sid) == 3
    finally:
        with session_scope() as db:
            settings_store.replace(db, "uploads", {"auto_trim": False})


def test_cover_preview(up_world, client, tmp_path, monkeypatch):
    """验证提示词: a real screenshot + exactly the typed prompt go to the image AI."""
    import io
    from PIL import Image
    from app import settings_store
    from app.ai import providers as P
    from app.db import session_scope
    from app.jobs import uploads as U
    from app.media.ffmpeg import ffprobe
    clip = make_broadcast(tmp_path / "prev.ts", 12, speech_at=[])
    with session_scope() as db:
        U.add_library_item(db, clip, ffprobe(clip).duration_us, "prev.ts")
        settings_store.put_secret(db, "ai_image_key", "sk-img-aaaaaaaaaaaa")
    seen = {}

    def fake(cfg, key, prompt, ref, extra_refs=()):
        seen.update(prompt=prompt, ref=Path(ref), refs=list(extra_refs))
        buf = io.BytesIO(); Image.new("RGB", (64, 36), (90, 40, 120)).save(buf, "PNG")
        return P.AIResult(buf.getvalue(), "req-1", 1234)
    monkeypatch.setattr(P, "image_edit", fake)
    r = client.post("/api/v1/ai/cover-preview", json={"prompt": "只要紫色背景 {content_tags}", "library": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert seen["prompt"].startswith("只要紫色背景 ") and seen["ref"].exists() and out["used_reference"] is False
    for k in ("screenshot", "ai_image", "cover"):
        assert client.get(out[k]).status_code == 200
    bad = client.post("/api/v1/ai/cover-preview", json={"prompt": "坏变量 {nope}", "library": True})
    assert bad.status_code == 422


def test_template_edits_reach_waiting_jobs(database):
    """A job pins the template version at creation; edits made while it waits for material still apply."""
    from types import SimpleNamespace
    from app.db import session_scope
    from app.jobs.handlers import refresh_template_version
    from app.models import Template, TemplateVersion
    with session_scope() as db:
        tpl = Template(name="刷新测试")
        db.add(tpl); db.flush()
        v1 = TemplateVersion(template_id=tpl.id, version=1, spec={"v": 1})
        db.add(v1); db.flush()
        tpl.current_version_id = v1.id
        job = SimpleNamespace(template_version_id=v1.id)
        assert refresh_template_version(db, job) is None and job.template_version_id == v1.id
        v2 = TemplateVersion(template_id=tpl.id, version=2, spec={"v": 2})
        db.add(v2); db.flush()
        tpl.current_version_id = v2.id                      # the user edited the template
        assert "最新版本" in refresh_template_version(db, job) and job.template_version_id == v2.id
        tpl.archived = True                                 # deleted template: keep what the job has
        job.template_version_id = v1.id
        assert refresh_template_version(db, job) is None and job.template_version_id == v1.id


def test_qwen_comfy_adapter(tmp_path, monkeypatch):
    """Self-hosted Qwen-Image: multipart images, poll with wait=false, download /media; no key needed."""
    import httpx
    from PIL import Image
    from app.ai import providers as P
    shot, ref = tmp_path / "shot.png", tmp_path / "ref.png"
    Image.new("RGB", (64, 36), (1, 2, 3)).save(shot)
    Image.new("RGB", (32, 32), (9, 9, 9)).save(ref)
    png = shot.read_bytes()
    seen = {"polls": 0}

    def handler(request):
        if request.method == "POST":
            assert request.url.path == "/api/v1/images/img2img" and "authorization" not in request.headers
            seen["body"] = request.content
            return httpx.Response(200, json={"id": "abc", "status_url": "/api/v1/jobs/abc"})
        if request.url.path == "/api/v1/jobs/abc":
            assert request.url.params["wait"] == "false"
            seen["polls"] += 1
            if seen["polls"] == 1:
                return httpx.Response(200, json={"id": "abc", "status": "running"})
            return httpx.Response(200, json={"id": "abc", "status": "success",
                                             "outputs": [{"filename": "x.png", "type": "output",
                                                          "url": "/media/x.png?subfolder=&type=output"}]})
        assert request.url.path == "/media/x.png"
        return httpx.Response(200, content=png)
    monkeypatch.setattr(P, "_client", lambda timeout: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    cfg = {"adapter": "qwen_comfy", "base_url": "https://api.example.com", "model": "", "qwen": {"steps": 9}}
    assert not P.needs_key(cfg)
    res = P.image_edit(cfg, "", "我的提示词", shot, [ref])
    body = seen["body"]
    assert res.data == png and seen["polls"] == 2
    assert body.count(b'name="images"') == 2 and "我的提示词".encode() in body and b"\r\n\r\n9\r\n" in body
    assert b'name="seed"\r\n\r\n0\r\n' not in body           # random seed, never the server's fixed 0


def test_ark_seedream_adapter(tmp_path, monkeypatch):
    """火山方舟 Seedream: JSON to /images/generations, screenshot + reference as data URIs, no watermark."""
    import base64
    import httpx
    from PIL import Image
    from app.ai import providers as P
    shot, ref = tmp_path / "shot.png", tmp_path / "ref.jpg"
    Image.new("RGB", (64, 36), (1, 2, 3)).save(shot)
    Image.new("RGB", (32, 32), (9, 9, 9)).save(ref)
    png = shot.read_bytes()
    seen = {}

    def handler(request):
        assert request.method == "POST" and request.url.path == "/api/v3/images/generations"
        assert request.headers["authorization"] == "Bearer k-123"
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"model": "m", "data": [{"url": "https://tos.example.com/a.png", "size": "2560x1440"}],
                                         "usage": {"generated_images": 1}})
    monkeypatch.setattr(P, "_client", lambda timeout: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(P, "_fetch_image", lambda url, timeout: png if url == "https://tos.example.com/a.png" else b"")
    cfg = {"adapter": "ark_seedream", "base_url": "https://ark.cn-beijing.volces.com/api/v3",
           "model": "doubao-seedream-4-0-250828", "size": "2560x1440"}
    assert P.needs_key(cfg)
    res = P.image_edit(cfg, "k-123", "我的提示词", shot, [ref])
    b = seen["body"]
    assert res.data == png and res.usage == {"generated_images": 1}
    assert b["model"] == "doubao-seedream-4-0-250828" and b["prompt"] == "我的提示词" and b["size"] == "2560x1440"
    assert b["watermark"] is False and "sequential_image_generation" not in b
    assert [u.split(",")[0] for u in b["image"]] == ["data:image/png;base64", "data:image/jpeg;base64"]
    assert base64.b64decode(b["image"][0].split(",", 1)[1]) == png


def test_resend_thumbnail(up_world, client, monkeypatch, tmp_path):
    """3.flysub: the channel was not yet allowed custom thumbnails, so the video went out with
    YouTube's own; after verifying the channel the stored cover can be sent again."""
    from PIL import Image
    from app.db import session_scope
    from app.jobs import handlers as H
    from app.jobs import uploads as U
    from app.models import Job, Publication
    from app.youtube.client import YouTubeError
    wd = tmp_path / "job_thumb"
    wd.mkdir()
    Image.new("RGB", (1280, 720), (5, 6, 7)).save(wd / "thumbnail.jpg")
    with session_scope() as db:
        src = U.upload_source(db)
        j = Job(source_id=src.id, channel_id=up_world["channel"], kind="upload", stage="PUBLISHED", config_snapshot={},
                output={}, priority=80, work_dir=str(wd))
        db.add(j)
        db.flush()
        db.add(Publication(job_id=j.id, channel_id=up_world["channel"], publication_key=f"k{j.id}", file_path="x",
                           file_sha256="0" * 64, file_size=1, metadata_json={}, video_id="vidT", thumbnail_set=True,
                           remote_status={"thumbnail_error": "permissions"}, status="published"))
        jid = j.id
    calls = []

    class YT:
        allowed = False

        def set_thumbnail(self, vid, path):
            calls.append((vid, Path(path).name))
            if not self.allowed:
                raise YouTubeError("auth", "The authenticated user doesn't have permissions", False, 403)
            return {}
    yt = YT()
    monkeypatch.setattr(H, "_yt_client", lambda db, ch: (yt, {}))
    r = client.post(f"/api/v1/jobs/{jid}/thumbnail/resend")
    assert r.status_code == 403 and "youtube.com/verify" in r.text
    yt.allowed = True
    r = client.post(f"/api/v1/jobs/{jid}/thumbnail/resend")
    assert r.status_code == 200, r.text
    assert calls == [("vidT", "thumbnail.jpg")] * 2
    with session_scope() as db:
        p = db.scalar(select(Publication).where(Publication.job_id == jid))
        assert p.thumbnail_set and "thumbnail_error" not in p.remote_status


def test_shorts_only_video(up_world, client, tmp_path):
    """A library video set to "Shorts only": never published whole; Shorts with its own length and
    template are cut from it (also with the library Shorts switch off) until its material runs out."""
    from app import settings_store
    from app.core import intervals as iv
    from app.core.template_schema import default_template
    from app.db import session_scope
    from app.jobs import cleanup
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.jobs import uploads as U
    from app.media.ffmpeg import ffprobe
    from app.models import Job, MediaFile, RecordingSession, SpeechInterval, Template, TemplateVersion
    from app.services import scheduler
    clip = make_broadcast(tmp_path / "only_shorts.ts", 40, speech_at=[15])
    with session_scope() as db:
        sess = U.add_library_item(db, clip, ffprobe(clip).duration_us, "only_shorts.ts")
        tpl = Template(name="Shorts 只发")
        db.add(tpl)
        db.flush()
        tv = TemplateVersion(template_id=tpl.id, version=1, spec=default_template(540, 960, portrait=True))
        db.add(tv)
        db.flush()
        tpl.current_version_id = tv.id
        settings_store.put(db, "auto_run", True)
        settings_store.replace(db, "library_shorts", {"enabled": False, "per_day": 10, "clip_seconds": 6,
                                                      "template_id": None, "channel_id": up_world["channel"],
                                                      "publish_slots": ["12:00"], "remove_speech": True})
        sid, tpl_id, tv_id = sess.id, tpl.id, tv.id
    _run_media()
    try:
        # no Shorts template anywhere yet: refused with a reason
        r = client.put(f"/api/v1/uploads/{sid}/mode", json={"mode": "shorts", "seconds": 12})
        assert r.status_code == 422 and "Shorts 模板" in r.text
        r = client.put(f"/api/v1/uploads/{sid}/mode", json={"mode": "shorts", "seconds": 12, "template_id": tpl_id,
                                                           "max": 0, "remove_speech": True})
        assert r.status_code == 200, r.text
        it = next(i for i in r.json()["items"] if i["id"] == sid)
        assert it["mode"] == "shorts" and it["shorts"]["seconds"] == 12 and it["shorts"]["made"] == 0
        # never published as a whole video
        r = client.post("/api/v1/uploads/publish", json={"ids": [sid], "channel_id": up_world["channel"],
                                                         "template_mode": "none"})
        res = next(x for x in r.json()["results"] if x["id"] == sid)
        assert res["ok"] is False and "只发 Shorts" in res["error"]

        jobs = []
        for _ in range(6):
            if scheduler.create_library_short_jobs() == 0:
                break
            with session_scope() as db:
                j = db.scalars(select(Job).where(Job.kind == "short").order_by(Job.id.desc())).first()
                assert j.config_snapshot["library_item"]["session_id"] == sid and j.template_version_id == tv_id
                jid = j.id
            _run_media()
            _drain("planner", H.handlers_for("planner"))
            with session_scope() as db:
                j = db.get(Job, jid)
                jobs.append((j.stage, j.hold))
                if j.hold == S.CANCELED:
                    break
                assert j.stage == S.RENDERING, (j.stage, j.hold, j.error_message)
                p = j.output["plan"]["pieces"][0]
                assert p["session_id"] == sid and p["end_us"] - p["start_us"] == 12 * US
                speech = [(s.start_us, s.end_us) for s in db.scalars(
                    select(SpeechInterval).where(SpeechInterval.session_id == sid))]
                assert not iv.intersect([(p["start_us"], p["end_us"])], speech)
        made = [x for x in jobs if x[1] != S.CANCELED]
        assert 1 <= len(made) <= 3 and jobs[-1][1] == S.CANCELED, jobs   # 40 s minus speech: a few 12 s clips
        assert scheduler.create_library_short_jobs() == 0                # finished: nothing more from it
        with session_scope() as db:
            assert db.get(RecordingSession, sid).upload_shorts["exhausted"] is True
            for j in db.scalars(select(Job).where(Job.kind == "short", Job.hold.is_(None))):
                j.hold = S.CANCELED
        cleanup.run()                                                    # finished Shorts-only video is removed
        with session_scope() as db:
            assert db.scalar(select(MediaFile).where(MediaFile.session_id == sid)).status == "deleted"
    finally:
        with session_scope() as db:
            settings_store.put(db, "auto_run", False)
            settings_store.replace(db, "library_shorts", {"enabled": False})
            for j in db.scalars(select(Job).where(Job.kind == "short", Job.hold.is_(None))):
                j.hold = S.CANCELED
