"""End-to-end pipeline on a real database with real media; AI and YouTube faked."""
import json
import time as _time
from datetime import timedelta
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import select

from .media_fixtures import make_background, make_broadcast, make_sticker, split_ts

US = 1_000_000


class FakeYT:
    """In-memory YouTube: resumable sessions, chunked uploads, status changes."""

    def __init__(self, fail_after_chunks: int | None = None):
        self.sessions: dict[str, dict] = {}
        self.videos: dict[str, dict] = {}
        self.created = 0
        self.fail_after = fail_after_chunks
        self.chunks = 0
        self.thumbs = []

    def create_upload_session(self, metadata, size, mime="video/mp4"):
        self.created += 1
        url = f"https://upload.example/session/{self.created}"
        self.sessions[url] = {"size": size, "got": 0, "meta": metadata}
        return url

    def query_offset(self, url, size):
        s = self.sessions[url]
        if s.get("video"):
            return size, s["video"]
        return s["got"], None

    def upload_chunks(self, url, path, size, start, chunk, on_offset, cancel_check=None):
        from app.youtube.client import YouTubeError
        s = self.sessions[url]
        assert start == s["got"], (start, s["got"])
        off = start
        while off < size:
            if self.fail_after is not None and self.chunks >= self.fail_after:
                self.fail_after = None
                raise YouTubeError("network", "simulated drop", True)
            n = min(chunk, size - off)
            off += n
            s["got"] = off
            self.chunks += 1
            on_offset(off)
        vid = f"vid{len(self.videos) + 1}"
        self.videos[vid] = {"status": {"uploadStatus": "processed", "privacyStatus": "private"},
                            "processingDetails": {"processingStatus": "succeeded"}, "meta": s["meta"]}
        s["video"] = {"id": vid}
        return {"id": vid}

    def set_thumbnail(self, vid, path):
        self.thumbs.append((vid, Path(path).stat().st_size))
        return {}

    def video_status(self, vid):
        return self.videos.get(vid)

    def update_status(self, vid, privacy, publish_at, made_for_kids=False):
        v = self.videos[vid]
        v["status"]["privacyStatus"] = privacy
        if publish_at:
            v["status"]["publishAt"] = publish_at.isoformat()
        return v


def _fake_chat(cfg, key, system, user):
    from app.ai.providers import AIResult
    hist = json.loads(user)["history_titles"]
    n = len(hist) + 1
    return AIResult(data={"candidates": [
        {"title": f"【ASMR】木のタッピング音でゆったり{n}本目｜作業用や睡眠用のBGMにどうぞ 心地よい音に包まれる夜 wood tapping",
         "short_cover_text_ja": "木のタッピング", "used_tags": ["タッピング"]},
        {"title": "Wood tapping ASMR",          # too short: rejected (the language itself is never checked)
         "short_cover_text_ja": "x", "used_tags": []},
    ]}, request_id="req-1", latency_ms=5)


SEEN_IMAGE_PROMPTS = []


def _fake_image(cfg, key, prompt, ref, extra_refs=()):
    import io
    SEEN_IMAGE_PROMPTS.append(prompt)
    im = Image.open(ref).convert("RGB").resize((1536, 1024))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    from app.ai.providers import AIResult
    return AIResult(data=buf.getvalue(), request_id="img-1", latency_ms=5)


