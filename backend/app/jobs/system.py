"""Host resource readings (Linux /proc based, no extra dependencies)."""
from __future__ import annotations

import os
import shutil
import time

from ..config import get_settings


def disk_free_gb(path: str | None = None) -> float:
    p = path or str(get_settings().data_dir)
    try:
        return shutil.disk_usage(p).free / 1024 ** 3
    except FileNotFoundError:
        return 0.0


def disk_usage(path: str | None = None) -> dict:
    p = path or str(get_settings().data_dir)
    try:
        u = shutil.disk_usage(p)
        return {"total_gb": round(u.total / 1024 ** 3, 1), "used_gb": round(u.used / 1024 ** 3, 1),
                "free_gb": round(u.free / 1024 ** 3, 1), "percent": round(u.used / u.total * 100, 1)}
    except FileNotFoundError:
        return {}


def _meminfo() -> dict[str, int]:
    out = {}
    try:
        with open("/proc/meminfo") as f:
            for ln in f:
                k, v = ln.split(":", 1)
                out[k] = int(v.strip().split()[0]) * 1024
    except OSError:
        pass
    return out


def mem_available_mb() -> float:
    m = _meminfo()
    return m.get("MemAvailable", 1 << 40) / 1024 ** 2


def memory() -> dict:
    m = _meminfo()
    total, avail = m.get("MemTotal", 0), m.get("MemAvailable", 0)
    return {"total_mb": round(total / 1024 ** 2), "available_mb": round(avail / 1024 ** 2),
            "percent": round((1 - avail / total) * 100, 1) if total else None}


def _cpu_times():
    with open("/proc/stat") as f:
        parts = [float(x) for x in f.readline().split()[1:]]
    idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
    return sum(parts), idle


def cpu_percent(interval: float = 0.3) -> float | None:
    try:
        t1, i1 = _cpu_times()
        time.sleep(interval)
        t2, i2 = _cpu_times()
        dt = t2 - t1
        return round((1 - (i2 - i1) / dt) * 100, 1) if dt else None
    except OSError:
        return None


def load_avg() -> list[float]:
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except OSError:
        return []


def cpu_count() -> int:
    return os.cpu_count() or 1
