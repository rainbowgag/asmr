"""Service loop scaffolding: logging, heartbeats, graceful shutdown."""
from __future__ import annotations

import logging
import logging.handlers
import signal
import threading
import time
from typing import Callable

from ..config import get_settings
from ..db import session_scope, utcnow
from ..models import ServiceHeartbeat
from ..security import redact

STOP = threading.Event()


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(name: str) -> None:
    s = get_settings()
    s.logs_dir.mkdir(parents=True, exist_ok=True)
    fmt = RedactingFormatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    root = logging.getLogger()
    root.setLevel(s.log_level)
    for h in list(root.handlers):
        root.removeHandler(h)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    fh = logging.handlers.TimedRotatingFileHandler(s.logs_dir / f"{name}.log", when="midnight",
                                                   backupCount=14, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def install_signals() -> None:
    def _stop(signum, _frame):
        logging.getLogger("service").info("signal %s: stopping", signum)
        STOP.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)


def heartbeat(name: str, info: dict | None = None) -> None:
    try:
        with session_scope() as db:
            hb = db.get(ServiceHeartbeat, name)
            if hb is None:
                db.add(ServiceHeartbeat(name=name, at=utcnow(), info=info or {}))
            else:
                hb.at = utcnow()
                if info is not None:
                    hb.info = info
    except Exception:  # pragma: no cover
        logging.getLogger("service").exception("heartbeat write failed")


def loop(name: str, tick: Callable[[], bool | None], idle_s: float = 5.0, hb_every: float = 30.0) -> None:
    """Call ``tick`` repeatedly.  When it returns True (did work) call again
    immediately; otherwise sleep ``idle_s``."""
    log = logging.getLogger(name)
    me = threading.current_thread()

    def _beat() -> None:
        # a long job (an hour-long render, a big upload) keeps the tick busy;
        # beat from a side thread so the service is not reported as stopped.
        while not STOP.is_set() and me.is_alive():
            heartbeat(name)
            STOP.wait(hb_every)

    threading.Thread(target=_beat, name=f"{name}-hb", daemon=True).start()
    while not STOP.is_set():
        try:
            busy = tick()
        except Exception:
            log.exception("tick failed")
            busy = False
            STOP.wait(min(60, idle_s * 4))
        if not busy:
            STOP.wait(idle_s)


def run_threads(targets: dict[str, Callable[[], None]]) -> None:
    threads = [threading.Thread(target=fn, name=n, daemon=True) for n, fn in targets.items()]
    for t in threads:
        t.start()
    while not STOP.is_set():
        STOP.wait(1)
        for t in threads:
            if not t.is_alive() and not STOP.is_set():
                logging.getLogger("service").error("thread %s died; exiting so the container restarts", t.name)
                STOP.set()
    for t in threads:
        t.join(timeout=30)
