import io

import pytest
from PIL import Image

from .media_fixtures import make_broadcast


@pytest.fixture(scope="module")
def client(database):
    from fastapi.testclient import TestClient
    from app.main import create_app
    return TestClient(create_app())


@pytest.fixture(scope="module")
def admin(client):
    r = client.get("/api/v1/setup/status")
    assert r.status_code == 200
    if r.json()["needs_admin"]:
        weak = client.post("/api/v1/setup/admin", json={"username": "admin", "password": "short"})
        assert weak.status_code == 422
        r = client.post("/api/v1/setup/admin", json={"username": "admin", "password": "Str0ng!Passw0rd"})
        assert r.status_code == 200, r.text
    else:
        r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Str0ng!Passw0rd"})
    csrf = r.json()["csrf_token"]
    client.headers.update({"X-CSRF-Token": csrf})
    return csrf


def test_a01_requires_login(database):
    from fastapi.testclient import TestClient
    from app.main import create_app
    anon = TestClient(create_app())
    for path in ("/api/v1/sources", "/api/v1/jobs", "/api/v1/settings", "/api/v1/assets/1/content",
                 "/api/v1/dashboard", "/api/v1/system/previews/x.png", "/api/v1/events"):
        r = anon.get(path)
        assert r.status_code == 401, path
        body = r.json()
        assert set(body) == {"code", "message", "retryable", "request_id"}
    assert anon.get("/api/v1/healthz").status_code == 200


def test_second_admin_refused(client, admin):
    r = client.post("/api/v1/setup/admin", json={"username": "evil", "password": "Str0ng!Passw0rd"})
    assert r.status_code == 409


def test_csrf_required(client, admin):
    r = client.post("/api/v1/system/flags", json={"global_pause": False}, headers={"X-CSRF-Token": "nope"})
    assert r.status_code == 403
    r = client.post("/api/v1/system/flags", json={"global_pause": False})
    assert r.status_code == 200


def test_login_rate_limit_and_bad_password(database):
    from fastapi.testclient import TestClient
    from app.main import create_app
    c = TestClient(create_app())
    r = c.post("/api/v1/auth/login", json={"username": "admin", "password": "wrong"},
               headers={"X-Forwarded-For": "10.9.9.9"})
    assert r.status_code == 401


def _png(alpha=True, size=(300, 200)):
    im = Image.new("RGBA" if alpha else "RGB", size, (255, 0, 0, 128) if alpha else (0, 0, 255))
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def test_assets_upload_and_rejects(client, admin):
    r = client.post("/api/v1/assets", files={"file": ("st.png", _png(), "image/png")}, data={"kind": "sticker"})
    assert r.status_code == 200, r.text
    assert r.json()["has_alpha"] is True
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    assert client.post("/api/v1/assets", files={"file": ("x.svg", svg, "image/svg+xml")},
                       data={"kind": "sticker"}).status_code == 422
    assert client.post("/api/v1/assets", files={"file": ("x.png", b"MZ\x90\x00not an image", "image/png")},
                       data={"kind": "sticker"}).status_code == 422
    aid = r.json()["id"]
    c = client.get(f"/api/v1/assets/{aid}/content", headers={"Range": "bytes=0-9"})
    assert c.status_code == 206 and len(c.content) == 10


