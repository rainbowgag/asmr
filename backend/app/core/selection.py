"""Deterministic "longest silent stretch first" selection.

Candidates are already-cleaned usable ranges: speech (with padding), damaged
spans, manual exclusions, consumed and reserved ranges have been subtracted,
and a range never crosses a stream gap or a session boundary.

Algorithm (see execution plan section 3):
  1. keep ranges that satisfy the smallest tier (default >= 60 s);
  2. walk tiers from longest to shortest; inside a tier sort by
     (length desc, wall-clock start asc) -- a stable, deterministic order;
  3. take whole ranges until the target is reached; the last range contributes
     only its head (the remaining seconds needed);
  4. stop when the target is reached, then re-order the chosen pieces by
     wall-clock time for output.
If the target cannot be reached, or would need more than ``max_segments``
pieces, the result is a shortfall and nothing is reserved.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Iterable, Sequence

US = 1_000_000


@dataclass(frozen=True)
class Candidate:
    """A usable silent range on a session timeline.

    ``start_us``/``end_us`` are on the session timeline (microseconds from the
    session's first recorded sample).  ``wall_start_us`` is the epoch time in
    microseconds of the session start, used for chronological ordering across
    sessions.
    """
    source_id: int
    session_id: int
    start_us: int
    end_us: int
    wall_start_us: int = 0

    @property
    def length_us(self) -> int:
        return self.end_us - self.start_us

    @property
    def wall_us(self) -> int:
        return self.wall_start_us + self.start_us


@dataclass
class Piece:
    source_id: int
    session_id: int
    start_us: int
    end_us: int
    wall_us: int
    from_candidate_len_us: int
    order: int = 0

    @property
    def length_us(self) -> int:
        return self.end_us - self.start_us


@dataclass
class SelectionResult:
    ok: bool
    pieces: list[Piece] = field(default_factory=list)
    total_us: int = 0
    reason: str = ""
    available_us: int = 0

    def to_json(self) -> dict:
        return {
            "ok": self.ok,
            "total_us": self.total_us,
            "reason": self.reason,
            "available_us": self.available_us,
            "pieces": [asdict(p) for p in self.pieces],
        }


def select_ranges(
    candidates: Iterable[Candidate],
    target_us: int,
    tiers_s: Sequence[int] = (300, 120, 60),
    max_segments: int = 30,
    allow_short: bool = False,
    min_total_us: int = 0,
) -> SelectionResult:
    """Plan a selection.  Pure function; does not touch the database.

    ``allow_short``: when True and material is insufficient, return the
    best-effort plan if it is at least ``min_total_us`` long (used by the
    "make a shorter video after the stream ends" policy).
    """
    if target_us <= 0:
        raise ValueError("target_us must be positive")
    tiers = sorted({int(t) for t in tiers_s if t > 0}, reverse=True)
    if not tiers:
        raise ValueError("at least one positive tier required")
    min_len = tiers[-1] * US

    pool = [c for c in candidates if c.length_us >= min_len]
    available = sum(c.length_us for c in pool)
    used: set[tuple[int, int, int]] = set()
    chosen: list[Piece] = []
    remaining = target_us

    for i, tier in enumerate(tiers):
        upper = tiers[i - 1] * US if i > 0 else None
        group = [
            c for c in pool
            if c.length_us >= tier * US and (upper is None or c.length_us < upper)
        ]
        group.sort(key=lambda c: (-c.length_us, c.wall_us, c.source_id, c.session_id, c.start_us))
        for c in group:
            if remaining <= 0:
                break
            key = (c.session_id, c.start_us, c.end_us)
            if key in used:
                continue
            take = min(c.length_us, remaining)
            chosen.append(Piece(
                source_id=c.source_id, session_id=c.session_id,
                start_us=c.start_us, end_us=c.start_us + take,
                wall_us=c.wall_us, from_candidate_len_us=c.length_us,
            ))
            used.add(key)
            remaining -= take
        if remaining <= 0:
            break

    total = sum(p.length_us for p in chosen)

    if remaining > 0:
        if allow_short and total >= max(min_total_us, 1) and len(chosen) <= max_segments:
            return _finish(chosen, total, available, reason="short_version")
        return SelectionResult(
            ok=False, total_us=total, available_us=available,
            reason=f"insufficient_material: have {total / US:.0f}s of {target_us / US:.0f}s",
        )
    if len(chosen) > max_segments:
        return SelectionResult(
            ok=False, total_us=total, available_us=available,
            reason=f"too_many_segments: need {len(chosen)} > max {max_segments}",
        )
    return _finish(chosen, total, available)


def _finish(chosen: list[Piece], total: int, available: int, reason: str = "") -> SelectionResult:
    chosen.sort(key=lambda p: (p.wall_us, p.session_id, p.start_us))
    for i, p in enumerate(chosen):
        p.order = i
    return SelectionResult(ok=True, pieces=chosen, total_us=total, available_us=available, reason=reason)
