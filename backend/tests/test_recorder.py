import json
import time

from app.recorder.douyin import DouyinWebAdapter
from app.recorder.process import RecordingProcess

from .media_fixtures import make_broadcast


def test_segment_muxer_close_signal(tmp_path):
    src = make_broadcast(tmp_path / "live.ts", 25, speech_at=[])
    rp = RecordingProcess(tmp_path / "run_000", str(src), {}, segment_seconds=10)
    rp.start_record()
    deadline = time.time() + 60
    while rp.alive() and time.time() < deadline:
        time.sleep(0.2)
    segs = rp.list_closed_segments()
    assert [s.seq for s in segs] == [0, 1, 2]
    assert segs[0].start_us == 0
    assert abs(segs[1].start_us - segs[0].end_us) < 100_000          # contiguous
    assert abs(segs[-1].end_us - 25_000_000) < 600_000
    assert rp.list_closed_segments() == []                           # each reported once
    assert rp.recover_unlisted(segs[-1].end_us) == []                # nothing orphaned


def test_douyin_parse_enter_live_and_offline():
    live = {"status_code": 0, "data": {"user": {"nickname": "主播"}, "data": [{
        "status": 2, "id_str": "7300000000000000001", "title": "ASMR 耳かき",
        "stream_url": {"flv_pull_url": {"HD1": "https://pull/hd.flv", "FULL_HD1": "https://pull/fhd.flv"},
                       "live_core_sdk_data": {"pull_data": {"stream_data": json.dumps(
                           {"data": {"origin": {"main": {"flv": "https://pull/origin.flv"}}}})}}}}]}}
    st = DouyinWebAdapter.parse_enter(live)
    assert st.is_live and st.stream_url == "https://pull/origin.flv" and st.quality == "ORIGIN"
    assert st.live_key == "7300000000000000001" and st.anchor == "主播"
    assert "stream_url" not in st.public()
    off = {"status_code": 0, "data": {"user": {"nickname": "主播"}, "data": [{"status": 4, "id_str": "1"}]}}
    assert DouyinWebAdapter.parse_enter(off).is_live is False
    no_origin = {"status_code": 0, "data": {"data": [{"status": 2, "id_str": "9", "stream_url": {
        "flv_pull_url": {"HD1": "https://pull/hd.flv", "FULL_HD1": "https://pull/fhd.flv"}}}]}}
    assert DouyinWebAdapter.parse_enter(no_origin).stream_url == "https://pull/fhd.flv"
