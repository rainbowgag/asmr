"""Entry point: python -m app.run <web|scheduler|recorder|worker|publisher|notifier|migrate|init-key|diagnose>"""
from __future__ import annotations

import sys


def main() -> None:
    role = sys.argv[1] if len(sys.argv) > 1 else "web"
    if role == "web":
        import uvicorn
        uvicorn.run("app.main:app", host="0.0.0.0", port=8000, proxy_headers=True,
                    forwarded_allow_ips="*", log_level="info", workers=1)
    elif role == "scheduler":
        from .services.scheduler import main as m
        m()
    elif role == "recorder":
        from .services.recorder import main as m
        m()
    elif role == "worker":
        from .services.worker import main as m
        m()
    elif role == "publisher":
        from .services.publisher import main as m
        m()
    elif role == "notifier":
        from .services.notifier import main as m
        m()
    elif role == "migrate":
        from alembic import command
        from alembic.config import Config
        from pathlib import Path
        cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
        cfg.set_main_option("script_location", str(Path(__file__).resolve().parent.parent / "migrations"))
        command.upgrade(cfg, "head")
    elif role == "init-key":
        from .security import generate_master_key
        print(generate_master_key())
    elif role == "diagnose":
        from .diagnostics import main as m
        m()
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
