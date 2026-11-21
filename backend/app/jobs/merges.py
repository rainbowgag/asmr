"""Several library videos joined into one new library video.

``request_merge`` (API) checks the chosen videos and locks them (session status
"merging"), so nothing publishes them or cuts Shorts from them meanwhile.  The
worker's download thread then joins them with ffmpeg, in the chosen order and
without each video's cut intro:

* streams copied when every video has the same codecs, frame size, frame rate
  and audio format and none has an intro cut (fast, no quality loss);
* re-encoded otherwise, every video scaled / padded to the first one's frame.

On success the new video enters the library (it is published like any other
library video, e.g. by the automatic daily publishing) and the source videos
are deleted; on failure or cancel they go back to the library unchanged.
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import session_scope, utcnow
from ..media.ffmpeg import Cancelled, FFmpegError, ffprobe, run_ffmpeg
from ..models import Exclusion, Job, LibraryMerge, MediaFile, RangeReservation, RecordingSession
from . import states as S
from . import uploads as U
from .system import disk_free_gb

log = logging.getLogger("merge")
US = 1_000_000
MIN_FREE_GB = 10
MAX_ITEMS = 50


class MergeError(ValueError):
    pass


def _intro_us(db: Session, sid: int) -> int:
    e = db.scalar(select(Exclusion).where(Exclusion.session_id == sid, Exclusion.reason == U.INTRO))
    return max(0, int(e.end_us - e.start_us)) if e else 0


def _busy_sessions(db: Session, sids: list[int]) -> set[int]:
    """Videos some unfinished job (e.g. a Short being made) still reads material from."""
    rows = db.execute(select(RangeReservation.session_id, Job.stage, Job.hold)
                      .join(Job, Job.id == RangeReservation.job_id)
                      .where(RangeReservation.session_id.in_(sids), RangeReservation.state != "released")).all()
    return {sid for sid, stage, hold in rows
            if stage not in S.TERMINAL_STAGES and hold not in S.FINAL_HOLDS}


def request_merge(db: Session, ids: list[int], title: str = "") -> LibraryMerge:
    """Check and lock the videos, and queue the merge.  Raises MergeError."""
    if len(ids) < 2:
        raise MergeError("至少选择 2 个视频才能合并")
    if len(ids) > MAX_ITEMS:
        raise MergeError(f"一次最多合并 {MAX_ITEMS} 个视频")
    if len(set(ids)) != len(ids):
        raise MergeError("同一个视频选了两次")
    jobs = U.item_jobs(db, ids)
    busy = _busy_sessions(db, ids)
    sessions, names, total_bytes = [], [], 0
    for sid in ids:
        sess = db.get(RecordingSession, sid)
        if sess is None or not sess.is_upload or sess.status == "deleted":
            raise MergeError(f"视频 #{sid} 不存在")
        name = sess.title or f"#{sid}"
        if sess.status == U.MERGING:
            raise MergeError(f"「{name}」已经在另一个合并任务里")
        if (sess.upload_mode or U.FULL) == U.SHORTS:
            raise MergeError(f"「{name}」设置为“只发 Shorts”，请先把发布方式改回“完整视频”再合并")
        if U.live_job(jobs.get(sid, [])) is not None:
            raise MergeError(f"「{name}」已经在发布队列里或已发布，不能合并（可以先取消发布）")
        if sid in busy:
            raise MergeError(f"「{name}」正在被截取 Shorts，请等这条 Shorts 做完再合并")
        mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sid, MediaFile.status == "ok")
                       .order_by(MediaFile.seq).limit(1))
        if mf is None:
            raise MergeError(f"「{name}」的文件还在检查中或无法读取")
        sessions.append(sess)
        names.append(name)
        total_bytes += mf.size or 0
    floor = MIN_FREE_GB + 2
    if disk_free_gb() - total_bytes / 1024 ** 3 < floor:
        raise MergeError(f"服务器磁盘空间不足：合并需要约 {total_bytes / 1024 ** 3:.1f} GB 临时空间，"
                         f"合并后还要保留 {floor} GB。请先删除一些视频")
    title = (title or "").strip()
    if not title:
        title = f"{Path(names[0]).stem}（合并{len(ids)}个）"
    title = Path(title).name[:240]
    if not title.lower().endswith(".mp4"):
        title += ".mp4"
    for s in sessions:
        s.status = U.MERGING
    m = LibraryMerge(item_ids=list(ids), names=names, title=title, status="queued")
    db.add(m)
    db.flush()
    return m


def release_items(db: Session, m: LibraryMerge) -> None:
    """Give the source videos back to the library (failed / canceled merge)."""
    for sid in m.item_ids or []:
        s = db.get(RecordingSession, sid)
        if s is not None and s.status == U.MERGING:
            s.status = "ended"


def cancel(db: Session, m: LibraryMerge) -> None:
    if m.status == "queued":
        release_items(db, m)
        m.status, m.updated_at = "canceled", utcnow()
    elif m.status == "merging":
        m.status, m.updated_at = "canceled", utcnow()   # the worker stops and releases the videos


def retry(db: Session, m: LibraryMerge) -> None:
    """Queue a failed / canceled merge again (the videos are checked and locked again)."""
    names = list(m.names or [])
    for n, sid in enumerate(m.item_ids or []):
        s = db.get(RecordingSession, sid)
        if s is None or s.status == "deleted":
            name = names[n] if n < len(names) else f"#{sid}"
            raise MergeError(f"「{name}」已删除，不能重试；请重新选择视频合并")
    fresh = request_merge(db, list(m.item_ids), m.title)
    db.delete(fresh)            # reuse this row instead of the new one (the videos stay locked)
    db.flush()
    m.status, m.error, m.progress, m.updated_at = "queued", None, 0.0, utcnow()


# ------------------------------------------------------------------ ffmpeg ---
def _same_format(infos: list) -> bool:
    a = infos[0]
    for b in infos[1:]:
        if (b.vcodec, b.width, b.height, b.pix_fmt, b.acodec, b.sample_rate, b.channels) != \
                (a.vcodec, a.width, a.height, a.pix_fmt, a.acodec, a.sample_rate, a.channels):
            return False
        if not a.fps or not b.fps or abs(a.fps - b.fps) > 0.01:
            return False
    return a.vcodec in ("h264", "hevc") and a.acodec in ("aac", "mp3")


def build_commands(inputs: list[tuple[str, object, int]], out: Path, list_file: Path,
                   encode: bool = False) -> tuple[list[str], int, bool]:
    """inputs: [(path, ProbeInfo, start_us)] -> (ffmpeg args, output length in µs, copied?)"""
    infos = [i for _, i, _ in inputs]
    total = sum(max(0, i.duration_us - st) for _, i, st in inputs)
    if not encode and _same_format(infos) and not any(st for _, _, st in inputs):
        list_file.write_text("".join("file '{}'\n".format(p.replace("'", "'\\''")) for p, _, _ in inputs))
        return (["-f", "concat", "-safe", "0", "-i", str(list_file), "-map", "0:v:0", "-map", "0:a:0",
                 "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(out)], total, True)
    first = infos[0]
    w, h = (first.width or 1920) // 2 * 2, (first.height or 1080) // 2 * 2
    fps = round(first.fps, 3) if first.fps and 5 <= first.fps <= 120 else 30
    args, chains, pads = [], [], []
    for n, (p, _, st) in enumerate(inputs):
        if st:
            args += ["-ss", f"{st / US:.3f}"]
        args += ["-i", p]
        chains.append(f"[{n}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                      f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p[v{n}]")
        chains.append(f"[{n}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{n}]")
        pads.append(f"[v{n}][a{n}]")
    graph = ";".join(chains) + ";" + "".join(pads) + f"concat=n={len(inputs)}:v=1:a=1[v][a]"
    args += ["-filter_complex", graph, "-map", "[v]", "-map", "[a]",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "192k",
             "-movflags", "+faststart", "-f", "mp4", str(out)]
    return args, total, False


def run_one() -> bool:
    """Merge the next queued videos.  Returns True if one was handled."""
    with session_scope() as db:
        m = db.scalars(select(LibraryMerge).where(LibraryMerge.status == "queued")
                       .order_by(LibraryMerge.id).limit(1).with_for_update(skip_locked=True)).first()
        if m is None:
            return False
        if disk_free_gb() < MIN_FREE_GB:
            m.error = f"磁盘剩余不足 {MIN_FREE_GB} GB，等待空间"
            return False
        inputs = []
        for sid in m.item_ids:
            mf = db.scalar(select(MediaFile).where(MediaFile.session_id == sid, MediaFile.status == "ok")
                           .order_by(MediaFile.seq).limit(1))
            if mf is None or not Path(mf.path).exists():
                m.status, m.error, m.updated_at = "failed", f"视频 #{sid} 的文件不存在", utcnow()
                release_items(db, m)
                return True
            inputs.append((mf.path, _intro_us(db, sid)))
        m.status, m.error, m.progress, m.updated_at = "merging", None, 0.0, utcnow()
        mid, title = m.id, m.title
    d = get_settings().recordings_dir / "local_uploads"
    d.mkdir(parents=True, exist_ok=True)
    stem = f"mg_{uuid.uuid4().hex[:12]}"
    out, partial, list_file = d / f"{stem}.mp4", d / f"{stem}.mp4.partial", d / f"{stem}.txt"
    last = {"p": -1.0}

    def progress(p: float) -> None:
        if p - last["p"] < 0.01:
            return
        last["p"] = p
        with session_scope() as db:
            r = db.get(LibraryMerge, mid)
            r.progress, r.updated_at = round(min(0.99, p), 4), utcnow()

    def canceled() -> bool:
        with session_scope() as db:
            return db.get(LibraryMerge, mid).status == "canceled"

    try:
        probed = []
        for p, st in inputs:
            info = ffprobe(p, timeout=180)
            st = st if st < info.duration_us - 2 * US else 0
            probed.append((p, info, st))
        args, total, copied = build_commands(probed, partial, list_file)
        run_ffmpeg(args, total_us=total, on_progress=progress, cancel_check=canceled)
        info = ffprobe(partial, timeout=180)
        if not info.has_video or not info.has_audio:
            raise RuntimeError("合并后的文件缺少画面或声音")
        if copied and abs(info.duration_us - total) > max(5 * US, total // 50):
            # stream copy produced the wrong length (e.g. odd timestamps): re-encode instead
            log.warning("merge %s: copy gave %s µs instead of %s, re-encoding", mid, info.duration_us, total)
            args, total, _ = build_commands(probed, partial, list_file, encode=True)
            run_ffmpeg(args, total_us=total, on_progress=progress, cancel_check=canceled)
            info = ffprobe(partial, timeout=180)
        partial.replace(out)
        with session_scope() as db:
            m = db.get(LibraryMerge, mid)
            if m.status == "canceled":
                raise Cancelled("cancelled")
            first = db.get(RecordingSession, m.item_ids[0])
            sess = U.add_library_item(db, out, info.duration_us, title)
            U.set_intro(db, sess.id, 0)          # every part's intro is already cut out
            if first is not None:
                sess.upload_template_id = first.upload_template_id
            for sid in m.item_ids:
                old = db.get(RecordingSession, sid)
                if old is not None and old.status != "deleted":
                    U.delete_item_files(db, sid)
                    old.status = "deleted"
            m.status, m.progress, m.session_id, m.updated_at = "done", 1.0, sess.id, utcnow()
        log.info("merge %s done: %s (%d videos, %s)", mid, title, len(inputs), "copy" if copied else "re-encoded")
    except Cancelled:
        out.unlink(missing_ok=True)
        with session_scope() as db:
            release_items(db, db.get(LibraryMerge, mid))
        log.info("merge %s canceled", mid)
    except Exception as e:  # noqa: BLE001 - every failure is shown on the row
        out.unlink(missing_ok=True)
        msg = str(e)
        if isinstance(e, FFmpegError):
            msg = f"合并失败：{msg}"
        with session_scope() as db:
            m = db.get(LibraryMerge, mid)
            release_items(db, m)
            if m.status != "canceled":
                m.status, m.error, m.updated_at = "failed", msg[:500], utcnow()
        log.warning("merge %s failed: %s", mid, msg[:200])
    finally:
        partial.unlink(missing_ok=True)
        list_file.unlink(missing_ok=True)
    return True
