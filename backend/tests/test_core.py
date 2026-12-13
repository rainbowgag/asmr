import json
from pathlib import Path

import pytest

from app.core import intervals as iv
from app.core.selection import Candidate, select_ranges, US
from app.core import geometry as g
from app.core.template_schema import TemplateSpec, default_template
from app.core import titles as t

MIN = 60 * US


# ---------------- intervals ----------------
def test_normalize_merges_touching_and_overlapping():
    assert iv.normalize([(5, 10), (0, 5), (8, 12), (20, 20)]) == [(0, 12)]


def test_subtract_basic():
    assert iv.subtract([(0, 100)], [(10, 20), (50, 60)]) == [(0, 10), (20, 50), (60, 100)]
    assert iv.subtract([(0, 100)], [(-5, 200)]) == []
    assert iv.subtract([(0, 10), (20, 30)], [(5, 25)]) == [(0, 5), (25, 30)]


def test_pad_clamps():
    assert iv.pad([(10, 20), (30, 40)], 6, 6, lo=0, hi=45) == [(4, 45)]


def test_intersect():
    assert iv.intersect([(0, 10), (20, 30)], [(5, 25)]) == [(5, 10), (20, 25)]


# ---------------- selection (A03) ----------------
def _cands(minutes, gap_min=1):
    out, cur = [], 0
    for m in minutes:
        out.append(Candidate(1, 1, cur, cur + m * MIN, wall_start_us=1_700_000_000 * US))
        cur += m * MIN + gap_min * MIN
    return out


