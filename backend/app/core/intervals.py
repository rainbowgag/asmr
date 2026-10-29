"""Half-open integer-microsecond interval arithmetic.

An interval is ``(start_us, end_us)`` with ``start_us < end_us`` meaning
``[start_us, end_us)``.  All functions return new, sorted, non-overlapping lists.
"""
from __future__ import annotations

from typing import Iterable, Sequence

Interval = tuple[int, int]

US = 1_000_000


def normalize(intervals: Iterable[Interval]) -> list[Interval]:
    """Sort and merge overlapping or touching intervals; drop empty ones."""
    items = sorted((int(a), int(b)) for a, b in intervals if b > a)
    out: list[Interval] = []
    for a, b in items:
        if out and a <= out[-1][1]:
            if b > out[-1][1]:
                out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def subtract(base: Iterable[Interval], remove: Iterable[Interval]) -> list[Interval]:
    """``base`` minus ``remove``."""
    base_n = normalize(base)
    rem = normalize(remove)
    out: list[Interval] = []
    j = 0
    for a, b in base_n:
        cur = a
        while j < len(rem) and rem[j][1] <= cur:
            j += 1
        k = j
        while k < len(rem) and rem[k][0] < b:
            ra, rb = rem[k]
            if ra > cur:
                out.append((cur, min(ra, b)))
            cur = max(cur, rb)
            if cur >= b:
                break
            k += 1
        if cur < b:
            out.append((cur, b))
    return out


def intersect(a_list: Iterable[Interval], b_list: Iterable[Interval]) -> list[Interval]:
    a_n, b_n = normalize(a_list), normalize(b_list)
    i = j = 0
    out: list[Interval] = []
    while i < len(a_n) and j < len(b_n):
        s = max(a_n[i][0], b_n[j][0])
        e = min(a_n[i][1], b_n[j][1])
        if s < e:
            out.append((s, e))
        if a_n[i][1] < b_n[j][1]:
            i += 1
        else:
            j += 1
    return out


def pad(intervals: Iterable[Interval], before_us: int, after_us: int,
        lo: int | None = None, hi: int | None = None) -> list[Interval]:
    """Grow each interval and merge, clamped to ``[lo, hi]`` when given."""
    grown = []
    for a, b in intervals:
        a2, b2 = a - before_us, b + after_us
        if lo is not None:
            a2 = max(lo, a2)
        if hi is not None:
            b2 = min(hi, b2)
        grown.append((a2, b2))
    return normalize(grown)


def total(intervals: Iterable[Interval]) -> int:
    return sum(b - a for a, b in normalize(intervals))


def overlaps(a: Interval, b: Interval) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def any_overlap(intervals: Sequence[Interval]) -> bool:
    s = sorted(intervals)
    return any(s[i][1] > s[i + 1][0] for i in range(len(s) - 1))
