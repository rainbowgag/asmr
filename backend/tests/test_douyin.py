import http.server
import threading
import time
from contextlib import contextmanager
from datetime import timezone

import pytest

from app.recorder import cookies as C
from app.recorder.base import AdapterError, LiveStatus

SID_GUARD = "abc123%7C1761000000%7C5184000%7CSat%2C+20-Dec-2025+00%3A00%3A00+GMT"
LOGIN = f"ttwid=t1; sessionid=abc123; sessionid_ss=abc123; sid_guard={SID_GUARD}; passport_csrf_token=x"


def test_parse_and_expiry():
    assert C.is_logged_in_cookie(LOGIN)
    assert not C.is_logged_in_cookie("ttwid=t1")
    exp = C.login_expiry(LOGIN)
    assert exp is not None and exp.tzinfo == timezone.utc
    assert int(exp.timestamp()) == 1761000000 + 5184000


def test_normalize_formats():
    assert C.normalize_cookie("Cookie: a=1; b=2") == "a=1; b=2"
    assert C.normalize_cookie("a=1\nb=2") == "a=1; b=2"
    assert C.normalize_cookie('[{"name":"a","value":"1"},{"name":"sessionid","value":"z"}]') == "a=1; sessionid=z"


class FakeAdapter:
    def __init__(self, ok_cookies):
        self.ok = ok_cookies
        self.seen = []

    def get_live_status(self, room, cookie):
        self.seen.append(cookie)
        if cookie in self.ok:
            return LiveStatus(is_live=True, live_key="k", stream_url="https://x/s.flv")
        raise AdapterError("auth", "接口返回空内容，通常需要有效 Cookie")


def test_fallback_marks_login_invalid_and_records_anonymously(database, monkeypatch):
    from app.db import session_scope
    from app.models import AlertState, LiveSource
    monkeypatch.setattr(C, "anonymous_cookie", lambda force=False: "ttwid=anon")
    with session_scope() as db:
        C.save_login(db, LOGIN, "manual", "テスト")
        src = LiveSource(platform="douyin", room_id="555", url="u", enabled=True)
        db.add(src)
        db.flush()
        sid = src.id
        cands = C.candidates(db, src)
    assert [m for m, _ in cands] == ["account", "anonymous"]
    ad = FakeAdapter({"ttwid=anon"})
    st, mode = C.status_with_fallback(session_scope, sid, ad, "555", cands)
    assert mode == "anonymous" and st.is_live
    with session_scope() as db:
        acc = C.get_account(db)
        assert acc.status == "invalid"
        assert db.get(AlertState, "douyin_login:account:1").active
        # once invalid, the login is no longer tried
        assert [m for m, _ in C.candidates(db, db.get(LiveSource, sid))] == ["anonymous"]
        # re-login resolves the alert
        C.save_login(db, LOGIN, "qr")
        assert acc.status == "ok" and not db.get(AlertState, "douyin_login:account:1").active
    # network errors are not treated as cookie problems
    class Net:
        def get_live_status(self, room, cookie):
            raise AdapterError("network", "timeout")
    with pytest.raises(AdapterError):
        C.status_with_fallback(session_scope, sid, Net(), "555", [("account", LOGIN), ("anonymous", None)])
    with session_scope() as db:
        assert C.get_account(db).status == "ok"


def test_expiring_reminder(database, monkeypatch):
    from datetime import timedelta
    from app.db import session_scope, utcnow
    from app.models import AlertState
    monkeypatch.setattr(C, "check_login", lambda cookie, timeout=15.0: ("ok", "nick", ""))
    with session_scope() as db:
        acc = C.save_login(db, LOGIN, "qr")
        acc.expires_at = utcnow() + timedelta(days=2)
        C.daily_check(db)
        assert db.get(AlertState, "douyin_login_expiring:account:1").active
        assert acc.nickname == "nick"


# ------------------------------------------------------------ browser ---
FAKE_LOGIN_PAGE = b"""<!doctype html><html><body style="margin:0;font:20px sans-serif">
<div id="qr" style="position:absolute;left:100px;top:100px;width:200px;height:200px;background:#000;color:#fff">QR</div>
<input id="phone" style="position:absolute;left:100px;top:350px;width:300px;height:40px">
<script>
document.getElementById('qr').onclick = () => {
  const v = document.getElementById('phone').value || 'scanned';
  document.cookie = 'sessionid=' + v + '; path=/';
  document.cookie = 'sid_guard=' + v + '%7C1761000000%7C5184000%7Cx; path=/';
};
</script></body></html>"""


@contextmanager
def fake_site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(FAKE_LOGIN_PAGE)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()


def _wait(pred, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.2)
    return False


