"""Bilibili and Huya sources: link detection, parsing, signing, cookies, API."""
import base64
import hashlib
from urllib.parse import parse_qs, quote, urlparse

import httpx
import pytest

from app.recorder import cookies as C
from app.recorder import huya as H
from app.recorder.base import AdapterError, LiveStatus, RoomInfo, detect_platform, platform_for
from app.recorder.bilibili import BilibiliWebAdapter
from app.recorder.huya import HuyaWebAdapter


_CLIENT = httpx.Client


def _mock(monkeypatch, handler):
    seen = []

    def wrapped(req):
        seen.append(req)
        return handler(req)

    monkeypatch.setattr(httpx, "Client", lambda **k: _CLIENT(
        transport=httpx.MockTransport(wrapped), headers=k.get("headers"),
        follow_redirects=k.get("follow_redirects", False)))
    return seen


def test_detect_platform():
    assert detect_platform("https://live.bilibili.com/6?x=1") == "bilibili"
    assert detect_platform("快来看 https://b23.tv/abc 直播") == "bilibili"
    assert detect_platform("www.huya.com/123") == "huya"
    assert detect_platform("https://v.douyin.com/abc/") == "douyin"
    assert detect_platform("123456") is None and detect_platform("https://huya.com.evil.example/1") is None
    assert platform_for("huya_web", "123") == "huya" and platform_for("command", "123") == "douyin"
    assert platform_for("command", "https://live.bilibili.com/6") == "bilibili"


# ------------------------------------------------------------------ huya ---
ANTI = ("wsSecret=old&wsTime=6b37d413&fm=" + quote(base64.b64encode(b"PREFIX_$0_$1_$2_$3").decode(), safe="")
        + "&ctype=tars_mp&fs=bgct&t=102")


def _huya(state="ON"):
    return {"status": 200, "message": "", "data": {
        "realLiveStatus": state, "profileInfo": {"nick": "主播"},
        "liveData": {"introduction": "助眠", "liveId": 77, "bitRate": 8000},
        "stream": {"baseSteamInfoList": [
            {"sCdnType": "AL", "sFlvUrl": "http://al.flv.huya.com/src", "sStreamName": "s1", "sFlvAntiCode": ANTI},
            {"sCdnType": "TX", "sFlvUrl": "http://tx.flv.huya.com/src", "sStreamName": "s1", "sFlvAntiCode": ANTI}]}}}


def test_huya_signature():
    q = {k: v[0] for k, v in parse_qs(H.sign(ANTI, "s1", now=1798734500)).items()}
    inner = hashlib.md5(f"{q['seqid']}|tars_mp|102".encode()).hexdigest()
    assert q["wsSecret"] == hashlib.md5(f"PREFIX_{q['u']}_s1_{inner}_6b37d413".encode()).hexdigest()
    assert int(q["seqid"]) == int(q["u"]) + 1798734500000 and q["wsTime"] == "6b37d413"
    with pytest.raises(AdapterError):
        H.sign("wsSecret=x&wsTime=1", "s1")


def test_huya_live_offline_and_cdn_fallback(monkeypatch):
    state = {"v": "ON"}

    def handler(req):
        if req.url.host == "mp.huya.com":
            return httpx.Response(200, json=_huya(state["v"]))
        return httpx.Response(403 if req.url.host.startswith("tx.") else 200)
    seen = _mock(monkeypatch, handler)
    st = HuyaWebAdapter().get_live_status("123", None)
    assert st.is_live and st.live_key == "77" and st.title == "助眠" and st.anchor == "主播"
    assert urlparse(st.stream_url).netloc == "al.flv.huya.com" and st.stream_url.startswith("https://")
    assert [r.url.host for r in seen][1:] == ["tx.flv.huya.com", "al.flv.huya.com"]     # TX first, then AL
    assert "stream_url" not in st.public()
    state["v"] = "OFF"
    st = HuyaWebAdapter().get_live_status("123", None)
    assert not st.is_live and st.stream_url is None


