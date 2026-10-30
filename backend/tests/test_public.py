"""Public /home /privacy /terms pages for Google brand verification."""
import pytest

PW = "Str0ng!Passw0rd"


@pytest.fixture(scope="module")
def client(database):
    from fastapi.testclient import TestClient
    from app.main import create_app
    return TestClient(create_app())


def _login(c):
    st = c.get("/api/v1/setup/status").json()
    path = "/api/v1/setup/admin" if st["needs_admin"] else "/api/v1/auth/login"
    r = c.post(path, json={"username": "admin", "password": PW})
    assert r.status_code == 200, r.text
    c.headers.update({"X-CSRF-Token": r.json()["csrf_token"]})


def test_pages_are_public_and_complete(client):
    client.cookies.clear()
    for path, must in (("/home", "/privacy"), ("/privacy", "Limited Use"), ("/terms", "YouTube Terms of Service")):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), path
        assert must in r.text, (path, must)
        assert "myaccount.google.com/permissions" in r.text or path == "/home"


def test_brand_settings_escape_and_validate(client):
    _login(client)
    r = client.put("/api/v1/settings/brand", json={"contact_email": "not-an-email"})
    assert r.status_code == 422
    r = client.put("/api/v1/settings/brand", json={"app_name": "<script>x</script> Studio",
                                                    "contact_email": "owner@example.com"})
    assert r.status_code == 200, r.text
    page = client.get("/privacy").text
    assert "&lt;script&gt;x&lt;/script&gt; Studio" in page and "<script>x" not in page
    assert "mailto:owner@example.com" in page
    b = client.get("/api/v1/channels").json()["brand"]
    assert b["urls"]["privacy"].endswith("/privacy") and b["contact_email"] == "owner@example.com"
    assert b["authorized_domain"] == "testserver"          # OAUTH_REDIRECT_URI host in the test env
    client.put("/api/v1/settings/brand", json={"app_name": "", "contact_email": ""})


def test_authorized_domain():
    from app.api.public import authorized_domain
    assert authorized_domain("na.yaml.uk") == "yaml.uk"
    assert authorized_domain("a.b.example.com:8443") == "example.com"
    assert authorized_domain("asmr.example.co.uk") == "example.co.uk"


def test_remote_browser_oauth_link(client):
    """Authorising in the remote browser: a one-time link; the callback needs no panel session."""
    from urllib.parse import parse_qs, urlparse
    from app import settings_store
    from app.db import session_scope
    _login(client)
    with session_scope() as db:
        settings_store.put(db, "youtube", {"client_id": "cid.apps.googleusercontent.com"})
        settings_store.put_secret(db, "google_client_secret", "secret")
    r = client.post("/api/v1/oauth/youtube/link")
    assert r.status_code == 200, r.text
    q = parse_qs(urlparse(r.json()["url"]).query)
    state = q["state"][0]
    assert q["client_id"] == ["cid.apps.googleusercontent.com"] and "youtube.upload" in q["scope"][0]
    assert client.get(f"/api/v1/oauth/youtube/link-status?state={state}").json()["pending"] is True
    # Google sends the remote browser (no panel cookie) back with an error: the state is used up
    from fastapi.testclient import TestClient
    from app.main import create_app
    anon = TestClient(create_app())
    cb = anon.get(f"/api/v1/oauth/youtube/callback?state={state}&error=access_denied", follow_redirects=False)
    assert cb.status_code == 302 and "oauth=denied" in cb.headers["location"]
    assert client.get(f"/api/v1/oauth/youtube/link-status?state={state}").json()["pending"] is False
    assert client.post("/api/v1/oauth/youtube/link", headers={"X-CSRF-Token": "nope"}).status_code == 403


def test_index_loads_versioned_static(client):
    """After an update browsers must fetch the new JS, not reuse cached modules."""
    from app.version import __version__
    r = client.get("/")
    assert r.status_code == 200 and f'"/static/v{__version__}/js/app.js"' in r.text
    js = client.get(f"/static/v{__version__}/js/app.js")
    assert js.status_code == 200 and js.headers["cache-control"] == "no-cache"
    assert client.get("/static/js/app.js").status_code == 200        # old path keeps working
