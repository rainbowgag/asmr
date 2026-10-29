import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="asmr-test-"))
os.environ.setdefault("TEST_DB_ADMIN_URL", "postgresql+psycopg://postgres@/postgres?host=/tmp&port=55432")
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL",
                                            "postgresql+psycopg://postgres@/asmr_test?host=/tmp&port=55432")
os.environ["DATA_DIR"] = str(_TMP / "data")
os.environ["VAD_MODEL_PATH"] = str(ROOT / "app" / "models" / "silero_vad.onnx")
os.environ["COOKIE_SECURE"] = "false"
os.environ["PUBLIC_BASE_URL"] = "http://testserver"
os.environ["OAUTH_REDIRECT_URI"] = "http://testserver/api/v1/oauth/youtube/callback"
if "MASTER_KEY" not in os.environ:
    from cryptography.fernet import Fernet
    os.environ["MASTER_KEY"] = Fernet.generate_key().decode()


def _db_available() -> bool:
    try:
        import psycopg  # noqa: F401
        from sqlalchemy import create_engine, text
        eng = create_engine(os.environ["TEST_DB_ADMIN_URL"], isolation_level="AUTOCOMMIT")
        with eng.connect() as c:
            c.execute(text("SELECT 1"))
        eng.dispose()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def database():
    if not _db_available():
        pytest.skip("PostgreSQL not available")
    from sqlalchemy import create_engine, text
    admin = create_engine(os.environ["TEST_DB_ADMIN_URL"], isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS asmr_test WITH (FORCE)"))
        c.execute(text("CREATE DATABASE asmr_test"))
    admin.dispose()
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    from app.config import get_settings
    get_settings().ensure_dirs()
    from app.db import get_engine
    get_engine()
    yield