def test_host_guard():
    from app.recorder.login_browser import _host_blocked
    assert _host_blocked("http://127.0.0.1:8000/")
    assert _host_blocked("http://db:5432/")
    assert _host_blocked("http://169.254.169.254/latest/meta-data")
    assert _host_blocked("file:///etc/passwd")
    assert not _host_blocked("https://www.douyin.com/")
    assert not _host_blocked("data:image/png;base64,xx")


def test_remote_browser_login_flow(database):
    pytest.importorskip("playwright")
    from fastapi.testclient import TestClient
    from app.api import douyin as D
    from app.main import create_app
    from app.recorder import login_browser as LB

    client = TestClient(create_app())
    r = client.post("/api/v1/setup/admin", json={"username": "admin", "password": "Str0ng!Passw0rd"})
    if r.status_code == 409:
        r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Str0ng!Passw0rd"})
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    client.delete("/api/v1/douyin/account")

    with fake_site() as url:
        # the API starts sessions with the production URL; start one against the fake site instead
        s = LB.start(D._save, start_url=url, allow_local=True)
        assert _wait(lambda: s.state == "running"), s.message
        shot = client.get("/api/v1/douyin/login/screen")
        assert shot.status_code == 200 and shot.headers["content-type"] == "image/jpeg" and len(shot.content) > 1000
        # type into the field, then click the "QR" (simulates the phone confirming)
        assert client.post("/api/v1/douyin/login/input", json={"kind": "click", "x": 250, "y": 370}).status_code == 200
        assert client.post("/api/v1/douyin/login/input", json={"kind": "type", "text": "tok42"}).status_code == 200
        assert client.post("/api/v1/douyin/login/input", json={"kind": "key", "key": "Rm -rf"}).status_code == 409
        assert client.post("/api/v1/douyin/login/input", json={"kind": "click", "x": 200, "y": 200}).status_code == 200
        assert _wait(lambda: s.state == "logged_in"), (s.state, s.message)
    acc = client.get("/api/v1/douyin/account").json()
    assert acc["status"] == "ok" and acc["source"] == "qr" and "sessionid" in acc["cookie_keys"]
    assert acc["days_left"] is not None
    assert "tok42" not in str(acc)          # the cookie value itself is never returned
    assert client.get("/api/v1/douyin/login").json()["state"] == "logged_in"


def test_manual_cookie_api(database):
    from fastapi.testclient import TestClient
    from app.main import create_app
    client = TestClient(create_app())
    r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Str0ng!Passw0rd"})
    if r.status_code != 200:
        r = client.post("/api/v1/setup/admin", json={"username": "admin", "password": "Str0ng!Passw0rd"})
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    assert client.put("/api/v1/douyin/account/cookie", json={"cookie": "ttwid=only-visitor"}).status_code == 422
    r = client.put("/api/v1/douyin/account/cookie", json={"cookie": "Cookie: " + LOGIN})
    assert r.status_code == 200 and r.json()["source"] == "manual" and "abc123" not in r.text


def test_disabled_source_session_is_closed(database):
    from datetime import timedelta
    from app.db import session_scope, utcnow
    from app.models import LiveSource, RecordingSession
    from app.services.scheduler import close_stopped_sessions
    with session_scope() as db:
        s = LiveSource(platform="douyin", room_id="555000111", url="https://live.douyin.com/555000111",
                       enabled=False, state="OFFLINE")
        db.add(s)
        db.flush()
        live = LiveSource(platform="douyin", room_id="555000112", url="https://live.douyin.com/555000112",
                          enabled=True, state="RECORDING")
        db.add(live)
        db.flush()
        a = RecordingSession(source_id=s.id, live_key="k1", started_at=utcnow() - timedelta(minutes=5), status="active")
        b = RecordingSession(source_id=live.id, live_key="k2", started_at=utcnow(), status="active")
        db.add_all([a, b])
        db.flush()
        ids = (a.id, b.id)
    close_stopped_sessions()
    with session_scope() as db:
        assert db.get(RecordingSession, ids[0]).status == "ended"
        assert db.get(RecordingSession, ids[1]).status == "active"


class _FakeProc:
    def __init__(self, started_ago_s):
        self.started_at = time.time() - started_ago_s
        self._alive = True
        self.stopped = False

    def list_closed_segments(self):
        return []

    def recover_unlisted(self, last_end_us):
        return []

    def alive(self):
        return self._alive

    def returncode(self):
        return 0

    def stop_record(self, timeout=20.0):
        self.stopped = True
        self._alive = False

    def stderr_tail(self, n=2000):
        return ""