def test_template_flow_with_real_preview(client, admin, tmp_path):
    # a source with an uploaded local recording (fallback input path)
    r = client.post("/api/v1/sources", json={"url": "https://live.douyin.com/987654", "display_name": "API测试",
                                             "content_tags_ja": ["タッピング"]})
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert client.post("/api/v1/sources", json={"url": "https://live.douyin.com/987654"}).status_code == 409
    bc = make_broadcast(tmp_path / "up.ts", 20, speech_at=[])
    with open(bc, "rb") as f:
        r = client.post(f"/api/v1/sources/{sid}/upload-recording", files={"file": ("up.ts", f, "video/mp2t")})
    assert r.status_code == 200, r.text
    # the worker probes it
    from app.services import worker
    while worker.probe_one():
        pass
    frame = client.get(f"/api/v1/sources/{sid}/latest-frame")
    assert frame.status_code == 200 and frame.headers["content-type"] == "image/png"
    assert frame.headers["x-source-width"] == "540"

    bg = client.post("/api/v1/assets", files={"file": ("bg.png", _png(False, (1920, 1080)), "image/png")},
                     data={"kind": "background"}).json()
    st = client.post("/api/v1/assets", files={"file": ("st.png", _png(), "image/png")},
                     data={"kind": "sticker"}).json()
    r = client.post("/api/v1/templates", json={"name": "テンプレ"})
    assert r.status_code == 200, r.text
    tid = r.json()["id"]
    spec = r.json()["spec"]
    spec["video"].update({"source_width": 540, "source_height": 960,
                          "crop_source_px": {"x": 0, "y": 0, "w": 540, "h": 960},
                          "x": 656, "y": 0, "width": 608, "height": 1080})
    spec["background"]["asset_id"] = bg["id"]
    spec["stickers"] = [{"id": "a", "asset_id": st["id"], "binding": "canvas",
                         "rect": {"x": 10, "y": 10, "w": 300, "h": 200}}]
    odd = {**spec, "video": {**spec["video"], "width": 900}}   # breaks keep_aspect -> box follows the crop
    r = client.post(f"/api/v1/templates/{tid}/versions", json={"spec": odd})
    assert r.status_code == 200 and abs(r.json()["spec"]["video"]["width"] - 607.5) < 1
    r = client.post(f"/api/v1/templates/{tid}/versions", json={"spec": spec, "note": "v2"})
    assert r.status_code == 200 and r.json()["current_version"] == 3
    r = client.post("/api/v1/templates/preview-frame", json={"spec": spec, "source_id": sid, "at_s": 5})
    assert r.status_code == 200, r.text
    img = client.get(r.json()["url"])
    assert img.status_code == 200
    im = Image.open(io.BytesIO(img.content))
    assert im.size == (1920, 1080)
    # the in-use asset cannot be deleted
    assert client.delete(f"/api/v1/assets/{st['id']}").status_code == 409


def test_settings_validation(client, admin):
    assert client.put("/api/v1/settings/encode", json={"preset": "rm -rf"}).status_code == 422
    assert client.put("/api/v1/settings/ai_text", json={"base_url": "http://169.254.169.254/v1"}).status_code == 422
    assert client.put("/api/v1/settings/ai_text", json={"prompt": "{__class__}"}).status_code == 422
    r = client.put("/api/v1/settings/ai_text", json={"base_url": "https://m.yaml.uk/v1", "model": "gpt-4o-mini"})
    assert r.status_code == 200 and r.json()["value"]["base_url"] == "https://m.yaml.uk/v1"
    r = client.put("/api/v1/secrets", json={"name": "ai_text_key", "value": "sk-proj-abcdefghijklmnop"})
    assert r.status_code == 200 and "abcdefghijklmnop" not in r.text
    s = client.get("/api/v1/settings").json()
    assert s["secrets"]["ai_text_key"] is True
    assert "sk-proj" not in str(s)


def test_mail_settings_and_failed_test(client, admin):
    r = client.put("/api/v1/settings/mail", json={"enabled": True, "host": "127.0.0.1", "port": 1, "security": "ssl",
                                                  "username": "u", "password": "p@ss", "from_addr": "a@b.co",
                                                  "recipients": ["me@example.com"]})
    assert r.status_code == 200 and r.json()["password_set"] and "p@ss" not in r.text
    assert client.put("/api/v1/settings/mail", json={"security": "plain"}).status_code == 422
    r = client.post("/api/v1/settings/mail/test")
    assert r.status_code == 400 and r.json()["code"] == "smtp_failed"
    n = client.get("/api/v1/notifications").json()["items"]
    assert n and n[0]["kind"] == "test" and n[0]["status"] == "failed"


def test_dashboard_and_jobs(client, admin):
    d = client.get("/api/v1/dashboard")
    assert d.status_code == 200 and "resources" in d.json()
    assert client.get("/api/v1/jobs?status=problem").status_code == 200
    assert client.get("/api/v1/jobs/999999").status_code == 404
    assert client.get("/api/v1/nope").status_code == 404