@pytest.fixture(scope="module")
def world(database, tmp_path_factory):
    from app import settings_store
    from app.config import get_settings
    from app.core.template_schema import TemplateSpec
    from app.db import session_scope, utcnow
    from app.models import (Asset, Channel, LiveSource, MediaFile, RecordingSession, Template,
                            TemplateVersion)
    from app.security import encrypt
    from app.youtube.client import Tokens

    d = tmp_path_factory.mktemp("world")
    bc = make_broadcast(d / "bc.ts", 90, speech_at=[20, 60])
    a, b = d / "seg_0.ts", d / "seg_1.ts"
    split_ts(bc, 45, a, b)
    from app.media.ffmpeg import ffprobe
    pa, pb = ffprobe(a), ffprobe(b)
    bg = make_background(d / "bg.png")
    st = make_sticker(d / "st.png")
    import subprocess as _sp
    music = d / "bgm.mp3"   # 5 s: must be looped to fill the 40 s output
    _sp.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-ac", "2",
             str(music)], check=True)

    with session_scope() as db:
        settings_store.put(db, "pipeline", {"target_seconds": 40, "material_buffer_seconds": 45,
                                            "selection_tiers": [12, 6, 3], "max_segments": 10})
        settings_store.put(db, "encode", {"preset": "ultrafast"})
        settings_store.put(db, "qc", {"speech_windows": 3, "window_s": 4, "decode_check": "sample"})
        settings_store.put(db, "youtube", {"client_id": "cid.apps.googleusercontent.com"})
        settings_store.put_secret(db, "google_client_secret", "secret")
        settings_store.put_secret(db, "ai_text_key", "sk-test-aaaaaaaaaaaa")
        settings_store.put_secret(db, "ai_image_key", "sk-test-bbbbbbbbbbbb")
        settings_store.put(db, "auto_run", True)
        settings_store.put(db, "auto_publication", True)
        bga = Asset(kind="background", filename="bg.png", path=str(bg), mime="image/png", width=1920, height=1080,
                    size=bg.stat().st_size, sha256="x")
        sta = Asset(kind="sticker", filename="st.png", path=str(st), mime="image/png", width=300, height=200,
                    size=st.stat().st_size, sha256="y", has_alpha=True)
        mua = Asset(kind="music", filename="bgm.mp3", path=str(music), mime="audio/mp3", size=music.stat().st_size,
                    sha256="z", duration_ms=5000)
        db.add_all([bga, sta, mua])
        db.flush()
        spec = TemplateSpec(**{
            "bgm": {"asset_id": mua.id, "volume": 0.5},
            "background": {"asset_id": bga.id, "fit": "cover"},
            "video": {"source_width": 540, "source_height": 960,
                      "crop_source_px": {"x": 0, "y": 0, "w": 540, "h": 960},
                      "x": 656, "y": 0, "width": 608, "height": 1080},
            "stickers": [{"id": "s1", "asset_id": sta.id, "binding": "video",
                          "rect": {"x": 0.05, "y": 0.8, "w": 0.4, "h": 0.12}}],
        }).model_dump()
        tpl = Template(name="默认")
        db.add(tpl)
        db.flush()
        tv = TemplateVersion(template_id=tpl.id, version=1, spec=spec)
        db.add(tv)
        db.flush()
        tpl.current_version_id = tv.id
        ch = Channel(yt_channel_id="UC_test", title="テストチャンネル", confirmed=True, auth_status="ok",
                     tokens_enc=encrypt(Tokens("at", "rt", _time.time() + 3600).to_json()),
                     publish_mode="scheduled", publish_slots=["20:00"], daily_limit=1)
        db.add(ch)
        db.flush()
        src = LiveSource(platform="douyin", room_id="123456", url="https://live.douyin.com/123456",
                         display_name="テスト配信", content_tags_ja=["タッピング"], content_tags_en=["tapping"],
                         description="木のタッピング音", template_id=tpl.id, channel_id=ch.id, enabled=True,
                         state="OFFLINE", next_check_at=utcnow() + timedelta(days=1))
        db.add(src)
        db.flush()
        sess = RecordingSession(source_id=src.id, live_key="live-1", started_at=utcnow() - timedelta(hours=1),
                                status="ended", run_count=1)
        db.add(sess)
        db.flush()
        for i, (p, info, off) in enumerate([(a, pa, 0), (b, pb, pa.duration_us)]):
            db.add(MediaFile(source_id=src.id, session_id=sess.id, run_no=0, seq=i, path=str(p),
                             session_offset_us=off, duration_us=info.duration_us, status="closed",
                             closed_at=utcnow() - timedelta(minutes=30)))
        ids = {"source": src.id, "channel": ch.id, "session": sess.id, "file0_dur": pa.duration_us}
    return ids


def _drain(role, handlers, max_runs=20):
    from app.jobs import queue
    n = 0
    while queue.run_once(role, handlers) and n < max_runs:
        n += 1
    return n