def test_record_time_limit_caps_session(database):
    from app import settings_store
    from app.db import session_scope, utcnow
    from app.models import LiveSource, RecordingSession
    from app.services.recorder import Active, Recorder
    with session_scope() as db:
        settings_store.put(db, "pipeline", {"record_max_minutes": 10})
        s = LiveSource(platform="douyin", room_id="555000199", url="https://live.douyin.com/555000199",
                       enabled=True, state="RECORDING")
        db.add(s)
        db.flush()
        sess = RecordingSession(source_id=s.id, live_key="kcap", started_at=utcnow(), status="active")
        db.add(sess)
        db.flush()
        sid, sess_id = s.id, sess.id
    rec = Recorder()
    short = _FakeProc(started_ago_s=60)
    rec.active[sid] = Active(sid, sess_id, 0, 0, short)
    rec.tick()
    assert not short.stopped and sid in rec.active
    long = _FakeProc(started_ago_s=601)
    rec.active[sid] = Active(sid, sess_id, 0, 0, long)
    rec.tick()
    assert long.stopped and sid not in rec.active
    with session_scope() as db:
        assert db.get(RecordingSession, sess_id).status == "capped"
        assert db.get(LiveSource, sid).state == "LIVE"
        settings_store.put(db, "pipeline", {"record_max_minutes": 0})


