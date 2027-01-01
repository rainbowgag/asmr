"""worker: probes and speech-analyses closed recordings, and renders/QCs jobs."""
from __future__ import annotations

import logging
import os

from sqlalchemy import select

from .. import settings_store
from ..db import session_scope, utcnow
from ..jobs import queue
from ..jobs.handlers import handlers_for
from ..media.ffmpeg import ffprobe, sha256_file
from ..media.vad import VadConfig, analyze_file
from ..models import Exclusion, LiveSource, MediaFile, SpeechInterval
from ..notify import alerts
from .base import install_signals, loop, run_threads, setup_logging

log = logging.getLogger("worker")
US = 1_000_000
VAD_ALERT_FILES = 3      # alert when this many recordings of a source in a row cannot be analysed


def probe_one() -> bool:
    """closed -> ok | bad"""
    with session_scope() as db:
        f = db.scalars(select(MediaFile).where(MediaFile.status == "closed").order_by(MediaFile.id)
                       .limit(1).with_for_update(skip_locked=True)).first()
        if f is None:
            return False
        fid, path = f.id, f.path
    try:
        info = ffprobe(path, timeout=120)
        ok = info.has_video and info.has_audio and info.duration_us > 1_000_000
        problem = None if ok else "缺少音频/视频流或时长过短"
        digest = sha256_file(path)
        size = os.path.getsize(path)
    except Exception as e:  # noqa: BLE001
        ok, problem, info, digest, size = False, str(e)[:300], None, None, None
    with session_scope() as db:
        f = db.get(MediaFile, fid)
        if ok and info is not None:
            # trust the container's duration but never beyond what the recorder reported + 2 s
            if f.duration_us and abs(info.duration_us - f.duration_us) > 2 * US:
                log.warning("file %s: probe duration %s vs list %s", fid, info.duration_us, f.duration_us)
            f.duration_us = info.duration_us
            f.width, f.height, f.audio_channels = info.width, info.height, info.channels
            f.probe_json = {k: v for k, v in info.raw.items() if k in ("format", "streams")}
            f.sha256, f.size = digest, size
            f.status = "ok"
        else:
            f.status = "bad"
            f.vad_status = "skipped"
            f.vad_error = problem
            if f.duration_us:
                db.add(Exclusion(session_id=f.session_id, start_us=f.session_offset_us,
                                 end_us=f.session_offset_us + f.duration_us, reason="damaged"))
    return True


def _vad_cfg(db, src: LiveSource) -> VadConfig:
    v = settings_store.get(db, "vad")
    return VadConfig(threshold=float(src.vad_threshold or v["threshold"]),
                     neg_threshold_delta=float(v["neg_threshold_delta"]),
                     min_speech_ms=int(v["min_speech_ms"]), min_silence_ms=int(v["min_silence_ms"]),
                     model_version=v.get("model_version", "silero_vad_v5_onnx"))