def test_delete_template_and_source(client, admin, tmp_path):
    from app.db import session_scope, utcnow
    from app.jobs import states as S
    from app.models import Job, LiveSource, MediaFile, RecordingSession
    t = client.post("/api/v1/templates", json={"name": "删除测试"}).json()
    with session_scope() as db:
        s = LiveSource(platform="douyin", room_id="777000111", url="https://live.douyin.com/777000111",
                       template_id=t["id"], enabled=True, state="OFFLINE")
        db.add(s)
        db.flush()
        sess = RecordingSession(source_id=s.id, live_key="d1", started_at=utcnow(), status="ended")
        db.add(sess)
        db.flush()
        f = tmp_path / "rec.ts"
        f.write_bytes(b"x" * 1000)
        db.add(MediaFile(source_id=s.id, session_id=sess.id, run_no=0, seq=0, path=str(f), session_offset_us=0,
                         duration_us=1_000_000, status="ok"))
        waiting = Job(source_id=s.id, stage=S.WAITING_MATERIAL, config_snapshot={}, output={})
        db.add(waiting)
        db.flush()
        sid, jid = s.id, waiting.id
    # template in use -> refused
    r = client.delete(f"/api/v1/templates/{t['id']}")
    assert r.status_code == 409 and "删除测试" not in r.json()["message"]
    # recording -> refused
    with session_scope() as db:
        db.get(LiveSource, sid).state = "RECORDING"
    assert client.delete(f"/api/v1/sources/{sid}").status_code == 409
    with session_scope() as db:
        db.get(LiveSource, sid).state = "OFFLINE"
    r = client.delete(f"/api/v1/sources/{sid}")
    assert r.status_code == 200, r.text
    assert r.json()["canceled_jobs"] == [jid]
    assert not f.exists()
    assert all(x["id"] != sid for x in client.get("/api/v1/sources").json()["items"])
    assert client.get(f"/api/v1/sources/{sid}").status_code == 404
    with session_scope() as db:
        assert db.get(Job, jid).hold == S.CANCELED
    # the same room can be added again later
    with session_scope() as db:
        db.add(LiveSource(platform="douyin", room_id="777000111", url="https://live.douyin.com/777000111"))
    # template no longer used by a live source -> deleted and hidden
    assert client.delete(f"/api/v1/templates/{t['id']}").status_code == 200
    assert all(x["id"] != t["id"] for x in client.get("/api/v1/templates").json()["items"])
    with session_scope() as db:   # keep later pipeline tests' job table clean
        from app.models import JobStep
        db.query(JobStep).filter(JobStep.job_id == jid).delete()
        db.delete(db.get(Job, jid))


def test_music_upload_and_template_bgm(client, admin, tmp_path):
    import subprocess
    mp3 = tmp_path / "bgm.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=330:duration=3",
                    str(mp3)], check=True)
    r = client.post("/api/v1/assets", files={"file": ("bgm.mp3", mp3.read_bytes(), "audio/mpeg")},
                    data={"kind": "music"})
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["kind"] == "music" and 2.5 < a["duration_s"] < 3.5
    bad = client.post("/api/v1/assets", files={"file": ("x.mp3", b"not audio", "audio/mpeg")}, data={"kind": "music"})
    assert bad.status_code == 422
    assert any(x["id"] == a["id"] for x in client.get("/api/v1/assets?kind=music").json()["items"])
    t = client.post("/api/v1/templates", json={"name": "BGM"}).json()
    spec = {**t["spec"], "bgm": {"asset_id": a["id"], "volume": 0.4}}
    r = client.post(f"/api/v1/templates/{t['id']}/versions", json={"spec": spec, "note": "bgm"})
    assert r.status_code == 200, r.text
    got = client.get(f"/api/v1/templates/{t['id']}").json()
    assert got["spec"]["bgm"]["asset_id"] == a["id"] and got["spec"]["bgm"]["fade_out_s"] == 3.0
    client.delete(f"/api/v1/templates/{t['id']}")


