"""Usable-material computation and atomic reservation."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core import intervals as iv
from ..core.selection import Candidate, SelectionResult
from ..models import Exclusion, LiveSource, MediaFile, RangeReservation, RecordingSession, SpeechInterval

US = 1_000_000


@dataclass
class SessionMaterial:
    session_id: int
    active: bool
    coverage: list[tuple[int, int]]       # analysed coverage (may span several runs)
    usable: list[tuple[int, int]]


def _run_coverage(files: list[MediaFile], tol_us: int = 300_000) -> list[list[tuple[int, int]]]:
    """Contiguous analysed coverage per run.  A file that is not analysed (yet)
    breaks contiguity so ranges never cross unknown material."""
    by_run: dict[int, list[MediaFile]] = defaultdict(list)
    for f in files:
        by_run[f.run_no].append(f)
    out = []
    for run, fs in sorted(by_run.items()):
        fs.sort(key=lambda f: f.seq)
        spans: list[tuple[int, int]] = []
        for f in fs:
            if f.status != "ok" or f.vad_status != "done" or not f.duration_us:
                continue
            a, b = f.session_offset_us, f.session_offset_us + f.duration_us
            if spans and abs(a - spans[-1][1]) <= tol_us and not f.gap_before:
                spans[-1] = (spans[-1][0], b)
            else:
                spans.append((a, b))
        out.append(spans)
    return out


def session_material(db: Session, sess: RecordingSession, pad_us: int, *, include_reserved: bool = False,
                     extra_remove: list[tuple[int, int]] | None = None,
                     keep_speech: bool | None = None) -> SessionMaterial:
    files = list(db.scalars(select(MediaFile).where(MediaFile.session_id == sess.id,
                                                    MediaFile.status != "deleted")))
    if keep_speech is None:            # default: the source's own switch
        src = db.get(LiveSource, sess.source_id)
        keep_speech = src is not None and src.remove_speech is False
    if keep_speech:
        speech = []            # the source keeps talking: only damaged / excluded / reserved spans are cut
    else:
        speech = [(s.start_us, s.end_us) for s in db.scalars(
            select(SpeechInterval).where(SpeechInterval.session_id == sess.id))]
        speech = iv.pad(speech, pad_us, pad_us)
    excl = [(e.start_us, e.end_us) for e in db.scalars(select(Exclusion).where(Exclusion.session_id == sess.id))]
    resv = [] if include_reserved else [(r.start_us, r.end_us) for r in db.scalars(
        select(RangeReservation).where(RangeReservation.session_id == sess.id,
                                       RangeReservation.state != "released"))]
    remove = iv.normalize(speech + excl + resv + list(extra_remove or []))
    coverage, usable = [], []
    for spans in _run_coverage(files):
        for span in spans:
            coverage.append(span)
            # each span is contiguous; subtracting keeps ranges inside it
            usable += iv.subtract([span], remove)
    return SessionMaterial(sess.id, sess.status == "active", coverage, usable)


def candidates_for_source(db: Session, source_id: int, pad_us: int, *, ended_only: bool = False,
                          min_len_us: int = 60 * US) -> tuple[list[Candidate], dict]:
    sessions = list(db.scalars(select(RecordingSession).where(RecordingSession.source_id == source_id)
                               .order_by(RecordingSession.started_at)))
    cands: list[Candidate] = []
    stats = {"sessions": 0, "active_sessions": 0, "usable_us": 0, "usable_ge_min_us": 0, "coverage_us": 0}
    for s in sessions:
        if ended_only and s.status == "active":
            stats["active_sessions"] += 1
            continue
        m = session_material(db, s, pad_us)
        stats["sessions"] += 1
        stats["active_sessions"] += int(m.active)
        stats["coverage_us"] += iv.total(m.coverage)
        wall = int(s.started_at.timestamp() * US)
        for a, b in m.usable:
            stats["usable_us"] += b - a
            if b - a >= min_len_us:
                stats["usable_ge_min_us"] += b - a
                cands.append(Candidate(source_id=source_id, session_id=s.id, start_us=a, end_us=b,
                                       wall_start_us=wall))
    return cands, stats


class ReservationConflict(RuntimeError):
    pass


def reserve(db: Session, job_id: int, result: SelectionResult) -> list[RangeReservation]:
    """Insert reservations inside a savepoint.  The GiST exclusion constraint
    makes overlapping reservations impossible even across processes."""
    rows = []
    try:
        with db.begin_nested():
            for p in result.pieces:
                r = RangeReservation(job_id=job_id, source_id=p.source_id, session_id=p.session_id,
                                     start_us=p.start_us, end_us=p.end_us, timeline_order=p.order,
                                     state="reserved")
                db.add(r)
                rows.append(r)
            db.flush()
    except IntegrityError as e:
        raise ReservationConflict("material was reserved by another job") from e
    return rows


def media_for_sessions(db: Session, session_ids: set[int]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = defaultdict(list)
    for f in db.scalars(select(MediaFile).where(MediaFile.session_id.in_(session_ids),
                                                MediaFile.status == "ok")):
        out[f.session_id].append({
            "id": f.id, "path": f.path, "session_offset_us": f.session_offset_us,
            "duration_us": f.duration_us, "width": f.width, "height": f.height,
            "audio_channels": f.audio_channels or 2, "run_no": f.run_no,
        })
    return out


def short_candidates(db: Session, source_id: int, pad_us: int, clip_us: int, since, used: dict[int, list], *,
                     keep_speech: bool | None = None, session_ok=None) -> list:
    """Speech-free spans long enough for a Short, from sessions started after
    ``since`` (None: any age).  Long-video reservations are ignored (a Short may
    reuse that material); spans already used by other Shorts (``used``) are
    excluded; ``session_ok(session)`` can skip sessions.
    Returns [(length_us, session_id, start_us, end_us)] longest first."""
    out = []
    # "merging": a library video being joined into a new one (its file goes away afterwards)
    q = select(RecordingSession).where(RecordingSession.source_id == source_id,
                                       RecordingSession.status.not_in(("deleted", "merging")))
    if since is not None:
        q = q.where(RecordingSession.started_at >= since)
    for s in db.scalars(q):
        if session_ok is not None and not session_ok(s):
            continue
        m = session_material(db, s, pad_us, include_reserved=True, extra_remove=used.get(s.id, []),
                             keep_speech=keep_speech)
        for a, b in m.usable:
            if b - a >= clip_us:
                out.append((b - a, s.id, a, b))
    out.sort(reverse=True)
    return out