def test_full_pipeline(world, monkeypatch):
    from app.db import session_scope, utcnow
    from app.jobs import handlers as H
    from app.jobs import material
    from app.jobs import states as S
    from app.models import Job, Publication, RangeReservation, SpeechInterval, TitleRecord
    from app.services import scheduler, worker
    from app.core import intervals as iv

    # 1. probe + speech analysis (in run order, state carried across files)
    while worker.media_tick():
        pass
    with session_scope() as db:
        sp = [(s.start_us, s.end_us) for s in db.scalars(select(SpeechInterval))]
        assert iv.total(iv.intersect(sp, [(20 * US, 24 * US)])) > 2.8 * US
        assert iv.total(iv.intersect(sp, [(60 * US, 64 * US)])) > 2.8 * US
        cands, stats = material.candidates_for_source(db, world["source"], int(0.7 * US), min_len_us=3 * US)
        # the middle range crosses the file boundary (one run, contiguous)
        assert any(c.start_us < world["file0_dur"] < c.end_us for c in cands)

    # 2. scheduler creates a job, planner reserves material
    assert scheduler.create_jobs() == 1
    assert scheduler.create_jobs() == 0           # only one waiting job per source
    _drain("planner", H.handlers_for("planner"))
    with session_scope() as db:
        job = db.scalars(select(Job)).one()
        assert job.stage == S.RENDERING, (job.stage, job.error_message)
        res = db.scalars(select(RangeReservation).where(RangeReservation.job_id == job.id)).all()
        assert abs(sum(r.end_us - r.start_us for r in res) - 40 * US) < 1000
        assert not iv.any_overlap([(r.start_us, r.end_us) for r in res])
        for r in res:   # never inside padded speech
            assert not iv.intersect([(r.start_us, r.end_us)], iv.pad(sp, int(0.69 * US), int(0.69 * US)))
        job_id = job.id
        sel = json.loads((Path(job.work_dir) / "selection.json").read_text())
        assert sel["pieces"][0]["order"] == 0

    # a second job cannot take the same material
    with session_scope() as db:
        from app.models import Job as J
        db.add(J(source_id=world["source"], channel_id=world["channel"], stage=S.WAITING_MATERIAL,
                 template_version_id=db.get(Job, job_id).template_version_id, config_snapshot={}, output={}))
    _drain("planner", H.handlers_for("planner"))
    with session_scope() as db:
        j2 = db.scalars(select(Job).where(Job.id != job_id)).one()
        assert j2.stage == S.WAITING_MATERIAL and j2.next_run_at is not None
        j2.hold = S.CANCELED

    # 3. render + QC
    _drain("render", H.handlers_for("render"))
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.stage == S.GENERATING, (job.stage, job.hold, job.error_message)
        assert job.output["qc"]["ok"] is True
        assert abs(job.output["qc"]["duration_us"] - 40 * US) < 1 * US
        assert all(r.state == "consumed" for r in
                   db.scalars(select(RangeReservation).where(RangeReservation.job_id == job_id)))

    # 4. titles/thumbnail/upload/publish with fakes; the first upload attempt drops mid-way
    from app.ai import providers
    monkeypatch.setattr(providers, "chat_json", _fake_chat)
    monkeypatch.setattr(providers, "image_edit", _fake_image)
    yt = FakeYT(fail_after_chunks=1)
    monkeypatch.setattr(H, "_yt_client", lambda db, ch: (yt, {"chunk_mb": 1}))
    _drain("publish", H.handlers_for("publish"))
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.hold == S.RETRY_WAIT and job.stage == S.UPLOADING, (job.stage, job.hold, job.error_message)
        pub = db.scalars(select(Publication)).one()
        assert 0 < pub.confirmed_offset < pub.file_size
        job.next_run_at = utcnow()   # skip the back-off
    _drain("publish", H.handlers_for("publish"))
    assert yt.created == 1                       # resumed, not re-created
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.stage == S.SCHEDULED, (job.stage, job.hold, job.error_message)
        pub = db.scalars(select(Publication)).one()
        assert pub.video_id == "vid1" and pub.thumbnail_set and pub.publish_at is not None
        t = db.scalars(select(TitleRecord)).one()
        assert t.source == "ai" and "タッピング" in t.title
        meta = json.loads((Path(job.work_dir) / "metadata.json").read_text())
        assert meta["language"] == "ja"                # detected from the Japanese title
        assert meta["thumbnail"]["method"] == "ai"
        # the cover prompt is exactly the user's prompt: nothing internal is appended
        assert SEEN_IMAGE_PROMPTS and all("重要：画面里" not in p for p in SEEN_IMAGE_PROMPTS)
        im = Image.open(meta["thumbnail"]["path"])
        assert im.size == (1280, 720) and Path(meta["thumbnail"]["path"]).stat().st_size <= 2_000_000
        # scheduled time is a 20:00 slot in the channel timezone
        from zoneinfo import ZoneInfo
        assert pub.publish_at.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%H:%M") == "20:00"
        # pretend the publish time passed and YouTube made it public
        pub.publish_at = utcnow() - timedelta(minutes=5)
        job.next_run_at = utcnow()
        yt.videos["vid1"]["status"]["privacyStatus"] = "public"
    _drain("publish", H.handlers_for("publish"))
    with session_scope() as db:
        assert db.get(Job, job_id).stage == S.PUBLISHED


def test_unknown_remote_result_blocks_reupload(world, monkeypatch):
    """A09: session expired after all bytes were sent -> never re-upload blindly."""
    from app.db import session_scope
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.models import Job, Publication
    from app.security import encrypt
    from app.youtube.client import YouTubeError

    with session_scope() as db:
        job = db.scalars(select(Job).where(Job.stage == S.PUBLISHED)).first()
        pub = db.scalars(select(Publication).where(Publication.job_id == job.id)).one()
        # turn the finished job into an "upload in flight" one
        job.stage = S.UPLOADING
        pub.video_id = None
        pub.status = "finalizing"
        pub.session_url_enc = encrypt("https://upload.example/session/expired")
        job_id = job.id

    class Expired(FakeYT):
        def query_offset(self, url, size):
            raise YouTubeError("not_found", "expired", False, 404)

    yt = Expired()
    monkeypatch.setattr(H, "_yt_client", lambda db, ch: (yt, {"chunk_mb": 1}))
    from app.jobs import queue
    queue.run_once("publish", H.handlers_for("publish"))
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.hold == S.UNKNOWN_REMOTE_RESULT
        assert yt.created == 0
        # alert + outbox row exist
        from app.models import AlertState, NotificationOutbox
        assert db.get(AlertState, f"remote_unknown:job:{job_id}").active
        assert db.scalars(select(NotificationOutbox).where(NotificationOutbox.dedupe_key ==
                                                           f"remote_unknown:job:{job_id}")).first()