def test_a03_26_19_12_then_3():
    # chronological order deliberately different from length order
    cands = _cands([12, 26, 8, 19])
    r = select_ranges(cands, 60 * MIN)
    assert r.ok
    lens = [p.length_us // MIN for p in r.pieces]
    # output is chronological: 12, 26, 8->3, 19
    assert lens == [12, 26, 3, 19]
    assert r.total_us == 60 * MIN
    starts = [p.start_us for p in r.pieces]
    assert starts == sorted(starts)
    # last-taken piece uses the head of its range
    eight = cands[2]
    p3 = r.pieces[2]
    assert p3.start_us == eight.start_us and p3.end_us == eight.start_us + 3 * MIN
    assert not iv.any_overlap([(p.start_us, p.end_us) for p in r.pieces])


def test_shortfall_waits_by_default():
    r = select_ranges(_cands([10, 10]), 60 * MIN)
    assert not r.ok and "insufficient" in r.reason


def test_short_ranges_below_min_tier_ignored():
    r = select_ranges(_cands([0.5] * 200), 60 * MIN)
    assert not r.ok


def test_max_segments():
    r = select_ranges(_cands([2] * 40), 60 * MIN, max_segments=20)
    assert not r.ok and "too_many_segments" in r.reason


def test_allow_short():
    r = select_ranges(_cands([20, 15]), 60 * MIN, allow_short=True, min_total_us=30 * MIN)
    assert r.ok and r.total_us == 35 * MIN and r.reason == "short_version"


def test_deterministic_tie_break():
    a = select_ranges(_cands([10, 10, 10, 10, 10, 10, 10]), 60 * MIN)
    b = select_ranges(_cands([10, 10, 10, 10, 10, 10, 10]), 60 * MIN)
    assert a.to_json() == b.to_json()
    # equal lengths -> earliest first; the 7th range is unused
    assert [p.order for p in a.pieces] == list(range(6))
    assert a.pieces[-1].start_us < _cands([10] * 7)[6].start_us


# ---------------- geometry ----------------
VECTORS = json.loads((Path(__file__).parent / "geometry_vectors.json").read_text())


@pytest.mark.parametrize("case", VECTORS["video_sticker"])
def test_video_sticker_vectors(case):
    vb = g.Rect(**case["video_box"])
    r = g.video_sticker_to_canvas(vb, *case["uvwh"])
    assert r.as_dict() == pytest.approx(case["canvas"])
    back = g.canvas_to_video_sticker(vb, r)
    assert back == pytest.approx(tuple(case["uvwh"]))


@pytest.mark.parametrize("case", VECTORS["layouts"])
def test_layout_vectors(case):
    lay = g.resolve_layout(case["template"], case["src_w"], case["src_h"])
    assert lay.as_dict() == case["expected"]


def test_migrate_crop_same_aspect():
    c = g.migrate_crop(g.Rect(100, 200, 540, 960), 1080, 1920, 720, 1280)
    assert (c.x, c.y, c.w, c.h) == pytest.approx((66.666, 133.333, 360, 640), rel=1e-3)


def test_migrate_crop_aspect_change_blocks():
    with pytest.raises(g.LayoutError):
        g.migrate_crop(g.Rect(0, 0, 1080, 1920), 1080, 1920, 1920, 1080)


def test_migrate_crop_aspect_change_adapts_for_live():
    """5.ylove.cc: a Shorts template made on 1920x1088 footage, the broadcast switched to 1440x1088."""
    strip = g.Rect(654, 0, 612, 1088)                         # vertical strip, centre x = 960
    c = g.migrate_crop(strip, 1920, 1088, 1440, 1088, adapt=True)
    assert (c.w, c.h) == pytest.approx((612, 1088))           # same size: it still fits
    assert c.x + c.w / 2 == pytest.approx(720)                # same relative position (centre)
    full = g.migrate_crop(g.Rect(0, 0, 1920, 1088), 1920, 1088, 1440, 1088, adapt=True)
    assert (full.w, full.h) == pytest.approx((1440, 816))     # shape kept, shrunk to fit the width
    assert full.y == pytest.approx(136) and full.x == 0       # centred vertically
    edge = g.migrate_crop(g.Rect(1300, 0, 612, 1088), 1920, 1088, 1440, 1088, adapt=True)
    assert edge.x + edge.w <= 1440 and edge.w == pytest.approx(612)   # moved inside the picture


def test_zoomed_shorts_template_on_narrower_live_picture():
    """The real 5.ylove.cc Shorts template: the whole 1920x1088 picture in a video box wider than
    the 1080x1920 canvas, so only a centre square shows.  On 1440x1088 it shows the same square."""
    spec = TemplateSpec(**default_template()).model_dump()
    spec["canvas"] = {**spec["canvas"], "width": 1080, "height": 1920}
    box_w = 1080 * 1920 / 1090
    spec["video"] = {**spec["video"], "x": (1080 - box_w) / 2, "y": 324, "width": box_w, "height": 1078,
                     "source_width": 1920, "source_height": 1088,
                     "crop_source_px": {"x": 0, "y": 0, "w": 1920, "h": 1088}}
    spec["stickers"] = []
    wide = g.resolve_layout(spec, 1920, 1088)
    with pytest.raises(g.LayoutError):
        g.resolve_layout(spec, 1440, 1088)                       # library videos: still refused
    narrow = g.resolve_layout(spec, 1440, 1088, adapt=True)
    assert (narrow.crop.w, narrow.crop.h) == (wide.crop.w, wide.crop.h) and narrow.video == wide.video
    assert abs((narrow.crop.x + narrow.crop.w / 2) - 720) <= 2   # centred like before


def test_default_template_valid():
    spec = TemplateSpec(**default_template())
    lay = g.resolve_layout(spec.model_dump(), 1080, 1920)
    assert lay.video.h == 1080 and lay.video.w % 2 == 0


# ---------------- titles ----------------
POL = t.TitlePolicy(content_tags=["タッピング", "tapping"])
GOOD = "【ASMR】木のタッピング音でゆったり60分｜作業用や睡眠用のBGMにどうぞ 心地よい音に包まれる夜 wood tapping ASMR"


def test_good_title_ok():
    c = t.check_title(GOOD, [], POL)
    assert c.ok, c.reasons


def test_duplicate_after_normalisation():
    variant = GOOD.replace("60", "６０").replace("ASMR", "asmr")
    assert "duplicate" in t.check_title(variant, [GOOD], POL).reasons


def test_near_duplicate_date_change():
    a = "【ASMR】2026年10月24日 木のタッピング音でゆったり60分｜作業用や睡眠用のBGMにどうぞ 心地よい夜 tapping"
    b = "【ASMR】2026年10月25日 木のタッピング音でゆったり60分｜作業用や睡眠用のBGMにどうぞ 心地よい夜 tapping"
    assert "too_similar" in t.check_title(b, [a], POL).reasons


def test_medical_and_unverified_claims():
    r = t.check_title("【ASMR】不眠症が治る耳かき音でぐっすり60分｜作業用や睡眠用のBGMにどうぞ ear cleaning", [], POL)
    assert "medical_claim" in r.reasons
    assert "unverified_claim:ear_cleaning" in r.reasons
    r2 = t.check_title(GOOD + " 囁きなし", [], POL)
    assert "unverified_claim:no_talking" in r2.reasons
    pol2 = t.TitlePolicy(content_tags=POL.content_tags, no_talking_verified=True)
    r3 = t.check_title(GOOD + " 囁きなし", [], pol2)
    assert "unverified_claim:no_talking" not in r3.reasons


def test_any_language_allowed_prompt_decides():
    """The title prompt decides the language: English or Chinese titles are not rejected for it."""
    assert t.check_title("Relaxing wood tapping sounds for deep sleep and study, sixty minutes long ASMR", [], POL).ok
    assert t.detect_language(GOOD) == "ja"
    assert t.detect_language("沉浸在哄睡助眠的声音里｜安静放松的睡前时光 ASMR") == "zh"
    assert t.detect_language("Relaxing tapping ASMR・60 min") == "en"
    assert t.detect_language("60 / 2") is None


def test_prompt_language():
    """耳边: the title prompt said "标题为英文" but the fallback (and the Shorts) stayed Japanese."""
    from app import settings_store
    assert t.prompt_language("每次自由创作 5 个标题。标题为英文，保留 ASMR。short_cover_text_ja：自然日文封面短语") == "en"
    assert t.prompt_language(settings_store.DEFAULT_TITLE_PROMPT) == "ja"          # 日文为主要语言
    assert t.prompt_language(settings_store.LEGACY_SHORTS_TITLE_PROMPT) == "ja"
    assert t.prompt_language("请用中文撰写标题") == "zh"
    assert t.prompt_language("Write 5 titles in English.") == "en"
    assert t.prompt_language("生成 5 个 ASMR 标题") is None
    en = t.fallback_title([], ["哄睡"], ["deepsleep", "ear cleaning"], 60, 3, [], POL, language="en")
    assert t.detect_language(en) == "en" and "deepsleep ear cleaning" in en and "60" in en and len(en) <= 100


def test_length_and_chars():
    assert any(x.startswith("too_long") for x in t.check_title("あ" * 101, [], POL).reasons)
    assert "forbidden_char" in t.check_title(GOOD.replace("ASMR】", "ASMR>"), [], POL).reasons


def test_fallback_twenty_unique():
    hist: list[str] = []
    for n in range(1, 21):
        title = t.fallback_title([], ["タッピング"], ["tapping"], 60, n, hist, POL)
        assert len(title) <= 100
        hist.append(title)
    assert len({t.normalize(h) for h in hist}) == 20


def test_fallback_follows_title_language():
    """秋水: the prompt asked for Chinese titles, but the built-in fallback titles were always Japanese."""
    zh = t.fallback_title([], ["哄睡", "助眠"], ["Deepsleep"], 19, 13, [], POL, language="zh")
    ja = t.fallback_title([], ["哄睡", "助眠"], ["Deepsleep"], 19, 13, [], POL)
    kana = lambda s: any(0x3040 <= ord(c) <= 0x30FF for c in s)   # noqa: E731
    assert not kana(zh) and "哄睡·助眠" in zh and "19" in zh
    assert kana(ja)
    # with Chinese-sized lengths a 20-character Chinese title is fine
    zh_pol = t.TitlePolicy(min_len=15, target_min=30, target_max=60)
    assert t.check_title("沉浸在哄睡助眠的声音里｜安静放松的睡前时光", [], zh_pol).ok
    assert "too_short:21" in t.check_title("沉浸在哄睡助眠的声音里｜安静放松的睡前时光", [], POL).reasons
    assert "medical_claim" in t.check_title("治愈失眠症的助眠声音｜安静放松的睡前时光", [], zh_pol).reasons


def test_crop_outside_frame_is_clamped_not_refused():
    from app.core.template_schema import TemplateSpec, default_template
    spec = default_template(1080, 1920)
    spec["video"]["crop_source_px"] = {"x": 300, "y": -50, "w": 1000, "h": 1500}
    s = TemplateSpec(**spec)
    c = s.video.crop_source_px
    assert c.x + c.w <= 1080 and c.y >= 0 and c.w == 1000 and c.h == 1500
    # keep_aspect: the box follows the crop's shape instead of failing
    assert abs(s.video.width / s.video.height - 1000 / 1500) < 0.01


def test_zoomed_video_box_larger_than_canvas():
    from app.core.geometry import resolve_layout
    from app.core.template_schema import TemplateSpec, default_template
    spec = default_template(1080, 1920)
    # 2x zoom: the box is 1216x2160 centred on a 1920x1080 canvas
    spec["video"].update({"x": 352, "y": -540, "width": 1216, "height": 2160})
    lay = resolve_layout(TemplateSpec(**spec).model_dump(), 1080, 1920)
    assert (lay.video.x, lay.video.y, lay.video.w, lay.video.h) == (352, 0, 1216, 1080)
    # only the middle half of the source height is used
    assert lay.crop.x == 0 and lay.crop.w == 1080
    assert abs(lay.crop.y - 480) <= 2 and abs(lay.crop.h - 960) <= 2