def test_forward_auth_for_remote_browser(client, admin, database):
    from fastapi.testclient import TestClient
    from app.main import create_app
    assert client.get("/api/v1/auth/forward").status_code == 200
    assert TestClient(create_app()).get("/api/v1/auth/forward").status_code == 401


def test_image_api_switch_keeps_old_on_failure(client, admin, monkeypatch):
    from app.ai import providers as P
    before = client.get("/api/v1/settings").json()["settings"]["ai_image"]

    def boom(cfg, key, ref):
        raise P.AIError("bad_request", "model does not exist")
    monkeypatch.setattr(P, "capability_test_image", boom)
    r = client.post("/api/v1/ai/image/switch", json={"base_url": "https://api.example.com/v1", "model": "x-image",
                                                     "api_key": "sk-new-key-123456"})
    assert r.status_code == 400 and "仍在使用原来的接口" in r.json()["message"]
    assert client.get("/api/v1/settings").json()["settings"]["ai_image"]["base_url"] == before["base_url"]

    monkeypatch.setattr(P, "capability_test_image",
                        lambda cfg, key, ref: {"ok": True, "latency_ms": 5, "size": "1536x1024", "seen_key": key})
    r = client.post("/api/v1/ai/image/switch", json={"base_url": "https://api.example.com/v1/", "model": "x-image",
                                                     "api_key": "sk-new-key-123456"})
    assert r.status_code == 200, r.text
    cur = client.get("/api/v1/settings").json()["settings"]["ai_image"]
    assert cur["base_url"] == "https://api.example.com/v1" and cur["model"] == "x-image"
    assert client.post("/api/v1/ai/image/switch", json={"base_url": "http://10.0.0.1/v1", "model": "m"}).status_code == 422
    client.put("/api/v1/settings/ai_image", json={k: before[k] for k in ("base_url", "model", "adapter", "size")})



def test_text_api_switch(client, admin, monkeypatch):
    from app.ai import providers as P
    before = client.get("/api/v1/settings").json()["settings"]["ai_text"]
    monkeypatch.setattr(P, "capability_test_text", lambda cfg, key: {"ok": True, "latency_ms": 3, "sample": {"ok": True}})
    r = client.post("/api/v1/ai/text/switch", json={"base_url": "https://m.yaml.uk:18443/r/abcdefgh", "model": "gpt-4o-mini",
                                                    "api_key": "relay"})
    assert r.status_code == 200, r.text
    assert client.get("/api/v1/settings").json()["settings"]["ai_text"]["base_url"] == "https://m.yaml.uk:18443/r/abcdefgh"
    assert client.post("/api/v1/ai/video/switch", json={"base_url": "https://x.com/v1", "model": "m"}).status_code == 404
    client.put("/api/v1/settings/ai_text", json={"base_url": before["base_url"], "model": before["model"]})


def test_outro_upload_and_portrait_template(client, admin, tmp_path):
    import subprocess
    mp4 = tmp_path / "outro.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=320x568:r=30:d=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4)], check=True)
    r = client.post("/api/v1/assets", files={"file": ("outro.mp4", mp4.read_bytes(), "video/mp4")}, data={"kind": "outro"})
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["kind"] == "outro" and 1.5 < a["duration_s"] < 2.5
    assert client.post("/api/v1/assets", files={"file": ("x.mp4", b"nope", "video/mp4")},
                       data={"kind": "outro"}).status_code == 422
    t = client.post("/api/v1/templates", json={"name": "竖", "orientation": "portrait"}).json()
    assert t["spec"]["canvas"] == {"width": 1080, "height": 1920}
    assert t["spec"]["video"]["height"] == 1920
    spec = {**t["spec"], "outro": {"asset_id": a["id"]}}
    r = client.post(f"/api/v1/templates/{t['id']}/versions", json={"spec": spec})
    assert r.status_code == 200 and r.json()["spec"]["outro"]["asset_id"] == a["id"]
    client.delete(f"/api/v1/templates/{t['id']}")
