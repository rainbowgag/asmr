from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .api import auth, channels, douyin, jobs, public, settings as settings_api, sources, system, templates, uploads
from .api.deps import (APIError, api_error_handler, http_error_handler, request_id, unhandled_error_handler,
                       validation_error_handler)
from .config import get_settings
from .security import _fernet
from .version import __version__

log = logging.getLogger("web")

CSP = ("default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self'; connect-src 'self'; font-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; "
       "form-action 'self' https://accounts.google.com")


def create_app() -> FastAPI:
    s = get_settings()
    s.ensure_dirs()
    _fernet()   # fail fast if the master key is missing
    app = FastAPI(title="ASMR 自动生产系统", docs_url=None, redoc_url=None, openapi_url="/api/v1/openapi.json")

    @app.middleware("http")
    async def _mw(request: Request, call_next):
        request.state.request_id = request_id()
        resp = await call_next(request)
        resp.headers["X-Request-ID"] = request.state.request_id
        resp.headers.setdefault("Content-Security-Policy", CSP)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        elif request.url.path.startswith("/static/"):
            # revalidate (cheap 304 via ETag) so a one-click update is visible at once,
            # instead of browsers keeping the old JS modules from heuristic caching
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    app.add_exception_handler(APIError, api_error_handler)
    app.add_exception_handler(HTTPException, http_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)

    for r in (auth.router, douyin.router, sources.router, templates.router, jobs.router, channels.router, settings_api.router,
              system.router, uploads.router, public.router):
        app.include_router(r)

    static = s.static_dir
    if static.exists():
        # The app is loaded from a per-release path, so after an update every browser
        # fetches the new JS modules instead of reusing cached ones (module imports are
        # relative, so the whole tree follows the versioned prefix).
        vpath = f"/static/v{__version__}"
        app.mount(vpath, StaticFiles(directory=static), name="static_versioned")
        app.mount("/static", StaticFiles(directory=static), name="static")
        index_html = (static / "index.html").read_text(encoding="utf-8").replace('"/static/', f'"{vpath}/')

        @app.get("/", include_in_schema=False)
        def index():
            return HTMLResponse(index_html, headers={"Cache-Control": "no-cache"})

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"], include_in_schema=False)
    def api_404(rest: str, request: Request):
        return JSONResponse({"code": "not_found", "message": "接口不存在", "retryable": False,
                             "request_id": request.state.request_id}, status_code=404)

    return app


app = create_app()