def test_short_pipeline(world, monkeypatch, tmp_path):
    """Shorts: a portrait template with an outro; one speech-free clip, 1080x1920,
    outro appended, '#Shorts' title, no custom thumbnail, own publish slots."""
    import subprocess
    from app import settings_store
    from app.core.template_schema import TemplateSpec, default_template
    from app.db import session_scope
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.media.ffmpeg import ffprobe
    from app.models import Asset, Job, LiveSource, Publication, Template, TemplateVersion
    from app.services import scheduler

    outro = tmp_path / "outro.mp4"   # landscape 3 s clip with a tone: padded into the portrait canvas
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=640x360:r=30:d=3",
                    "-f", "lavfi", "-i", "sine=frequency=500:duration=3", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(outro)], check=True)
    with session_scope() as db:
        oa = Asset(kind="outro", filename="outro.mp4", path=str(outro), mime="video/mp4", size=outro.stat().st_size,
                   sha256="o", duration_ms=3000)
        db.add(oa)
        db.flush()
        spec = default_template(540, 960, portrait=True)
        spec["outro"] = {"asset_id": oa.id}
        spec = TemplateSpec(**spec).model_dump()
        tpl = Template(name="竖屏")
        db.add(tpl)
        db.flush()
        tv = TemplateVersion(template_id=tpl.id, version=1, spec=spec)
        db.add(tv)
        db.flush()
        tpl.current_version_id = tv.id
        src = db.get(LiveSource, world["source"])
        src.short_template_id = tpl.id
        settings_store.put(db, "shorts", {"enabled": True, "per_day": 2, "clip_seconds": 6})
        settings_store.put(db, "auto_run", True)
        for j in db.scalars(select(Job)):           # earlier tests' jobs must not interfere
            if j.stage not in S.TERMINAL_STAGES:
                j.hold = S.CANCELED

    assert scheduler.create_short_jobs() == 1
    assert scheduler.create_short_jobs() == 0      # one waiting at a time
    _drain("planner", H.handlers_for("planner"))
    with session_scope() as db:
        job = db.scalars(select(Job).where(Job.kind == "short")).one()
        assert job.stage == S.RENDERING, (job.stage, job.error_message)
        p = job.output["plan"]["pieces"][0]
        assert p["end_us"] - p["start_us"] == 6 * US
        job_id = job.id
    _drain("render", H.handlers_for("render"))
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.stage == S.GENERATING, (job.stage, job.hold, job.error_message)
        info = ffprobe(job.output["final"]["path"])
        assert (info.width, info.height) == (1080, 1920)
        assert abs(info.duration_us - 9 * US) < 400_000          # 6 s clip + 3 s outro
        assert not (Path(job.work_dir) / "final_raw.mp4").exists()

    from app.ai import providers
    monkeypatch.setattr(providers, "chat_json", _fake_chat)
    yt = FakeYT()
    monkeypatch.setattr(H, "_yt_client", lambda db, ch: (yt, {"chunk_mb": 1}))
    _drain("publish", H.handlers_for("publish"))
    with session_scope() as db:
        job = db.get(Job, job_id)
        assert job.stage == S.SCHEDULED, (job.stage, job.hold, job.error_message)
        assert job.title.endswith("#Shorts")
        meta = json.loads((Path(job.work_dir) / "metadata.json").read_text())
        assert meta["thumbnail"] is None and "Shorts" in meta["tags"]
        pub = db.scalars(select(Publication).where(Publication.job_id == job_id)).one()
        from zoneinfo import ZoneInfo
        assert pub.publish_at.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%H:%M") in ("12:00", "18:00")
        assert yt.thumbs == []                                  # no custom thumbnail for Shorts
    # the next short of the day avoids the clip already used
    assert scheduler.create_short_jobs() == 1
    _drain("planner", H.handlers_for("planner"))
    with session_scope() as db:
        j2 = db.scalars(select(Job).where(Job.kind == "short", Job.id != job_id)).one()
        p2 = j2.output["plan"]["pieces"][0]
        assert not (p2["session_id"] == p["session_id"] and p2["start_us"] < p["end_us"] and p["start_us"] < p2["end_us"])
        j2.hold = S.CANCELED
        settings_store.put(db, "shorts", {"enabled": False})


