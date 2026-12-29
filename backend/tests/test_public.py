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


def test_oauth_start_and_callback(client):
    """Authorising YouTube: a one-time state in the Google link; the callback needs no panel session."""
    from urllib.parse import parse_qs, urlparse
    from app import settings_store
    from app.db import session_scope
    _login(client)
    with session_scope() as db:
        settings_store.put(db, "youtube", {"client_id": "cid.apps.googleusercontent.com"})
        settings_store.put_secret(db, "google_client_secret", "secret")
    r = client.get("/api/v1/oauth/youtube/start", follow_redirects=False)
    assert r.status_code == 302, r.text
    q = parse_qs(urlparse(r.headers["location"]).query)
    state = q["state"][0]
    assert q["client_id"] == ["cid.apps.googleusercontent.com"] and "youtube.upload" in q["scope"][0]
    from app.models import OAuthState
    with session_scope() as db:
        assert db.get(OAuthState, state) is not None
    # Google sends the browser back (even without a panel cookie) with an error: the state is used up
    from fastapi.testclient import TestClient
    from app.main import create_app
    anon = TestClient(create_app())
    cb = anon.get(f"/api/v1/oauth/youtube/callback?state={state}&error=access_denied", follow_redirects=False)
    assert cb.status_code == 302 and "oauth=denied" in cb.headers["location"]
    with session_scope() as db:
        assert db.get(OAuthState, state) is None


def test_unbound_channel_is_hidden_until_bound_again(client, monkeypatch):
    import time
    from urllib.parse import parse_qs, urlparse
    from app import settings_store
    from app.db import session_scope
    from app.models import Channel, Job, LiveSource
    from app.security import encrypt
    from app.youtube import client as Y
    _login(client)
    tok = Y.Tokens("at", "rt", time.time() + 3600)
    with session_scope() as db:
        settings_store.put(db, "youtube", {"client_id": "cid.apps.googleusercontent.com"})
        settings_store.put_secret(db, "google_client_secret", "secret")
        ch = Channel(yt_channel_id="UC_unbind", title="unbind", confirmed=True, auth_status="ok",
                     tokens_enc=encrypt(tok.to_json()))
        db.add(ch)
        db.flush()
        src = LiveSource(platform="douyin", room_id="555000710", url="https://live.douyin.com/555000710",
                         enabled=False, state="OFFLINE", channel_id=ch.id)
        db.add(src)
        db.flush()
        job = Job(source_id=src.id, channel_id=ch.id, stage="PUBLISHED", config_snapshot={}, output={})
        db.add(job)
        db.flush()
        cid, sid, jid = ch.id, src.id, job.id

    def listed(path, key):
        return cid in [c["id"] for c in client.get(path).json()[key]]
    try:
        assert listed("/api/v1/channels", "items") and listed("/api/v1/uploads", "channels")
        assert client.delete(f"/api/v1/channels/{cid}").json() == {"ok": True, "archived": True}
        assert not listed("/api/v1/channels", "items") and not listed("/api/v1/uploads", "channels")
        with session_scope() as db:                  # the history keeps its channel, the source is free
            assert db.get(Job, jid).channel_id == cid and db.get(LiveSource, sid).channel_id is None
        # authorising the same YouTube channel again brings the old entry back, switched on
        monkeypatch.setattr(Y, "exchange_code", lambda *a: tok)
        monkeypatch.setattr(Y.Client, "my_channels", lambda self: [{"id": "UC_unbind", "title": "unbind"}])
        r = client.get("/api/v1/oauth/youtube/start", follow_redirects=False)
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        cb = client.get(f"/api/v1/oauth/youtube/callback?state={state}&code=x", follow_redirects=False)
        assert "oauth=ok" in cb.headers["location"], cb.headers["location"]
        item = next(c for c in client.get("/api/v1/channels").json()["items"] if c["id"] == cid)
        assert item["enabled"] and item["authorized"]
    finally:
        with session_scope() as db:
            for m, i in ((Job, jid), (LiveSource, sid), (Channel, cid)):
                db.delete(db.get(m, i))
                db.flush()


def test_index_loads_versioned_static(client):
    """After an update browsers must fetch the new JS, not reuse cached modules."""
    from app.version import __version__
    r = client.get("/")
    assert r.status_code == 200 and f'"/static/v{__version__}/js/app.js"' in r.text
    js = client.get(f"/static/v{__version__}/js/app.js")
    assert js.status_code == 200 and js.headers["cache-control"] == "no-cache"
    assert client.get("/static/js/app.js").status_code == 200        # old path keeps working
