"""publisher: titles/thumbnails (AI), upload, processing checks and publishing."""
from __future__ import annotations

from ..jobs import queue
from ..jobs.handlers import handlers_for
from .base import install_signals, loop, setup_logging


def main() -> None:
    setup_logging("publisher")
    install_signals()
    handlers = handlers_for("publish")
    loop("publisher", lambda: queue.run_once("publish", handlers), idle_s=5)
