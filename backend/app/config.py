"""Process-level configuration read from environment variables.

Only infrastructure settings live here.  Business settings (targets, retention,
AI providers, SMTP, ...) live in the database ``settings`` table so they can be
changed from the web UI without redeploying.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


def _int(name: str, default: int) -> int:
    v = _env(name)
    return int(v) if v is not None else default


def _bool(name: str, default: bool) -> bool:
    v = _env(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


# tried in order: our own mirror first, then the GitHub releases of rainbowgag/asmr
# ("latest/download/<asset>" redirects to the newest release's file)
DEFAULT_MIRRORS = ("https://1.ylove.cc/asmr", "https://github.com/rainbowgag/asmr/releases/latest/download")


@dataclass(frozen=True)
class Settings:
    database_url: str
    data_dir: Path
    public_base_url: str
    oauth_redirect_uri: str
    timezone: str
    master_key_file: Path
    vad_model_path: Path
    static_dir: Path
    log_level: str
    cookie_secure: bool
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    worker_threads: int = 2
    # release mirrors (latest.json + packages) and the directory shared with the
    # host-side updater (deploy/updater.sh) for one-click updates
    update_mirrors: tuple[str, ...] = DEFAULT_MIRRORS
    host_run_dir: Path = Path("/run/asmr")
    panel_name: str = ""           # the account name chosen at install (PANEL_NAME), shown in every e-mail
    brand_contact_email: str = ""  # default contact on the public privacy/terms pages (BRAND_CONTACT_EMAIL)
    extra: dict = field(default_factory=dict)

    @property
    def server_tag(self) -> str:
        """Which panel an e-mail comes from, e.g. "user1@asmr.example.com"."""
        host = self.public_base_url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
        return f"{self.panel_name}@{host}" if self.panel_name else host

    # ---- derived paths ----
    @property
    def recordings_dir(self) -> Path:
        return self.data_dir / "recordings"

    @property
    def assets_dir(self) -> Path:
        return self.data_dir / "assets"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def previews_dir(self) -> Path:
        return self.data_dir / "previews"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    def ensure_dirs(self) -> None:
        for p in (self.recordings_dir, self.assets_dir, self.jobs_dir, self.previews_dir, self.logs_dir):
            p.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    here = Path(__file__).resolve().parent
    return Settings(
        database_url=_env("DATABASE_URL", "postgresql+psycopg://asmr:asmr@db:5432/asmr"),
        data_dir=Path(_env("DATA_DIR", "/data")),
        public_base_url=_env("PUBLIC_BASE_URL", "https://2.yaml.uk").rstrip("/"),
        oauth_redirect_uri=_env("OAUTH_REDIRECT_URI", "https://2.yaml.uk/api/v1/oauth/youtube/callback"),
        timezone=_env("TIMEZONE", "Asia/Shanghai"),
        master_key_file=Path(_env("MASTER_KEY_FILE", "/run/secrets/master_key")),
        vad_model_path=Path(_env("VAD_MODEL_PATH", str(here / "models" / "silero_vad.onnx"))),
        static_dir=Path(_env("STATIC_DIR", str(here.parent.parent / "frontend"))),
        log_level=_env("LOG_LEVEL", "INFO"),
        cookie_secure=_bool("COOKIE_SECURE", True),
        ffmpeg_bin=_env("FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=_env("FFPROBE_BIN", "ffprobe"),
        worker_threads=_int("WORKER_THREADS", 2),
        update_mirrors=tuple(m.strip().rstrip("/") for m in (_env("UPDATE_MIRRORS") or ",".join(DEFAULT_MIRRORS))
                             .split(",") if m.strip()),
        host_run_dir=Path(_env("HOST_RUN_DIR", "/run/asmr")),
        panel_name=(_env("PANEL_NAME") or "").strip()[:64],
        brand_contact_email=(_env("BRAND_CONTACT_EMAIL") or "").strip()[:254],
    )
