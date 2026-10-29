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