def test_huya_resolve(monkeypatch):
    def handler(req):
        if req.url.host == "mp.huya.com":
            if req.url.params["roomid"] == "404404":
                return httpx.Response(200, json={"status": 422, "message": "该主播不存在！", "data": []})
            return httpx.Response(200, json=_huya())
        if req.url.path == "/evil":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
        return httpx.Response(200, text='var TT_ROOM_DATA = {"profileRoom":"660000"};')
    seen = _mock(monkeypatch, handler)
    ad = HuyaWebAdapter()
    assert ad.resolve_room("https://www.huya.com/123?a=1", None).room_id == "123"
    assert ad.resolve_room("www.huya.com/kpl", None).room_id == "660000"
    for bad in ("404404", "https://www.huya.com/evil", "https://live.bilibili.com/6", "hello"):
        with pytest.raises(AdapterError) as e:
            ad.resolve_room(bad, None)
        assert e.value.kind == "not_found"
    assert not any(r.url.host == "169.254.169.254" for r in seen)


SHARE = '主播(房间号657309)正在直播"七星御柔~休" 分享自 @虎牙直播https://hy.fan/BRmjQpU  '


def test_huya_app_share_text(monkeypatch):
    """na.yaml.uk 2027-01-02: the text shared from the Huya app gave "服务器内部错误"."""
    def handler(req):
        if req.url.host == "hy.fan":
            return httpx.Response(301, headers={"location": "https://m.huya.com/657309?shareid=1&source=ios"})
        return httpx.Response(200, json=_huya())
    _mock(monkeypatch, handler)
    assert detect_platform(SHARE) == "huya"
    for text in (SHARE, "hy.fan/BRmjQpU"):
        assert HuyaWebAdapter().resolve_room(text, None).room_id == "657309"


def test_unknown_link_is_explained(monkeypatch):
    from app.recorder.douyin import DouyinWebAdapter
    with pytest.raises(AdapterError) as e:                  # the default adapter gets unknown links
        DouyinWebAdapter().resolve_room("看直播 https://live.example.com/1", None)
    assert e.value.kind == "not_found" and "不认识" in str(e.value)

    def down(req):
        raise httpx.ConnectError("down")
    _mock(monkeypatch, down)
    with pytest.raises(AdapterError) as e:
        DouyinWebAdapter().resolve_room("https://v.douyin.com/abc/", None)
    assert e.value.kind == "network"


# -------------------------------------------------------------- bilibili ---
def _codec(name, qn, accept=(10000, 250)):
    return {"codec_name": name, "current_qn": qn, "accept_qn": list(accept), "base_url": "/live/a.flv?",
            "url_info": [{"host": "https://n1.bilivideo.com", "extra": "e=1"}]}


def _bili(status=1, qn=250, nav=0, flags=5):
    def handler(req):
        p = req.url.path
        if req.url.host == "n1.bilivideo.com":
            assert "cookie" not in req.headers
            return httpx.Response(200, content=b"FLV\x01" + bytes([flags]) + b"\0\0\0\x09")
        if p.endswith("/get_info"):
            if req.url.params["room_id"] == "404":
                return httpx.Response(200, json={"code": 1, "message": "未找到该房间", "data": []})
            return httpx.Response(200, json={"code": 0, "data": {
                "room_id": 7734200, "uid": 9, "live_status": status, "title": "ASMR",
                "live_time": "2026-12-31 19:29:13"}})
        if p.endswith("/Master/info"):
            return httpx.Response(200, json={"code": 0, "data": {"info": {"uname": "UP主"}}})
        if p.endswith("/nav"):
            return httpx.Response(200, json={"code": nav, "data": {}})
        return httpx.Response(200, json={"code": 0, "data": {"playurl_info": {"playurl": {"stream": [
            {"format": [{"format_name": f, "codec": [{**_codec("avc", qn), "base_url": f"/live/a.{f}?"}]}
                        for f in ("ts", "fmp4")]},
            {"format": [{"format_name": "flv", "codec": [_codec("hevc", 10000), _codec("avc", qn)]}]}]}}}})
    return handler


def test_bilibili_audio_only_flv_is_not_recorded(monkeypatch):
    """Seen 2026-12-31 on two of six rooms: the FLV had sound but no picture, HLS had both."""
    _mock(monkeypatch, _bili(flags=4))
    st = BilibiliWebAdapter().get_live_status("7734200", "")
    assert st.stream_url == "https://n1.bilivideo.com/live/a.fmp4?e=1"


