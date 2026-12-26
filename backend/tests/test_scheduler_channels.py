"""2.yaml.uk 2026-12: the sources were moved to a new channel, two unfinished long videos per source
stayed behind on the disabled old channels and used up max_pending_jobs: no long video for 9 days."""
import os
import time
from datetime import timedelta


def test_old_channel_jobs_do_not_block_new_long_videos(database):
    from sqlalchemy import delete, select
    from app import settings_store
    from app.db import session_scope
    from app.models import Channel, Job, LiveSource, Template, TemplateVersion
    from app.services import scheduler

    with session_scope() as db:
        auto = settings_store.get(db, "auto_run")
        settings_store.put(db, "auto_run", True)
        old = Channel(yt_channel_id="UC_sched_old", title="old", confirmed=True, enabled=False,
                      auth_status="unauthorized")
        new = Channel(yt_channel_id="UC_sched_new", title="new", confirmed=True, enabled=True, auth_status="ok")
        tpl = Template(name="sched")
        db.add_all([old, new, tpl])
        db.flush()
        tv = TemplateVersion(template_id=tpl.id, version=1, spec={})
        db.add(tv)
        db.flush()
        tpl.current_version_id = tv.id
        srcs = [LiveSource(platform="douyin", room_id=f"55500060{i}", url=f"https://live.douyin.com/55500060{i}",
                           enabled=True, state="OFFLINE", template_id=tpl.id, channel_id=new.id) for i in (1, 2, 3)]
        db.add_all(srcs)
        db.flush()
        stuck, waiting, full = (s.id for s in srcs)

        def job(sid, ch, stage, **kw):
            j = Job(source_id=sid, channel_id=ch.id, stage=stage, template_version_id=tv.id,
                    config_snapshot={}, output={}, **kw)
            db.add(j)
            return j
        job(stuck, old, "UPLOADING")
        job(stuck, old, "UPLOADING", hold="BLOCKED", error_code="youtube_auth")
        moved = job(waiting, old, "WAITING_MATERIAL")
        job(full, new, "UPLOADING")
        job(full, new, "RENDERING")
        db.flush()
        moved_id, old_id, new_id, tpl_id = moved.id, old.id, new.id, tpl.id
    try:
        scheduler.create_jobs()
        scheduler.create_jobs()                      # still only one waiting job per source
        with session_scope() as db:
            def jobs(sid):
                return [(j.channel_id, j.stage) for j in db.scalars(
                    select(Job).where(Job.source_id == sid).order_by(Job.id))]
            # finished videos stay with the old channel, the new channel gets its own job
            assert jobs(stuck) == [(old_id, "UPLOADING"), (old_id, "UPLOADING"), (new_id, "WAITING_MATERIAL")]
            # nothing made yet: the waiting job follows the source instead of eating its material
            assert jobs(waiting) == [(new_id, "WAITING_MATERIAL")]
            assert db.get(Job, moved_id).channel_id == new_id
            # the limit still holds within the source's own channel
            assert jobs(full) == [(new_id, "UPLOADING"), (new_id, "RENDERING")]
    finally:
        with session_scope() as db:                  # later tests expect no other jobs or sources
            settings_store.put(db, "auto_run", auto)
            ids = [stuck, waiting, full]
            db.execute(delete(Job).where(Job.source_id.in_(ids)))
            db.execute(delete(LiveSource).where(LiveSource.id.in_(ids)))
            db.get(Template, tpl_id).current_version_id = None
            db.flush()
            db.execute(delete(TemplateVersion).where(TemplateVersion.template_id == tpl_id))
            db.execute(delete(Template).where(Template.id == tpl_id))
            db.execute(delete(Channel).where(Channel.id.in_([old_id, new_id])))


def test_intermediates_go_while_the_upload_waits(database, tmp_path):
    """A waiting job is touched every 10 minutes: the age of final.mp4 counts, not updated_at."""
    from app.db import session_scope, utcnow
    from app.jobs import cleanup
    from app.models import Job, LiveSource

    def work(name, final_age_h):
        wd = tmp_path / name
        (wd / "parts").mkdir(parents=True)
        (wd / "parts" / "part_001.mkv").write_bytes(b"x" * 1000)
        (wd / "final.mp4").write_bytes(b"y" * 1000)
        t = time.time() - final_age_h * 3600
        os.utime(wd / "final.mp4", (t, t))
        return wd

    a, b, c = work("old", 30), work("fresh", 1), work("blocked", 30)
    with session_scope() as db:
        s = LiveSource(platform="douyin", room_id="555000610", url="https://live.douyin.com/555000610",
                       enabled=False, state="OFFLINE")
        db.add(s)
        db.flush()
        rows = [Job(source_id=s.id, stage="UPLOADING", hold=h, work_dir=str(w), config_snapshot={}, output={},
                    updated_at=utcnow() - timedelta(minutes=5)) for w, h in ((a, None), (b, None), (c, "BLOCKED"))]
        db.add_all(rows)
        db.flush()
        ids, sid = [j.id for j in rows], s.id
    try:
        cleanup.run()
        assert not (a / "parts").exists() and (a / "final.mp4").exists()     # the video itself stays
        assert (b / "parts").exists()
        assert (c / "parts").exists()                                        # blocked: kept for a retry
    finally:
        with session_scope() as db:
            for i in ids:
                db.delete(db.get(Job, i))
            db.flush()
            db.delete(db.get(LiveSource, sid))
