import json
import time

from app.recorder.douyin import DouyinWebAdapter
from app.recorder.process import RecordingProcess

from .media_fixtures import make_broadcast


def test_segment_muxer_close_signal(tmp_path):
    src = make_broadcast(tmp_path / "live.ts", 25, speech_at=[])
    rp = RecordingProcess(tmp_path / "run_000", str(src), {}, segment_seconds=10)
    rp.start_record()
    deadline = time.time() + 60
    while rp.alive() and time.time() < deadline:
        time.sleep(0.2)
    segs = rp.list_closed_segments()
    assert [s.seq for s in segs] == [0, 1, 2]
    assert segs[0].start_us == 0
    assert abs(segs[1].start_us - segs[0].end_us) < 100_000          # contiguous
    assert abs(segs[-1].end_us - 25_000_000) < 600_000
    assert rp.list_closed_segments() == []                           # each reported once
    assert rp.recover_unlisted(segs[-1].end_us) == []                # nothing orphaned


def test_broadcast_end_404s_raise_no_lasting_alert(monkeypatch):
    """6.ylove.cc 2026-12-21: after a 4-hour run the broadcast ended, Douyin still reported the
    room live for ~7 minutes with a stream URL that answered 404.  That must not raise
    "recording failing"; an alert raised for real failures ends once the room is offline."""
    from contextlib import contextmanager
    from app.services import recorder as R

    raised, resolved = [], []

    @contextmanager
    def fake_scope():
        yield object()

    monkeypatch.setattr(R, "session_scope", fake_scope)
    monkeypatch.setattr(R.settings_store, "get", lambda db, key: {})
    monkeypatch.setattr(R.alerts, "raise_alert", lambda db, kind, ot, oid, *a, **k: raised.append((kind, oid)))
    monkeypatch.setattr(R.alerts, "resolve_alert", lambda db, kind, ot, oid, **k: resolved.append((kind, oid)) or True)

    rec = R.Recorder()
    rec.ended_at[2] = time.time() - 60          # a long run ended a minute ago
    for _ in range(4):
        rec._record_failure(2, "src", "录制进程退出 (code 1)：Server returned 404 Not Found")
    assert raised == [] and rec.retry_at[2] > time.time()       # backoff, but no alert
    assert 2 not in rec.alerted

    rec.ended_at[2] = time.time() - R.END_GRACE_S - 1           # long after: real failures alert
    for _ in range(3):
        rec._record_failure(2, "src", "录制进程退出 (code 1)：Server returned 404 Not Found")
    assert raised and raised[-1] == ("record_failing", 2) and 2 in rec.alerted

    rec._resolve_offline_alerts({2: ("LIVE", True, "src")})     # still live: alert stays
    assert resolved == []
    rec._resolve_offline_alerts({2: ("OFFLINE", True, "src")})  # room offline: alert over
    assert resolved == [("record_failing", 2)] and 2 not in rec.alerted and 2 not in rec.fail_times


def test_unreachable_stream_node_is_retried_soon(database, monkeypatch, tmp_path):
    """8.ylove.cc 2026-12-29: Douyin's stream host pointed at unreachable nodes; the growing delay
    (up to 5 minutes) cost 11 minutes, and the alert stayed while the recording ran again."""
    from app.db import session_scope
    from app.models import AlertState, LiveSource, RecordingSession, utcnow
    from app.services import recorder as R
    from sqlalchemy import select

    class Proc:
        def __init__(self, alive, ran_s, err=""):
            self._alive, self.started_at, self.err = alive, time.time() - ran_s, err

        def alive(self): return self._alive
        def returncode(self): return None if self._alive else 1
        def stderr_tail(self, n): return self.err[-n:]
        def list_closed_segments(self): return []
        def recover_unlisted(self, _): return []
        def stop_record(self): self._alive = False

    monkeypatch.setattr(R, "disk_free_gb", lambda: 100.0)
    with session_scope() as db:
        s = LiveSource(platform="douyin", room_id="555000810", url="https://live.douyin.com/555000810",
                       enabled=True, state="RECORDING")
        db.add(s)
        db.flush()
        sess = RecordingSession(source_id=s.id, live_key="k", started_at=utcnow(), status="active", run_count=1)
        db.add(sess)
        db.flush()
        sid, sess_id = s.id, sess.id
    rec = R.Recorder()
    monkeypatch.setattr(rec, "start", lambda src: None)

    def alert_active():
        with session_scope() as db:
            return db.scalar(select(AlertState.active).where(AlertState.dedupe_key == f"record_failing:source:{sid}"))

    def fail(err):
        rec.active[sid] = R.Active(sid, sess_id, 0, 0, Proc(False, 5, err))
        rec.tick()
        return rec.retry_at[sid] - time.time()
    try:
        unreachable = ("[tcp @ 0x1] Connection to tcp://pull-x.example.com:80 failed: Connection timed out\n"
                       "http://pull-x.example.com/a.flv: Connection timed out\n")
        waits = [fail(unreachable) for _ in range(7)]
        assert waits[0] < 11 and max(waits) <= 60 and alert_active()
        assert fail("Server returned 404 Not Found\n") > 200           # other failures still back off
        rec.active[sid] = R.Active(sid, sess_id, 1, 0, Proc(True, 60))
        rec.tick()
        assert alert_active()                                          # not proven yet
        rec.active[sid].proc.started_at -= 100
        rec.tick()
        assert not alert_active() and sid in rec.active and sid not in rec.fail_times
    finally:
        with session_scope() as db:
            db.delete(db.get(RecordingSession, sess_id))
            db.flush()
            db.delete(db.get(LiveSource, sid))