def test_bilibili_status_and_short_room_number(monkeypatch):
    _mock(monkeypatch, _bili())
    ad = BilibiliWebAdapter()
    info = ad.resolve_room("https://live.bilibili.com/6", None)
    assert info.room_id == "7734200" and info.display_name == "UP主"
    st = ad.get_live_status("7734200", "")
    assert st.is_live and st.stream_url == "https://n1.bilivideo.com/live/a.flv?e=1" and st.quality == "超清"
    assert st.live_key == "7734200-2026-12-31 19:29:13"
    with pytest.raises(AdapterError) as e:
        ad.resolve_room("404", None)
    assert e.value.kind == "not_found"
    _mock(monkeypatch, _bili(status=2))                     # replaying old videos is not a broadcast
    assert not ad.get_live_status("7734200", "").is_live


def test_bilibili_expired_cookie_falls_back_to_visitor(database, monkeypatch):
    from app.db import session_scope
    from app.models import LiveSource
    from app.security import encrypt
    monkeypatch.setattr(C, "anonymous_cookie", lambda force=False: pytest.fail("Douyin cookie requested"))
    with session_scope() as db:
        C.save_login(db, "ttwid=t; sessionid=douyin-secret", "manual")
        s = LiveSource(platform="bilibili", room_id="7734200", url="u", adapter="bilibili_web",
                       cookie_enc=encrypt("SESSDATA=old"))
        db.add(s)
        db.flush()
        sid, cands = s.id, C.candidates(db, s)
    try:
        assert cands == [("source", "SESSDATA=old"), ("anonymous", "")]       # never the Douyin login
        seen = _mock(monkeypatch, _bili(nav=-101))
        st, mode = C.status_with_fallback(session_scope, sid, BilibiliWebAdapter(), "7734200", cands)
        assert mode == "anonymous" and st.is_live
        assert {r.headers.get("cookie") for r in seen if r.url.host == "api.live.bilibili.com"} == {"SESSDATA=old", None}
        with session_scope() as db:
            assert db.get(LiveSource, sid).cookie_status == "invalid"
        _mock(monkeypatch, _bili(qn=10000))
        st, mode = C.status_with_fallback(session_scope, sid, BilibiliWebAdapter(), "7734200", cands)
        assert mode == "source" and st.quality == "原画"
    finally:
        with session_scope() as db:
            db.delete(db.get(LiveSource, sid))
            acc = C.get_account(db)
            acc.cookie_enc, acc.status = None, "unset"


# ------------------------------------------------------------------- api ---
def test_sources_api_platforms(database, monkeypatch):
    from fastapi.testclient import TestClient
    from app.db import session_scope
    from app.main import create_app
    from app.models import LiveSource
    client = TestClient(create_app())
    cred = {"username": "admin", "password": "Str0ng!Passw0rd"}
    r = client.post("/api/v1/auth/login", json=cred)
    if r.status_code != 200:
        r = client.post("/api/v1/setup/admin", json=cred)
    client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    monkeypatch.setattr(HuyaWebAdapter, "resolve_room", lambda self, u, c: RoomInfo("555000900", "虎牙主播", "u"))
    monkeypatch.setattr(HuyaWebAdapter, "get_live_status", lambda self, i, c: LiveStatus(is_live=False))

    link = "https://www.huya.com/555000900"
    r = client.post("/api/v1/sources/resolve", json={"url": link})         # default adapter is Douyin's
    assert r.status_code == 200, r.text
    assert (r.json()["platform"], r.json()["adapter"]) == ("huya", "huya_web")
    assert client.post("/api/v1/sources", json={"url": link, "room_id": "555000900"}).status_code == 422
    body = {"url": link, "room_id": "555000900", "adapter": "huya_web"}
    r = client.post("/api/v1/sources", json=body)
    assert r.status_code == 200 and r.json()["platform"] == "huya", r.text
    ids = [r.json()["id"]]
    assert client.post("/api/v1/sources", json=body).status_code == 409
    # the same number on another platform is a different room
    r = client.post("/api/v1/sources", json={"url": "https://live.douyin.com/555000900"})
    assert r.status_code == 200 and r.json()["platform"] == "douyin"
    ids.append(r.json()["id"])
    assert client.put(f"/api/v1/sources/{ids[0]}", json={**body, "adapter": "douyin_web"}).status_code == 422
    assert client.put(f"/api/v1/sources/{ids[0]}", json={**body, "note": "n"}).json()["note"] == "n"
    # without "解析" there is no reliable room number for the new platforms
    assert client.post("/api/v1/sources", json={"url": "123", "adapter": "bilibili_web"}).status_code == 422
    with session_scope() as db:
        for i in ids:
            db.delete(db.get(LiveSource, i))