def test_daily_cap_limits_making_not_publishing(world, monkeypatch):
    """channel.daily_limit long videos are *made* per day; a finished one is never held back."""
    from app.db import session_scope, utcnow
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.models import Job, JobStep, Publication
    with session_scope() as db:
        pub = db.scalars(select(Publication).join(Job, Job.id == Publication.job_id).where(Job.kind == "long")).first()
        pub.video_id = pub.video_id or "vid_today"          # one long video uploaded today
        done = db.get(Job, pub.job_id)
        # a long video was already planned (made) today on this channel
        made = Job(source_id=done.source_id, channel_id=done.channel_id, stage=S.RENDERING, kind="long",
                   template_version_id=done.template_version_id, config_snapshot={}, output={})
        db.add(made)
        db.flush()
        db.add(JobStep(job_id=made.id, stage=S.WAITING_MATERIAL, status="ok", started_at=utcnow(), finished_at=utcnow()))
        waiting = Job(source_id=done.source_id, channel_id=done.channel_id, stage=S.WAITING_MATERIAL, kind="long",
                      template_version_id=done.template_version_id, config_snapshot={}, output={})
        ready = Job(source_id=done.source_id, channel_id=done.channel_id, stage=S.UPLOADING, kind="long",
                    template_version_id=done.template_version_id, config_snapshot={}, output=dict(done.output),
                    work_dir=done.work_dir)
        db.add_all([waiting, ready])
        db.flush()
        wid, rid, mid = waiting.id, ready.id, made.id
    out = H.handle_waiting_material(wid, None)
    assert out.wait_s and out.wait_s > 0 and "今天已合成" in out.note, (out.note, out.wait_s)
    # the finished one is not queued behind the daily limit: it goes straight on towards YouTube
    class PastTheCap(Exception):
        pass

    def no_youtube(db, ch):
        raise PastTheCap()
    monkeypatch.setattr(H, "_yt_client", no_youtube)
    try:
        out = H.handle_uploading(rid, None)
    except (PastTheCap, S.Blocked):     # reached the upload (or the duplicate check before it)
        out = None
    assert out is None or "今天已上传" not in (out.note or ""), out.note
    with session_scope() as db:
        for x in (wid, rid, mid):
            db.get(Job, x).hold = S.CANCELED


def test_shortfall_makes_shorter_video(world):
    """'有多少做多少': after the stream, a waiting long job uses what exists even if
    it is less than the target; the current setting applies to jobs already waiting."""
    from app import settings_store
    from app.db import session_scope
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.models import Job, LiveSource, RangeReservation
    with session_scope() as db:
        for r in db.scalars(select(RangeReservation)):
            r.state = "released"
        tv = db.scalars(select(Job)).first().template_version_id
        snap = {"pipeline": {**settings_store.get(db, "pipeline"), "target_seconds": 3600,
                             "material_buffer_seconds": 3900, "shortfall_policy": "wait"}}
        j = Job(source_id=world["source"], channel_id=world["channel"], stage=S.WAITING_MATERIAL, kind="long",
                template_version_id=tv, config_snapshot=snap, output={})
        db.add(j)
        db.get(LiveSource, world["source"]).state = "OFFLINE"
        db.flush()
        jid = j.id
    out = H.handle_waiting_material(jid, None)
    assert out.wait_s, out.note                      # policy "wait": keeps waiting
    with session_scope() as db:
        settings_store.put(db, "pipeline", {"shortfall_policy": "short_after_end", "short_min_seconds": 10})
    out = H.handle_waiting_material(jid, None)
    assert out.next_stage == S.PLANNED, out.note
    assert 10 * 1_000_000 <= out.output["plan"]["total_us"] < 3600 * 1_000_000
    with session_scope() as db:
        db.get(Job, jid).hold = S.CANCELED
        for r in db.scalars(select(RangeReservation).where(RangeReservation.job_id == jid)):
            r.state = "released"
        settings_store.put(db, "pipeline", {"shortfall_policy": "wait", "short_min_seconds": 1800})