def test_flv_connection_loss_ends_the_run(tmp_path):
    """4.flysub.org 2026-12-31: FFmpeg reconnected inside one run, the new connection's timestamps
    were hours away and almost everything after it was dropped.  A broken FLV connection must end
    the run (one request only) and keep what was recorded."""
    import http.server
    import subprocess
    import threading
    src = make_broadcast(tmp_path / "live.ts", 20, speech_at=[])
    flv = tmp_path / "live.flv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c", "copy", "-bsf:a", "aac_adtstoasc",
                    str(flv)], check=True)
    data, hits = flv.read_bytes(), []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(data) * 10))      # closed long before the end
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        rp = RecordingProcess(tmp_path / "run_000", f"http://127.0.0.1:{srv.server_address[1]}/a.flv?sign=1", {}, 10)
        rp.start_record()
        deadline = time.time() + 30
        while rp.alive() and time.time() < deadline:
            time.sleep(0.2)
        assert not rp.alive() and len(hits) == 1, (hits, rp.stderr_tail())
        assert abs(sum(s.end_us - s.start_us for s in rp.list_closed_segments()) - 20_000_000) < 1_000_000
        assert "-reconnect" in RecordingProcess(tmp_path, "https://x.example.com/index.m3u8?a=1", {}).build_args()
    finally:
        rp.stop_record()
        srv.shutdown()


def test_dropped_connection_is_resumed_quickly(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from app.services import recorder as R

    src = SimpleNamespace(id=5, state="RECORDING", enabled=True, display_name="s", next_check_at=None)

    class DB:
        def scalars(self, _): return [src]
        def get(self, *_): return src

    @contextmanager
    def scope():
        yield DB()
    monkeypatch.setattr(R, "session_scope", scope)
    monkeypatch.setattr(R.settings_store, "get", lambda db, key: {"record_fail_threshold": 99, "record_fail_minutes": 999})
    monkeypatch.setattr(R, "disk_free_gb", lambda: 100.0)
    monkeypatch.setattr(R.alerts, "resolve_alert", lambda *a, **k: False)
    rec = R.Recorder()
    monkeypatch.setattr(rec, "start", lambda s: None)
    err = "http://pull-h3.douyincdn.com/a.flv: Connection timed out\n"

    def ended(ran_s, rc):
        src.state = "RECORDING"
        proc = SimpleNamespace(alive=lambda: False, returncode=lambda: rc, stderr_tail=lambda n: err,
                               started_at=time.time() - ran_s, list_closed_segments=lambda: [],
                               recover_unlisted=lambda _: [])
        rec.active[5] = R.Active(5, 1, 0, 0, proc, last_end_us=int(ran_s * 1e6))
        rec.tick()
        return rec.retry_at[5] - time.time()
    assert max(ended(10, 0) for _ in range(6)) <= 20        # broken again and again: still quick
    assert ended(300, 1) <= 5 and 5 not in rec.fail_times    # a run that did record is no failure


def test_douyin_parse_enter_live_and_offline():
    live = {"status_code": 0, "data": {"user": {"nickname": "主播"}, "data": [{
        "status": 2, "id_str": "7300000000000000001", "title": "ASMR 耳かき",
        "stream_url": {"flv_pull_url": {"HD1": "https://pull/hd.flv", "FULL_HD1": "https://pull/fhd.flv"},
                       "live_core_sdk_data": {"pull_data": {"stream_data": json.dumps(
                           {"data": {"origin": {"main": {"flv": "https://pull/origin.flv"}}}})}}}}]}}
    st = DouyinWebAdapter.parse_enter(live)
    assert st.is_live and st.stream_url == "https://pull/origin.flv" and st.quality == "ORIGIN"
    assert st.live_key == "7300000000000000001" and st.anchor == "主播"
    assert "stream_url" not in st.public()
    off = {"status_code": 0, "data": {"user": {"nickname": "主播"}, "data": [{"status": 4, "id_str": "1"}]}}
    assert DouyinWebAdapter.parse_enter(off).is_live is False
    no_origin = {"status_code": 0, "data": {"data": [{"status": 2, "id_str": "9", "stream_url": {
        "flv_pull_url": {"HD1": "https://pull/hd.flv", "FULL_HD1": "https://pull/fhd.flv"}}}]}}
    assert DouyinWebAdapter.parse_enter(no_origin).stream_url == "https://pull/fhd.flv"