def analyze_one() -> bool:
    """Analyse the next file whose predecessor in the same run is finished."""
    with session_scope() as db:
        cands = db.scalars(select(MediaFile).where(MediaFile.status == "ok", MediaFile.vad_status == "pending")
                           .order_by(MediaFile.session_id, MediaFile.run_no, MediaFile.seq).limit(20)
                           .with_for_update(skip_locked=True)).all()
        target, prev_state = None, None
        for f in cands:
            prev = db.scalar(select(MediaFile).where(MediaFile.session_id == f.session_id,
                                                     MediaFile.run_no == f.run_no, MediaFile.seq < f.seq)
                             .order_by(MediaFile.seq.desc()).limit(1))
            if prev is not None and prev.status in ("ok", "closed", "recording") and prev.vad_status == "pending":
                continue   # keep run order so the model state carries over
            contiguous = prev is not None and prev.vad_status == "done" and prev.duration_us and \
                abs(prev.session_offset_us + prev.duration_us - f.session_offset_us) < 500_000 and not f.gap_before
            prev_state = prev.vad_state if contiguous else None
            target = f
            break
        if target is None:
            return False
        src = db.get(LiveSource, target.source_id)
        cfg = _vad_cfg(db, src)
        fid, path, offset, sess = target.id, target.path, target.session_offset_us, target.session_id
        target.vad_attempts += 1
        attempts = target.vad_attempts
        src_name, src_id = src.display_name, src.id
    try:
        res = analyze_file(path, offset, cfg, prev_state=prev_state)
    except Exception as e:  # noqa: BLE001
        log.exception("VAD failed on file %s", fid)
        with session_scope() as db:
            f = db.get(MediaFile, fid)
            f.vad_error = str(e)[:500]
            if attempts >= 3:
                f.vad_status = "failed"   # isolated; other files continue
                db.flush()
                last = db.scalars(select(MediaFile.vad_status).where(
                    MediaFile.source_id == src_id, MediaFile.vad_status.in_(["done", "failed"]))
                    .order_by(MediaFile.id.desc()).limit(VAD_ALERT_FILES)).all()
                # one damaged recording needs nobody: tell the user only when several in a row fail
                if len(last) == VAD_ALERT_FILES and set(last) == {"failed"}:
                    alerts.raise_alert(db, "job_failed", "source", src_id,
                                       f"最近 {VAD_ALERT_FILES} 个录像都无法做语音检测（最新：文件 #{fid}）",
                                       severity="warning", object_name=src_name,
                                       detail={"action": "这些文件已隔离，不参与选段"})
        return True
    with session_scope() as db:
        f = db.get(MediaFile, fid)
        db.query(SpeechInterval).filter(SpeechInterval.media_id == fid).delete()
        for sg in res.segments:
            db.add(SpeechInterval(media_id=fid, session_id=sess, start_us=sg.start_us, end_us=sg.end_us,
                                  confidence=sg.confidence))
        if f.duration_us and res.decoded_us < f.duration_us - 2 * US:
            # undecodable tail: exclude it
            db.add(Exclusion(session_id=sess, start_us=offset + res.decoded_us,
                             end_us=offset + f.duration_us, reason="damaged"))
        f.vad_state = res.state_blob
        f.vad_model = cfg.model_version
        f.vad_config_hash = cfg.config_hash()
        f.vad_status = "done"
        f.vad_error = ("; ".join(res.decode_errors[:3]))[:500] if res.decode_errors else None
        alerts.resolve_alert(db, "job_failed", "source", src_id, note="新的录像已能正常做语音检测。")
    log.info("file %s analysed: %d speech segments", fid, len(res.segments))
    return True


def media_tick() -> bool:
    return probe_one() or analyze_one()


def render_tick() -> bool:
    return queue.run_once("render", handlers_for("render"))


def download_tick() -> bool:
    """Link downloads first, then library merges (both one at a time)."""
    from ..jobs import downloads, merges
    return downloads.run_one() or merges.run_one()


def _requeue_interrupted_downloads() -> None:
    """A restart in the middle of a download or merge: start it again."""
    from ..models import LibraryDownload, LibraryMerge
    with session_scope() as db:
        for r in db.scalars(select(LibraryDownload).where(LibraryDownload.status == "downloading")):
            r.status, r.progress = "queued", 0.0
        for m in db.scalars(select(LibraryMerge).where(LibraryMerge.status == "merging")):
            m.status, m.progress = "queued", 0.0
    from ..config import get_settings
    for leftover in (get_settings().recordings_dir / "local_uploads").glob("mg_*.*"):
        if leftover.name.endswith((".partial", ".txt")):      # half-written merge output
            leftover.unlink(missing_ok=True)


def main() -> None:
    setup_logging("worker")
    install_signals()
    try:
        os.nice(5)
    except OSError:
        pass
    _requeue_interrupted_downloads()
    run_threads({
        "media": lambda: loop("worker-media", media_tick, idle_s=5),
        "render": lambda: loop("worker-render", render_tick, idle_s=5),
        "download": lambda: loop("worker-download", download_tick, idle_s=5),
    })
