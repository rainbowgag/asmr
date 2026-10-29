"""Entry point: python -m app.run <web|scheduler|recorder|worker|publisher|notifier|migrate|init-key|diagnose|set-admin>"""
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
    elif role == "set-admin":
        set_admin(sys.argv[2] if len(sys.argv) > 2 else "admin")
    else:
        print(__doc__)
        sys.exit(2)


def set_admin(username: str) -> None:
    """Create the administrator, or reset its password (the installer uses this).
    The password is read from stdin so it never shows up in the process list."""
    import re
    from sqlalchemy import delete, select
    from .db import session_scope
    from .models import User, WebSession
    from .security import hash_password, password_problems
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{3,64}", username):
        print("用户名只能包含字母、数字和 _ . -，长度 3–64", file=sys.stderr)
        sys.exit(2)
    password = sys.stdin.readline().rstrip("\r\n")
    probs = password_problems(password)
    if probs:
        print("密码强度不足：" + "；".join(probs), file=sys.stderr)
        sys.exit(3)
    with session_scope() as db:
        u = db.scalar(select(User).where(User.username == username))
        if u is None:
            db.add(User(username=username, password_hash=hash_password(password)))
            print(f"已创建管理员 {username}")
        else:
            u.password_hash = hash_password(password)
            db.execute(delete(WebSession).where(WebSession.user_id == u.id))   # log out old sessions
            print(f"已重置管理员 {username} 的密码")


if __name__ == "__main__":
    main()
