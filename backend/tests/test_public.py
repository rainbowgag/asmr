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


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        import json as _j
        self.text = _j.dumps(body)

    def json(self):
        return self._body


def test_device_flow_protocol(monkeypatch):
    """Requests sent to Google for the device flow and how its answers are read."""
    import httpx
    from app.youtube import client as Y
    sent = []
    answers = []

    class FakeHttp:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, data=None, **k):
            sent.append((url, dict(data or {})))
            return answers.pop(0)

    monkeypatch.setattr(httpx, "Client", FakeHttp)
    answers.append(_Resp(200, {"device_code": "DEV", "user_code": "ABCD-EFGH", "verification_url": "https://www.google.com/device",
                               "expires_in": 1800, "interval": 5}))
    d = Y.device_start("tv.apps.googleusercontent.com")
    assert sent[-1] == (Y.DEVICE_CODE_URL, {"client_id": "tv.apps.googleusercontent.com",
                                            "scope": "https://www.googleapis.com/auth/youtube"})
    assert d["user_code"] == "ABCD-EFGH" and d["device_code"] == "DEV" and d["interval"] == 5
    answers.append(_Resp(401, {"error": "invalid_client", "error_description": "Invalid client type."}))
    with pytest.raises(Y.YouTubeError) as ei:
        Y.device_start("web.apps.googleusercontent.com")
    assert ei.value.kind == "config" and "电视和受限输入设备" in str(ei.value)
    # polling: pending -> slow down -> tokens marked as issued by the device client
    answers += [_Resp(428, {"error": "authorization_pending"}), _Resp(403, {"error": "slow_down"}),
                _Resp(200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": "youtube"}),
                _Resp(403, {"error": "access_denied"}), _Resp(400, {"error": "expired_token"})]
    with pytest.raises(Y.DevicePending) as p1:
        Y.device_poll("tv", "sec", "DEV", 5)
    assert p1.value.interval == 5
    assert sent[-1][1]["grant_type"] == Y.DEVICE_GRANT and sent[-1][1]["device_code"] == "DEV"
    with pytest.raises(Y.DevicePending) as p2:
        Y.device_poll("tv", "sec", "DEV", 5)
    assert p2.value.interval == 10
    tok = Y.device_poll("tv", "sec", "DEV", 5)
    assert tok.client == "device" and tok.refresh_token == "rt"
    assert Y.Tokens.from_json(tok.to_json()).client == "device"
    assert Y.Tokens.from_json('{"access_token": "a", "refresh_token": "r", "expires_at": 1}').client == "web"  # old tokens
    for kind in ("denied", "expired"):
        with pytest.raises(Y.YouTubeError) as e:
            Y.device_poll("tv", "sec", "DEV", 5)
        assert e.value.kind == kind


def test_device_flow_binds_channel(client, monkeypatch):
    """Panel side: start shows a code (the device code stays on the server), poll binds the channel;
    later refreshes and uploads use the device client."""
    import time
    from app import settings_store
    from app.db import session_scope
    from app.jobs import handlers as H
    from app.models import Channel, OAuthState
    from app.security import decrypt
    from app.youtube import client as Y
    _login(client)
    r = client.post("/api/v1/oauth/youtube/device/start", json={})
    if not client.get("/api/v1/channels").json()["oauth"]["device_client_id_set"]:
        assert r.status_code == 422 and r.json()["code"] == "oauth_config"
    assert client.put("/api/v1/channels/device-client", json={"client_id": "nope"}).status_code == 422
    r = client.put("/api/v1/channels/device-client", json={"client_id": "tv.apps.googleusercontent.com",
                                                             "client_secret": "GOCSPX-tv"})
    assert r.status_code == 200
    o = client.get("/api/v1/channels").json()["oauth"]
    assert o["device_client_id_set"] and o["device_client_secret_set"]
    monkeypatch.setattr(Y, "device_start", lambda cid: {"device_code": "DEV-SECRET", "user_code": "WXYZ-1234",
                                                        "verification_url": "https://www.google.com/device",
                                                        "expires_in": 1800, "interval": 5})
    r = client.post("/api/v1/oauth/youtube/device/start", json={})
    assert r.status_code == 200, r.text
    f = r.json()
    assert f["user_code"] == "WXYZ-1234" and "DEV-SECRET" not in r.text
    with session_scope() as db:
        st = db.get(OAuthState, f["flow_id"])
        assert st.purpose == "youtube_device" and decrypt(st.payload_enc) == "DEV-SECRET"
    calls = []

    def poll(cid, secret, code, interval=5):
        calls.append((cid, secret, code))
        if len(calls) == 1:
            raise Y.DevicePending(interval)
        return Y.Tokens("at-dev", "rt-dev", time.time() + 3600, "youtube", client="device")

    monkeypatch.setattr(Y, "device_poll", poll)
    monkeypatch.setattr(Y.Client, "my_channels", lambda self: [{"id": "UC_device", "title": "设备码频道"}])
    assert client.post("/api/v1/oauth/youtube/device/poll", json={"flow_id": f["flow_id"]}).json()["status"] == "pending"
    r = client.post("/api/v1/oauth/youtube/device/poll", json={"flow_id": f["flow_id"]}).json()
    assert r["status"] == "ok" and len(r["ids"]) == 1, r
    assert calls[-1] == ("tv.apps.googleusercontent.com", "GOCSPX-tv", "DEV-SECRET")
    # the flow is used up
    assert client.post("/api/v1/oauth/youtube/device/poll", json={"flow_id": f["flow_id"]}).json()["status"] == "expired"
    ch_json = next(c for c in client.get("/api/v1/channels").json()["items"] if c["id"] == r["ids"][0])
    assert ch_json["auth_client"] == "device" and ch_json["authorized"] and "rt-dev" not in str(ch_json)
    # refresh uses the device client, not the web one
    used = []
    monkeypatch.setattr(Y, "refresh", lambda cid, secret, tok: used.append((cid, secret)) or
                        Y.Tokens("at2", tok.refresh_token, time.time() + 3600, client=tok.client))
    with session_scope() as db:
        settings_store.put(db, "youtube", {"client_id": "web.apps.googleusercontent.com"})
        settings_store.put_secret(db, "google_client_secret", "GOCSPX-web")
        ch = db.get(Channel, r["ids"][0])
        tok = Y.Tokens.from_json(decrypt(ch.tokens_enc))
        tok.expires_at = 0
        from app.security import encrypt
        ch.tokens_enc = encrypt(tok.to_json())
        cli, _ = H._yt_client(db, ch)
    assert cli._tok() == "at2" and used == [("tv.apps.googleusercontent.com", "GOCSPX-tv")]
    with session_scope() as db:
        assert Y.Tokens.from_json(decrypt(db.get(Channel, r["ids"][0]).tokens_enc)).client == "device"
    # a poll from another flow id / a denied flow
    monkeypatch.setattr(Y, "device_poll", lambda *a, **k: (_ for _ in ()).throw(Y.YouTubeError("denied", "x", False)))
    f2 = client.post("/api/v1/oauth/youtube/device/start", json={}).json()
    assert client.post("/api/v1/oauth/youtube/device/poll", json={"flow_id": "x" * 20}).json()["status"] == "expired"
    assert client.post("/api/v1/oauth/youtube/device/poll", json={"flow_id": f2["flow_id"]}).json()["status"] == "denied"


def test_index_loads_versioned_static(client):
    """After an update browsers must fetch the new JS, not reuse cached modules."""
    from app.version import __version__
    r = client.get("/")
    assert r.status_code == 200 and f'"/static/v{__version__}/js/app.js"' in r.text
    js = client.get(f"/static/v{__version__}/js/app.js")
    assert js.status_code == 200 and js.headers["cache-control"] == "no-cache"
    assert client.get("/static/js/app.js").status_code == 200        # old path keeps working