def test_single_session_gives_up_short_broadcast(world):
    """'每场直播单独制作': a finished broadcast without enough speech-free material is given
    up (with a notice) instead of being joined with the next broadcast."""
    from datetime import timedelta
    from app import settings_store
    from app.db import session_scope, utcnow
    from app.jobs import handlers as H
    from app.jobs import states as S
    from app.models import AlertState, Exclusion, Job, LiveSource, MediaFile, RecordingSession
    MIN = 60 * US
    with session_scope() as db:
        src = LiveSource(platform="douyin", room_id="single-session-test", url="https://live.douyin.com/1",
                         display_name="单场测试", enabled=False, state="OFFLINE")
        db.add(src)
        db.flush()

        def broadcast(hours_ago, minutes, status="ended", vad="done"):
            s = RecordingSession(source_id=src.id, live_key=f"k{hours_ago}", started_at=utcnow() - timedelta(hours=hours_ago),
                                 ended_at=utcnow(), status=status, run_count=1)
            db.add(s)
            db.flush()
            db.add(MediaFile(source_id=src.id, session_id=s.id, run_no=0, seq=0, path=f"/nonexistent/{s.id}.ts",
                             session_offset_us=0, duration_us=minutes * MIN, status="ok", vad_status=vad,
                             width=540, height=960, closed_at=utcnow()))
            db.flush()
            return s.id
        small, big = broadcast(30, 20), broadcast(5, 70)
        tv = db.scalars(select(Job)).first().template_version_id
        pc = {**settings_store.get(db, "pipeline"), "target_seconds": 3600, "material_buffer_seconds": 3900,
              "selection_tiers": [300, 120, 60], "shortfall_policy": "wait", "single_session": True}
        j = Job(source_id=src.id, channel_id=None, stage=S.WAITING_MATERIAL, kind="long", template_version_id=tv,
                config_snapshot={"pipeline": pc}, output={})
        db.add(j)
        db.flush()
        jid, sid = j.id, src.id
        settings_store.put(db, "pipeline", {"single_session": True})
    try:
        out = H.handle_waiting_material(jid, None)
        assert out.next_stage == S.PLANNED, out.note
        assert {p["session_id"] for p in out.output["plan"]["pieces"]} == {big}     # never mixed
        assert out.output["plan"]["total_us"] >= 59 * MIN
        with session_scope() as db:
            assert db.scalar(select(Exclusion).where(Exclusion.session_id == small, Exclusion.reason == H.INSUFFICIENT))
            assert db.scalar(select(Exclusion).where(Exclusion.session_id == big, Exclusion.reason == H.INSUFFICIENT)) is None
            st = db.get(AlertState, f"material_discarded:source:{sid}")
            assert st is not None and not st.active and "20.0 分钟" in st.summary
            # a broadcast still being analysed is waited for, not given up
            db.get(Job, jid).hold = S.CANCELED
            for r in db.scalars(select(H.RangeReservation).where(H.RangeReservation.job_id == jid)):
                r.state = "released"
            s3 = RecordingSession(source_id=sid, live_key="k3", started_at=utcnow(), ended_at=utcnow(), status="ended",
                                  run_count=1)
            db.add(s3)
            db.flush()
            db.add(MediaFile(source_id=sid, session_id=s3.id, run_no=0, seq=0, path="/nonexistent/x.ts",
                             session_offset_us=0, duration_us=10 * MIN, status="ok", vad_status="pending", closed_at=utcnow()))
            db.get(RecordingSession, big).status = "deleted"
            j2 = Job(source_id=sid, channel_id=None, stage=S.WAITING_MATERIAL, kind="long", template_version_id=tv,
                     config_snapshot={"pipeline": pc}, output={})
            db.add(j2)
            db.flush()
            j2id, s3id = j2.id, s3.id
        out = H.handle_waiting_material(j2id, None)
        assert out.wait_s and "本场直播素材" in out.note, out.note
        with session_scope() as db:
            assert db.scalar(select(Exclusion).where(Exclusion.session_id == s3id)) is None
            db.get(Job, j2id).hold = S.CANCELED
    finally:
        with session_scope() as db:
            settings_store.put(db, "pipeline", {"single_session": False})


