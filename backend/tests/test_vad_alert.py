"""4.flysub.org 2026-12-30: one damaged recording was isolated, yet its alert was never resolved and
a reminder went out every 6 hours although every video was made and published."""
from app.media.vad import FileResult
from app.services import worker as W


def test_one_bad_recording_does_not_alert(database, monkeypatch):
    from sqlalchemy import select
    from app.db import session_scope, utcnow
    from app.models import AlertState, LiveSource, MediaFile, RecordingSession, SpeechInterval
    with session_scope() as db:
        s = LiveSource(platform="douyin", room_id="555000950", url="u", enabled=False)
        db.add(s)
        db.flush()
        sess = RecordingSession(source_id=s.id, live_key="vad", started_at=utcnow(), status="ended", run_count=1)
        db.add(sess)
        db.flush()
        sid, sess_id = s.id, sess.id

    def fake(path, offset, cfg, prev_state=None):
        if path.endswith("bad.ts"):
            raise RuntimeError("ffmpeg decode failed (1): Output file #0 does not contain any stream")
        return FileResult(segments=[], decoded_us=10_000_000, decode_errors=[], state_blob=b"")
    monkeypatch.setattr(W, "analyze_file", fake)
    seq = iter(range(100))

    def add(kind):
        """Analyse one more recording; returns whether the alert is active afterwards."""
        with session_scope() as db:
            n = next(seq)
            f = MediaFile(source_id=sid, session_id=sess_id, run_no=0, seq=n, path=f"/nonexistent/{n}{kind}.ts",
                          session_offset_us=n * 10_000_000, duration_us=10_000_000, status="ok", closed_at=utcnow())
            db.add(f)
            db.flush()
            fid = f.id
        for _ in range(50):
            with session_scope() as db:
                if db.get(MediaFile, fid).vad_status != "pending":
                    break
            W.analyze_one()
        with session_scope() as db:
            assert db.get(MediaFile, fid).vad_status == ("failed" if kind == "bad" else "done")
            return bool(db.scalar(select(AlertState.active).where(
                AlertState.dedupe_key == f"job_failed:source:{sid}")))
    try:
        assert [add(k) for k in ("good", "bad", "good", "bad", "bad")] == [False] * 5
        assert add("bad")                 # three in a row: something is really wrong
        assert not add("good")            # and it is over as soon as a recording works again
    finally:
        with session_scope() as db:
            for m in db.scalars(select(MediaFile).where(MediaFile.source_id == sid)):
                db.query(SpeechInterval).filter(SpeechInterval.media_id == m.id).delete()
                db.delete(m)
            db.flush()
            db.delete(db.get(RecordingSession, sess_id))
            db.flush()
            db.delete(db.get(LiveSource, sid))