def test_daily_record_limit(database, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from app import settings_store
    from app.db import session_scope, utcnow
    from app.models import LiveSource, MediaFile, RecordingSession
    from app.services import recorder as R
    # local day = Asia/Shanghai: 2026-10-27 00:30 local is 2026-10-26 16:30 UTC
    start, nxt = R.local_day_bounds(datetime(2026, 10, 26, 16, 30, tzinfo=timezone.utc))
    assert start == datetime(2026, 10, 26, 16, 0, tzinfo=timezone.utc) and nxt - start == timedelta(days=1)
    with session_scope() as db:
        settings_store.put(db, "pipeline", {"record_daily_max_minutes": 180})
        s = LiveSource(platform="douyin", room_id="555000399", url="https://live.douyin.com/555000399",
                       enabled=True, state="RECORDING")
        db.add(s)
        db.flush()
        sess = RecordingSession(source_id=s.id, live_key="kday", started_at=utcnow(), status="active")
        up = RecordingSession(source_id=s.id, live_key="upload-x", started_at=utcnow(), status="ended",
                              is_upload=True)
        db.add_all([sess, up])
        db.flush()
        db.add(MediaFile(source_id=s.id, session_id=sess.id, run_no=0, seq=0, path="/nonexistent/d0.ts",
                         session_offset_us=0, duration_us=170 * 60 * R.US, status="ok", closed_at=utcnow()))
        # an uploaded recording does not count towards the daily limit
        db.add(MediaFile(source_id=s.id, session_id=up.id, run_no=0, seq=0, path="/nonexistent/d1.ts",
                         session_offset_us=0, duration_us=300 * 60 * R.US, status="ok", closed_at=utcnow()))
        sid, sess_id = s.id, sess.id
    monkeypatch.setattr(R, "disk_free_gb", lambda: 100.0)
    rec = R.Recorder()
    started = []
    monkeypatch.setattr(rec, "start", lambda src: started.append(src.id))
    p = R.Active(sid, sess_id, 1, 171 * 60 * R.US, _FakeProc(started_ago_s=5 * 60))
    rec.active[sid] = p
    rec.tick()
    assert not p.proc.stopped and sid in rec.active          # 170 + 5 min < 180
    p.proc.started_at -= 6 * 60
    rec.tick()
    assert p.proc.stopped and sid not in rec.active           # 170 + 11 min: today's allowance used up
    with session_scope() as db:
        assert db.get(RecordingSession, sess_id).status == "active"   # tomorrow continues this broadcast
        assert db.get(LiveSource, sid).state == "LIVE"
        db.add(MediaFile(source_id=sid, session_id=sess_id, run_no=1, seq=0, path="/nonexistent/d2.ts",
                         session_offset_us=171 * 60 * R.US, duration_us=11 * 60 * R.US, status="ok",
                         closed_at=utcnow()))
    rec.retry_at.clear()
    rec.tick()
    assert sid not in started                                 # still today: not started again
    with session_scope() as db:
        settings_store.put(db, "pipeline", {"record_daily_max_minutes": 0})
    rec.tick()
    assert sid in started                                     # limit off: records again
    with session_scope() as db:
        db.get(LiveSource, sid).enabled = False
        settings_store.put(db, "pipeline", {"record_daily_max_minutes": 180})
        # leave nothing for later tests' VAD / planning to pick up
        for f in db.scalars(select(MediaFile).where(MediaFile.source_id == sid)):
            f.status = "deleted"
        for x in db.scalars(select(RecordingSession).where(RecordingSession.source_id == sid)):
            x.status = "ended"


def test_published_sources_kept_at_most_three_days(database, tmp_path):
    from datetime import timedelta
    from sqlalchemy import select
    from app.db import session_scope, utcnow
    from app.jobs import cleanup
    from app.models import Job, LiveSource, MediaFile, RangeReservation, RecordingSession
    MIN = 60 * 1_000_000
    now = utcnow()
    with session_scope() as db:
        s = LiveSource(platform="douyin", room_id="555000499", url="https://live.douyin.com/555000499",
                       enabled=False, state="OFFLINE")
        db.add(s)
        db.flush()
        sess = RecordingSession(source_id=s.id, live_key="kret", started_at=now - timedelta(days=4),
                                ended_at=now - timedelta(days=1), status="ended")
        db.add(sess)
        db.flush()
        files = {}
        for name, start, age in (("old", 0, 4), ("new", 10, 1), ("busy", 20, 4)):
            path = tmp_path / f"{name}.ts"
            path.write_bytes(b"x" * 1000)
            mf = MediaFile(source_id=s.id, session_id=sess.id, run_no=0, seq=start, path=str(path),
                           session_offset_us=start * MIN, duration_us=10 * MIN, status="ok", vad_status="done",
                           closed_at=now - timedelta(days=age))
            db.add(mf)
            db.flush()
            files[name] = mf.id
        posted = Job(source_id=s.id, stage="SCHEDULED", config_snapshot={}, output={})       # on YouTube
        uploading = Job(source_id=s.id, stage="UPLOADING", config_snapshot={}, output={})    # not yet
        db.add_all([posted, uploading])
        db.flush()
        db.add_all([RangeReservation(job_id=posted.id, source_id=s.id, session_id=sess.id, start_us=0,
                                     end_us=20 * MIN, timeline_order=0, state="consumed"),
                    RangeReservation(job_id=uploading.id, source_id=s.id, session_id=sess.id, start_us=20 * MIN,
                                     end_us=30 * MIN, timeline_order=0, state="consumed")])
        jobs = (posted.id, uploading.id)
    cleanup.run()
    with session_scope() as db:
        st = {k: db.get(MediaFile, v).status for k, v in files.items()}
        assert st == {"old": "deleted", "new": "ok", "busy": "ok"}, st
        assert not (tmp_path / "old.ts").exists() and (tmp_path / "new.ts").exists()
        # later tests expect no other jobs in the database
        for r in db.scalars(select(RangeReservation).where(RangeReservation.job_id.in_(jobs))):
            db.delete(r)
        db.flush()
        for j in jobs:
            db.delete(db.get(Job, j))
        for v in files.values():
            db.get(MediaFile, v).status = "deleted"


def test_record_window_hours():
    from datetime import datetime, timezone
    from app.services.recorder import in_record_window
    def at(h, m=0):   # Asia/Shanghai = UTC+8
        return datetime(2026, 10, 27, (h - 8) % 24, m, tzinfo=timezone.utc)
    assert in_record_window({"record_mode": "always"}, at(3))
    w = {"record_mode": "window", "record_window_start": "20:00"}
    assert in_record_window(w, at(20)) and in_record_window(w, at(23, 59))
    assert not in_record_window(w, at(19, 59)) and not in_record_window(w, at(0)) and not in_record_window(w, at(12))


def test_window_mode_does_not_cut_running_recording(database, monkeypatch):
    from app import settings_store
    from app.db import session_scope, utcnow
    from app.models import LiveSource, RecordingSession
    from app.services import recorder as R
    with session_scope() as db:
        settings_store.put(db, "pipeline", {"record_mode": "window", "record_window_start": "20:00"})
        s = LiveSource(platform="douyin", room_id="555000299", url="https://live.douyin.com/555000299",
                       enabled=True, state="RECORDING")
        other = LiveSource(platform="douyin", room_id="555000298", url="https://live.douyin.com/555000298",
                           enabled=True, state="LIVE")
        db.add_all([s, other])
        db.flush()
        sess = RecordingSession(source_id=s.id, live_key="kwin", started_at=utcnow(), status="active")
        db.add(sess)
        db.flush()
        sid, oid, sess_id = s.id, other.id, sess.id
    monkeypatch.setattr(R, "in_record_window", lambda pipe, now=None: False)   # e.g. 00:30, before 20:00
    rec = R.Recorder()
    p = _FakeProc(started_ago_s=60)
    rec.active[sid] = R.Active(sid, sess_id, 0, 0, p)
    started = []
    monkeypatch.setattr(rec, "start", lambda src: started.append(src.id))
    monkeypatch.setattr(R, "disk_free_gb", lambda: 100.0)
    rec.tick()
    assert not p.stopped and sid in rec.active        # past midnight: keeps recording
    assert oid not in started                         # a new broadcast before 20:00 is not recorded
    del rec.active[sid]                               # recorder restarted: the interrupted one resumes
    rec.tick()
    assert sid in started and oid not in started
    with session_scope() as db:
        for x in (sid, oid):
            db.get(LiveSource, x).enabled = False
        settings_store.put(db, "pipeline", {"record_mode": "always"})