def test_deleted_video_reupload_and_public_confirm(world, monkeypatch):
    """A video deleted on YouTube after upload: the job says so and can be re-uploaded from
    the same final file (only once YouTube confirms it is gone).  Right after "public" is
    requested YouTube may still report "private": checked again instead of locking."""
    from fastapi.testclient import TestClient
    from app.db import session_scope, utcnow
    from app.jobs import handlers as H
    from app.jobs import queue
    from app.jobs import states as S
    from app.main import create_app
    from app.models import Channel, Job, Publication

    class StaleYT(FakeYT):
        """videos.list keeps answering the old privacy for `stale` reads after a change."""
        stale = 0

        def upload_chunks(self, *a, **kw):      # ids unique across the module's publications
            r = super().upload_chunks(*a, **kw)
            new = "re_" + r["id"]
            self.videos[new] = self.videos.pop(r["id"])
            return {"id": new}

        def update_status(self, vid, privacy, publish_at, made_for_kids=False):
            self.before = dict(self.videos[vid]["status"])
            self.left = self.stale
            return super().update_status(vid, privacy, publish_at, made_for_kids)

        def video_status(self, vid):
            v = self.videos.get(vid)
            if v and getattr(self, "left", 0) > 0:
                self.left -= 1
                return {**v, "status": self.before}
            return v

    yt = StaleYT()
    monkeypatch.setattr(H, "_yt_client", lambda db, ch: (yt, {"chunk_mb": 1}))
    with session_scope() as db:
        for j in db.scalars(select(Job)):           # earlier tests' jobs must not interfere
            if j.stage not in S.TERMINAL_STAGES:
                j.hold = S.CANCELED
        pub = db.scalars(select(Publication).join(Job, Job.id == Publication.job_id)
                         .where(Job.kind == "long").order_by(Publication.id)).first()
        job = db.get(Job, pub.job_id)
        job.stage, job.hold, job.attempt, job.next_run_at = S.PROCESSING, None, 0, utcnow()
        job.error_code = job.error_message = None
        pub.video_id, pub.status, pub.thumbnail_set, pub.session_url_enc = "gone1", "uploaded", True, None
        pub.publish_at = pub.published_at = pub.privacy_applied = None
        pub.remote_status = {"status": {"uploadStatus": "uploaded", "privacyStatus": "private"}}  # seen once
        ch = db.get(Channel, job.channel_id)
        old_mode, old_limit = ch.publish_mode, ch.daily_limit
        ch.publish_mode, ch.daily_limit = "public", 100
        jid, chid = job.id, ch.id

    def run():
        with session_scope() as db:
            db.get(Job, jid).next_run_at = utcnow()
        queue.run_once("publish", H.handlers_for("publish"))
        with session_scope() as db:
            j = db.get(Job, jid)
            return j.stage, j.hold, j.error_code

    try:
        # 1. gone from YouTube: one more look, then a clear "deleted" block (not 5 vague retries)
        assert run() == (S.PROCESSING, S.RETRY_WAIT, "video_not_found")
        assert run() == (S.PROCESSING, S.BLOCKED, "video_deleted")

        c = TestClient(create_app())
        r = c.post("/api/v1/setup/admin", json={"username": "admin", "password": "Str0ng!Passw0rd"})
        if r.status_code == 409:
            r = c.post("/api/v1/auth/login", json={"username": "admin", "password": "Str0ng!Passw0rd"})
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        # 2. never re-uploads a video YouTube still has
        yt.videos["gone1"] = {"status": {"uploadStatus": "processed", "privacyStatus": "private"},
                              "processingDetails": {"processingStatus": "succeeded"}}
        r = c.post(f"/api/v1/jobs/{jid}/reupload")
        assert r.status_code == 409 and r.json()["code"] == "still_exists", r.text
        del yt.videos["gone1"]
        # "立即重试" on a deleted video re-uploads too (a re-check alone could never succeed)
        r = c.post(f"/api/v1/jobs/{jid}/retry", json={})
        assert r.status_code == 200, r.text
        with session_scope() as db:
            pub = db.scalar(select(Publication).where(Publication.job_id == jid))
            assert pub.video_id is None and pub.status == "intent"
            assert pub.remote_status == {"previous_deleted_video_id": "gone1"}
            assert db.get(Job, jid).stage == S.UPLOADING

        # 3. uploaded again; "public" is not visible on the first read -> checked again, not locked
        yt.stale = 1
        assert run()[0] == S.PROCESSING                       # upload done
        st = run()
        assert st == (S.PROCESSING, None, None), st           # asked for public, waiting to confirm
        with session_scope() as db:
            pub = db.scalar(select(Publication).where(Publication.job_id == jid))
            assert pub.status != "locked_private" and pub.remote_status.get("public_requested") == 1
            new_vid = pub.video_id
        assert new_vid and new_vid != "gone1"
        assert run()[0] == S.PUBLISHED
        with session_scope() as db:
            pub = db.scalar(select(Publication).where(Publication.job_id == jid))
            assert pub.status == "published" and pub.privacy_applied == "public"
            assert "public_requested" not in pub.remote_status

        # 4. still private after every look: then (and only then) it is called locked
        with session_scope() as db:
            j = db.get(Job, jid)
            j.stage = S.PROCESSING
            pub = db.scalar(select(Publication).where(Publication.job_id == jid))
            pub.status, pub.privacy_applied, pub.published_at = "uploaded", None, None
            pub.remote_status = {"public_requested": 1}
        yt.videos[new_vid]["status"]["privacyStatus"] = "private"
        for _ in range(H.PUBLIC_CONFIRM_CHECKS - 1):
            assert run()[0] == S.PROCESSING
        assert run()[0] == S.READY_PRIVATE
        with session_scope() as db:
            assert db.scalar(select(Publication).where(Publication.job_id == jid)).status == "locked_private"
    finally:
        with session_scope() as db:
            ch = db.get(Channel, chid)
            ch.publish_mode, ch.daily_limit = old_mode, old_limit


def test_source_can_keep_speech(world):
    """With the source's speech-removal switch off, talking stays in the usable material."""
    from app.core import intervals as iv
    from app.db import session_scope
    from app.jobs import material
    from app.models import LiveSource, RecordingSession
    with session_scope() as db:
        sess = db.get(RecordingSession, world["session"])
        cut = iv.total(material.session_material(db, sess, int(0.7 * US), include_reserved=True).usable)
        db.get(LiveSource, world["source"]).remove_speech = False
        db.flush()
        kept = iv.total(material.session_material(db, sess, int(0.7 * US), include_reserved=True).usable)
        db.get(LiveSource, world["source"]).remove_speech = True
    assert kept > cut + 7 * US          # the two ~4 s speech spans (plus padding) are back


def test_long_upload_preflight():
    """A >15 min video is not sent to a channel YouTube would remove it from."""
    from app.jobs import handlers as H
    from app.jobs import states as S

    class C:
        def __init__(self, st):
            self.st, self.calls = st, 0

        def my_channels(self):
            self.calls += 1
            return [{"id": "UCx", "longUploadsStatus": self.st}]

    short = C("eligible")
    H._check_long_uploads(short, "UCx", "ch", 10 * 60 * US)       # short video: no API call
    assert short.calls == 0
    H._check_long_uploads(C("allowed"), "UCx", "ch", 60 * 60 * US)
    H._check_long_uploads(C(None), "UCx", "ch", 60 * 60 * US)      # unknown: go ahead
    for st in ("eligible", "disallowed"):
        with pytest.raises(S.Blocked) as e:
            H._check_long_uploads(C(st), "UCx", "ch", 60 * 60 * US)
        assert e.value.code == "long_uploads_disallowed" and "youtube.com/verify" in str(e.value)


def test_pick_frame_at():
    from app.api.files import pick_frame_at
    assert pick_frame_at(60 * US, None) == 10 * US          # default: 10 s in
    assert pick_frame_at(8 * US, None) == 4 * US            # short file: half way
    assert pick_frame_at(60 * US, 33.5) == 33_500_000       # editor slider
    assert pick_frame_at(60 * US, 999) == 59_500_000        # clamped inside the file
    assert pick_frame_at(60 * US, -3) == 0

def test_cover_retries_new_frames_then_fallback_prompt(world, monkeypatch, tmp_path):
    """A failed AI cover is tried again on another frame (up to frame_attempts), then with the
    fallback prompt; auth/quota errors stop at once (local cover)."""
    import io
    from types import SimpleNamespace
    from app import settings_store
    from app.ai import providers as P
    from app.db import session_scope
    from app.jobs import handlers as H
    from app.models import MediaFile

    with session_scope() as db:
        mfs = db.scalars(select(MediaFile).where(MediaFile.source_id == world["source"]).order_by(MediaFile.seq)).all()
        parts = [{"media_id": m.id, "media_path": m.path, "file_start_us": 0, "duration_us": int(m.duration_us),
                  "session_id": m.session_id, "session_start_us": int(m.session_offset_us), "src_w": 540, "src_h": 960}
                 for m in mfs]
        old = settings_store.get(db, "ai_image")
        settings_store.put(db, "ai_image", {"enabled": True, "daily_max_calls": 10000, "daily_budget_usd": 1000,
                                            "frame_attempts": 5, "max_retries": 2,
                                            "fallback_prompt": "FALLBACK {content_tags}"})
    total = sum(p["duration_us"] for p in parts)

    def run(name, behave):
        wd = tmp_path / name
        wd.mkdir()
        (wd / "parts.json").write_text(json.dumps(parts))
        calls = []

        def fake(cfg, key, prompt, ref, extra_refs=()):
            calls.append((prompt, Path(ref).name))
            behave(prompt, len(calls))
            im = Image.open(ref).convert("RGB").resize((1536, 1024))
            buf = io.BytesIO()
            im.save(buf, "PNG")
            return P.AIResult(data=buf.getvalue(), request_id="r", latency_ms=1)

        monkeypatch.setattr(P, "image_edit", fake)
        job = SimpleNamespace(id=990000, work_dir=str(wd), source_id=world["source"],
                              output={"qc": {"duration_us": total}})
        meta = H._gen_thumbnail(job, {"title": "t"}, None, {"thumbnail": {"prompt": "MAIN"}}, None)
        return meta, calls

    try:
        # 1) two failures, then the third frame works
        def two_fail(prompt, n):
            if n <= 2:
                raise P.AIError("server", "boom", True)
        meta, calls = run("a", two_fail)
        assert meta["method"] == "ai" and len(calls) == 3 and all(p == "MAIN" for p, _ in calls)
        assert len({f for _, f in calls}) == 3                       # a different frame each time
        assert meta["frame"]["path"].endswith(calls[-1][1])          # the frame that worked is recorded

        # 2) the main prompt fails on 5 frames -> fallback prompt
        def main_fails(prompt, n):
            if prompt == "MAIN":
                raise P.AIError("refused", "content rejected", False)
        meta, calls = run("b", main_fails)
        assert [p for p, _ in calls] == ["MAIN"] * 5 + ["FALLBACK タッピング、tapping"]
        assert len({f for p, f in calls if p == "MAIN"}) == 5
        assert meta["method"] == "ai_fallback_prompt" and len(meta["ai_tries"]) == 6

        # 3) everything fails -> local cover after 5 frames + max_retries fallback tries
        def always(prompt, n):
            raise P.AIError("server", "down", True)
        meta, calls = run("c", always)
        assert len(calls) == 5 + 2 and meta["method"] == "fallback" and meta["ai_error"]

        # 4) auth error: another frame would fail the same way -> stop at once
        def auth(prompt, n):
            raise P.AIError("auth", "bad key", False)
        meta, calls = run("d", auth)
        assert len(calls) == 1 and meta["method"] == "fallback"
    finally:
        from app.notify import alerts
        with session_scope() as db:
            settings_store.replace(db, "ai_image", old)
            alerts.resolve_alert(db, "ai_blocked", "ai", "image")