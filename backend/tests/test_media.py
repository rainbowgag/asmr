"""Integration tests with real FFmpeg and the real Silero model."""
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app.core import intervals as iv
from app.core.geometry import resolve_layout
from app.media import vad
from app.media.ffmpeg import ffprobe
from app.media.frames import best_frame, collect_frames
from app.media.qc import residual_speech_check, technical_check
from app.media.render import EncodeParams, Part, concat_parts, plan_parts, render_part, render_preview_frame

from .media_fixtures import delay_video, make_background, make_broadcast, make_sticker, split_ts

US = 1_000_000
CFG = vad.VadConfig()


@pytest.fixture(scope="module")
def broadcast(tmp_path_factory):
    d = tmp_path_factory.mktemp("bc")
    return make_broadcast(d / "bc.ts", 90, speech_at=[20, 60])


def _covered(segs, a, b):
    return iv.total(iv.intersect([(s.start_us, s.end_us) for s in segs], [(a, b)]))


def test_vad_finds_spliced_speech(broadcast):
    r = vad.analyze_file(broadcast, 0, CFG)
    assert abs(r.decoded_us - 90 * US) < 0.2 * US
    # >= 70% of each 4 s speech window is detected
    assert _covered(r.segments, 20 * US, 24 * US) > 2.8 * US
    assert _covered(r.segments, 60 * US, 64 * US) > 2.8 * US
    # noise + taps elsewhere: at most 0.5 s of false speech in total
    noise = iv.subtract([(0, 90 * US)], [(19 * US, 25 * US), (59 * US, 65 * US)])
    false_us = iv.total(iv.intersect([(s.start_us, s.end_us) for s in r.segments], noise))
    assert false_us < 0.5 * US, false_us


def test_vad_state_continues_across_files(broadcast, tmp_path):
    a, b = tmp_path / "seg_0.ts", tmp_path / "seg_1.ts"
    split_ts(broadcast, 62, a, b)
    pa, pb = ffprobe(a), ffprobe(b)
    r1 = vad.analyze_file(a, 0, CFG)
    r2 = vad.analyze_file(b, pa.duration_us, CFG, prev_state=r1.state_blob)
    segs = r1.segments + r2.segments
    # the speech that straddles the boundary (60-64 s) is covered on both sides
    assert _covered(segs, 60 * US, 64 * US) > 2.8 * US
    # boundary itself is inside a speech interval
    merged = iv.normalize([(s.start_us, s.end_us) for s in segs])
    assert any(s <= pa.duration_us <= e for s, e in merged)


def _fake_ffmpeg(monkeypatch, tmp_path, body: str):
    import dataclasses
    from app.config import get_settings
    script = tmp_path / "fake_ffmpeg.sh"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    s = dataclasses.replace(get_settings(), ffmpeg_bin=str(script))
    monkeypatch.setattr(vad, "get_settings", lambda: s)


def test_vad_survives_flood_of_decode_errors(monkeypatch, tmp_path):
    """3.flysub.org: a damaged recording made FFmpeg print errors without end; the unread
    stderr pipe filled up and the media worker hung for 3 days.  300 KB of errors, then audio."""
    _fake_ffmpeg(monkeypatch, tmp_path,
                 "head -c 300000 /dev/zero | tr '\\0' 'x' | fold -w 100 >&2\n"
                 "head -c 64000 /dev/zero")                       # 2 s of 16 kHz s16 silence
    r = vad.analyze_file(tmp_path / "any.ts", 0, CFG)
    assert abs(r.decoded_us - 2 * US) < 0.05 * US and r.decode_errors and r.segments == []


def test_vad_stops_a_stalled_decoder(monkeypatch, tmp_path):
    import time
    _fake_ffmpeg(monkeypatch, tmp_path, "head -c 32000 /dev/zero\nsleep 120")
    monkeypatch.setattr(vad, "STALL_S", 1)
    t = time.monotonic()
    with pytest.raises(RuntimeError, match="stalled"):
        vad.analyze_file(tmp_path / "any.ts", 0, CFG)
    assert time.monotonic() - t < 20


def _template(src_w, src_h, bg_id=1, st_id=2):
    box_h = 1080
    box_w = round(src_w / src_h * box_h)
    box_w -= box_w % 2
    return {
        "canvas": {"width": 1920, "height": 1080},
        "background": {"asset_id": bg_id, "fit": "cover", "color": "#000000"},
        "video": {"source_width": src_w, "source_height": src_h,
                  "crop_source_px": {"x": 0, "y": 0, "w": src_w, "h": src_h},
                  "x": 100, "y": 0, "width": box_w, "height": box_h, "keep_aspect": True},
        "stickers": [
            {"id": "a", "asset_id": st_id, "binding": "canvas", "rect": {"x": 1400, "y": 700, "w": 300, "h": 200},
             "opacity": 1.0, "z_index": 30, "visible": True},
        ],
        "audio_policy": {"boundary_fade_ms": 20},
    }


def test_render_concat_qc(broadcast, tmp_path):
    bg = make_background(tmp_path / "bg.png")
    st = make_sticker(tmp_path / "st.png")
    info = ffprobe(broadcast)
    layout = resolve_layout(_template(info.width, info.height), info.width, info.height)
    media = {1: [{"id": 7, "path": str(broadcast), "session_offset_us": 0, "duration_us": info.duration_us,
                  "width": info.width, "height": info.height, "audio_channels": 2, "run_no": 0}]}
    pieces = [{"order": 0, "session_id": 1, "start_us": 2 * US, "end_us": 6 * US},
              {"order": 1, "session_id": 1, "start_us": 30 * US, "end_us": 34 * US + 10_000}]
    enc = EncodeParams(preset="ultrafast")
    parts = plan_parts(pieces, media, enc.fps)
    assert [p.duration_us for p in parts] == [4 * US, 4 * US + 0]  # 4.01 s quantises to 4.0 s @30fps
    recs = [render_part(p, layout, {1: str(bg), 2: str(st)}, enc, 20, tmp_path) for p in parts]
    out = tmp_path / "final.mp4"
    concat_parts([r["path"] for r in recs], out, enc)
    rep = technical_check(out, sum(p.duration_us for p in parts), enc)
    assert rep["ok"], rep
    assert rep["av_diff_ms"] is None or rep["av_diff_ms"] <= 100

    # residual speech: the chosen windows contain no speech
    rs = residual_speech_check(out, rep["duration_us"], CFG, windows=4, window_s=2, max_ratio=0.02, seed=1)
    assert rs["ok"], rs


def _stream_lengths(path) -> tuple[int, int]:
    """(video frames, audio samples) actually stored in a file."""
    out = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                          "stream=codec_type,nb_read_frames:stream_tags=DURATION", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    import json
    st = {s["codec_type"]: s for s in json.loads(out)["streams"]}
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-f", "s16le", "-ac", "1", "-"],
                         capture_output=True, check=True).stdout
    return int(st["video"]["nb_read_frames"]), len(pcm) // 2


def test_parts_have_exact_lengths_when_audio_starts_late(broadcast, tmp_path):
    """芒果 #11: audio began 0.145 s after video; each part's audio overran its video a little,
    the overruns added up over the joined parts (123 ms) and QC failed on every re-render."""
    late = tmp_path / "late_audio.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(broadcast), "-itsoffset", "0.145", "-i", str(broadcast),
                    "-map", "0:v", "-map", "1:a", "-c", "copy", "-f", "mpegts", str(late)], check=True)
    bg = make_background(tmp_path / "bg.png")
    st = make_sticker(tmp_path / "st.png")
    info = ffprobe(late)
    layout = resolve_layout(_template(info.width, info.height), info.width, info.height)
    media = {1: [{"id": 7, "path": str(late), "session_offset_us": 0, "duration_us": info.duration_us,
                  "width": info.width, "height": info.height, "audio_channels": 2, "run_no": 0}]}
    pieces = [{"order": i, "session_id": 1, "start_us": a * US, "end_us": (a + 3) * US + 7_000}
              for i, a in enumerate((0, 10, 20, 30))]
    enc = EncodeParams(preset="ultrafast")
    parts = plan_parts(pieces, media, enc.fps)
    recs = [render_part(p, layout, {1: str(bg), 2: str(st)}, enc, 20, tmp_path) for p in parts]
    for p, r in zip(parts, recs):
        frames, samples = _stream_lengths(r["path"])
        n = round(p.duration_us * enc.fps / US)
        assert frames == n and samples == n * enc.audio_rate // enc.fps, (p.idx, frames, samples)
    out = tmp_path / "final.mp4"
    concat_parts([r["path"] for r in recs], out, enc)
    rep = technical_check(out, sum(p.duration_us for p in parts), enc)
    assert rep["ok"], rep
    assert rep["av_diff_ms"] is None or rep["av_diff_ms"] <= 30


def test_render_part_no_background_flash_when_video_starts_late(broadcast, tmp_path):
    """Shorts #13/#14: video began 0.25-1.6 s after audio, first frames showed the bare background."""
    src = delay_video(broadcast, tmp_path / "late.ts", 1.0)
    bg = make_background(tmp_path / "bg.png")
    st = make_sticker(tmp_path / "st.png")
    info = ffprobe(src)
    layout = resolve_layout(_template(info.width, info.height), info.width, info.height)
    part = Part(0, 0, 7, str(src), 0, 2 * US, 1, 0, True, True, info.width, info.height, 2)
    rec = render_part(part, layout, {1: str(bg), 2: str(st)}, EncodeParams(preset="ultrafast"), 20, tmp_path)
    first = tmp_path / "first.png"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", rec["path"], "-frames:v", "1", str(first)], check=True)
    v = layout.video
    box = np.asarray(Image.open(first).convert("RGB")).astype(int)[v.y:v.y + v.h, v.x:v.x + v.w]
    bg_box = np.asarray(Image.open(bg).convert("RGB")).astype(int)[v.y:v.y + v.h, v.x:v.x + v.w]
    assert np.abs(box - bg_box).mean() > 30   # video content, not the background


def test_preview_frame_matches_layout(broadcast, tmp_path):
    """A06: sticker edges in the real render land within 2 px of the layout."""
    bg = make_background(tmp_path / "bg.png")
    st = make_sticker(tmp_path / "st.png", hole=True)
    info = ffprobe(broadcast)
    layout = resolve_layout(_template(info.width, info.height), info.width, info.height)
    part = Part(0, 0, 7, str(broadcast), 5 * US, 1 * US, 1, 5 * US, False, False, info.width, info.height, 2)
    png = tmp_path / "prev.png"
    render_preview_frame(part, layout, {1: str(bg), 2: str(st)}, EncodeParams(preset="ultrafast"), png)
    im = np.asarray(Image.open(png).convert("RGB")).astype(int)
    assert im.shape == (1080, 1920, 3)
    red = (im[:, :, 0] > 200) & (im[:, :, 1] < 80) & (im[:, :, 2] < 80)
    red[:, :layout.video.x + layout.video.w] = False   # testsrc2's red bar inside the video box
    ys, xs = np.nonzero(red)
    assert abs(xs.min() - 1400) <= 2 and abs(xs.max() - 1699) <= 2
    assert abs(ys.min() - 700) <= 2 and abs(ys.max() - 899) <= 2
    # transparent hole shows the background, not black or red
    cy, cx = 800, 1550
    assert not red[cy, cx]
    assert im[cy, cx].sum() > 60
    # video box: left edge at x=100
    vid_col = im[540, 99:103]
    assert vid_col.std() > 0  # an edge exists around x=100


def test_frames_pick_best(broadcast, tmp_path):
    info = ffprobe(broadcast)
    parts = [{"media_id": 7, "media_path": str(broadcast), "file_start_us": 0, "duration_us": 80 * US,
              "session_id": 1, "session_start_us": 0}]
    fr = collect_frames(parts, 5, tmp_path, {"x": 0, "y": 0, "w": info.width, "h": info.height})
    assert len(fr) == 5
    b = best_frame(fr)
    assert b is not None and Path(b.path).exists()


def test_plan_parts_tolerates_segment_seam():
    """Files of one run can leave a ~0.1 s hole at the seam; planning merges
    such seams, so mapping must accept them instead of failing forever."""
    US = 1_000_000
    media = {3: [
        {"id": 1, "path": "a.ts", "session_offset_us": 0, "duration_us": 900_200_000, "width": 1080, "height": 1920,
         "audio_channels": 2, "run_no": 0},
        {"id": 2, "path": "b.ts", "session_offset_us": 900_300_000, "duration_us": 901_400_000, "width": 1080,
         "height": 1920, "audio_channels": 2, "run_no": 0},
    ]}
    piece = {"order": 0, "session_id": 3, "start_us": 307_480_000, "end_us": 1_131_900_000}
    parts = plan_parts([piece], media, 30)
    assert [p.media_id for p in parts] == [1, 2]
    assert abs(sum(p.duration_us for p in parts) - (piece["end_us"] - piece["start_us"])) < 200_000
    # a real gap (seconds) is still refused
    media[3][1]["session_offset_us"] = 905 * US
    import pytest as _pt
    from app.media.ffmpeg import FFmpegError
    with _pt.raises(FFmpegError):
        plan_parts([piece], media, 30)


def test_mix_bgm_loops_and_trims(tmp_path):
    """7 s of music under a 20 s video: the music repeats to fill the video and
    the result is exactly as long as the video."""
    import subprocess
    from app.media.ffmpeg import ffprobe
    from app.media.render import mix_bgm
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=320x240:r=30:d=20",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "20", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(video)], check=True)
    music = tmp_path / "m.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=7",
                    "-ac", "2", str(music)], check=True)
    out = tmp_path / "out.mp4"
    mix_bgm(video, str(music), out, EncodeParams(), 20_000_000, volume=0.5, fade_out_s=2)
    info = ffprobe(out)
    assert abs(info.duration_us - 20_000_000) < 150_000
    # the music is audible near the end (i.e. it was repeated past its 7 s length)
    r = subprocess.run(["ffmpeg", "-v", "info", "-ss", "15", "-t", "2", "-i", str(out), "-af", "volumedetect",
                        "-f", "null", "-"], capture_output=True, text=True)
    mean = float(r.stderr.split("mean_volume:")[1].split("dB")[0])
    assert mean > -40, mean


def test_preview_frame_zoomed_box(broadcast, tmp_path):
    """A video box larger than the canvas renders (zoom) instead of failing."""
    bg = make_background(tmp_path / "bg.png")
    st = make_sticker(tmp_path / "st.png")
    info = ffprobe(broadcast)
    t = _template(info.width, info.height)
    t["video"].update({"x": -200, "y": -540, "width": t["video"]["width"] * 2, "height": 2160})
    layout = resolve_layout(t, info.width, info.height)
    assert layout.video.y == 0 and layout.video.h == 1080
    part = Part(0, 0, 7, str(broadcast), 5 * US, 1 * US, 1, 5 * US, False, False, info.width, info.height, 2)
    png = tmp_path / "zoom.png"
    render_preview_frame(part, layout, {1: str(bg), 2: str(st)}, EncodeParams(preset="ultrafast"), png)
    assert Image.open(png).size == (1920, 1080)


def test_mix_bgm_stops_before_outro(tmp_path):
    import subprocess
    from app.media.render import mix_bgm
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=320x240:r=30:d=10",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "10", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(video)], check=True)
    music = tmp_path / "m.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-ac", "2", str(music)], check=True)
    out = tmp_path / "out.mp4"
    mix_bgm(video, str(music), out, EncodeParams(), 10_000_000, volume=0.5, fade_out_s=0, music_us=6_000_000)

    def mean(ss, t):
        r = subprocess.run(["ffmpeg", "-v", "info", "-ss", str(ss), "-t", str(t), "-i", str(out), "-af",
                            "volumedetect", "-f", "null", "-"], capture_output=True, text=True)
        return float(r.stderr.split("mean_volume:")[1].split("dB")[0])
    assert mean(4.5, 1) > -40          # looped past its 4 s length
    assert mean(7.5, 2) < -80          # silent during the outro part


def test_plan_parts_piece_ending_inside_seam_hole():
    """Job #15: a piece that ends inside the ~0.1 s hole between two files
    overlaps only one file; it must still map instead of blocking the job."""
    media = {5: [
        {"id": 1, "path": "a.ts", "session_offset_us": 0, "duration_us": 900_600_000, "width": 1080, "height": 1920,
         "audio_channels": 2, "run_no": 0},
        {"id": 2, "path": "b.ts", "session_offset_us": 900_700_000, "duration_us": 900_300_000, "width": 1080,
         "height": 1920, "audio_channels": 2, "run_no": 0},
    ]}
    piece = {"order": 1, "session_id": 5, "start_us": 765_172_000, "end_us": 900_689_556}
    parts = plan_parts([piece], media, 30)
    assert [p.media_id for p in parts] == [1]
    piece2 = {"order": 2, "session_id": 5, "start_us": 900_650_000, "end_us": 1_000_000_000}
    assert [p.media_id for p in plan_parts([piece2], media, 30)] == [2]


def test_render_part_after_resolution_switch(broadcast, tmp_path):
    """A stream that switched to a lower resolution renders with the template's crop scaled
    to the smaller picture (the job builds one layout per source size)."""
    bg = make_background(tmp_path / "bg.png")
    st = make_sticker(tmp_path / "st.png")
    info = ffprobe(broadcast)
    small = tmp_path / "small.ts"
    sw, sh = info.width // 2 // 2 * 2, info.height // 2 // 2 * 2
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(broadcast), "-t", "8", "-vf", f"scale={sw}:{sh}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-f", "mpegts", str(small)], check=True)
    tpl = _template(info.width, info.height)
    # zoomed-in crop, made on the full-size picture
    tpl["video"]["crop_source_px"] = {"x": info.width * 0.25, "y": info.height * 0.25,
                                      "w": info.width * 0.5, "h": info.height * 0.5}
    big, low = resolve_layout(tpl, info.width, info.height), resolve_layout(tpl, sw, sh)
    assert big.crop.x + big.crop.w > sw            # the full-size crop would not fit the small picture
    assert low.crop.x + low.crop.w <= sw and low.crop.y + low.crop.h <= sh
    assert abs(low.crop.w * 2 - big.crop.w) <= 4 and low.video == big.video
    media = {1: [{"id": 8, "path": str(small), "session_offset_us": 0, "duration_us": ffprobe(small).duration_us,
                  "width": sw, "height": sh, "audio_channels": 2, "run_no": 0}]}
    enc = EncodeParams(preset="ultrafast")
    parts = plan_parts([{"order": 0, "session_id": 1, "start_us": 1 * US, "end_us": 4 * US}], media, enc.fps)
    rec = render_part(parts[0], low, {1: str(bg), 2: str(st)}, enc, 20, tmp_path)
    out = ffprobe(rec["path"])
    assert (out.width, out.height) == (1920, 1080)


def test_render_part_with_resolution_switch_inside_file(broadcast, tmp_path):
    """One recording file whose picture shrinks half-way (job 102 on 2.yaml.uk: 1088x1920 ->
    720x1270 inside seg_00007.ts).  The crop made for the probed size must still fit."""
    bg = make_background(tmp_path / "bg.png")
    st = make_sticker(tmp_path / "st.png")
    info = ffprobe(broadcast)
    sw, sh = info.width * 2 // 3 // 2 * 2, info.height * 2 // 3 // 2 * 2
    a, b = tmp_path / "a.ts", tmp_path / "b.ts"
    # the second half continues the first half's timestamps, as in a live stream
    for src_args, out in ((["-t", "3"], a),
                          (["-t", "3", "-vf", f"scale={sw}:{sh}", "-output_ts_offset", "3"], b)):
        pre = ["-ss", "3"] if out is b else []
        subprocess.run(["ffmpeg", "-v", "error", "-y", *pre, "-i", str(broadcast), *src_args, "-c:v", "libx264",
                        "-preset", "ultrafast", "-c:a", "aac", "-f", "mpegts", str(out)], check=True)
    joined = tmp_path / "joined.ts"
    joined.write_bytes(a.read_bytes() + b.read_bytes())    # how a live TS segment carries the switch
    assert (ffprobe(joined).width, ffprobe(joined).height) == (info.width, info.height)
    tpl = _template(info.width, info.height)
    tpl["video"]["crop_source_px"] = {"x": info.width * 0.25, "y": info.height * 0.25,
                                      "w": info.width * 0.7, "h": info.height * 0.7}
    lay = resolve_layout(tpl, info.width, info.height)
    assert lay.crop.x + lay.crop.w > sw            # would not fit the smaller second half
    media = {1: [{"id": 9, "path": str(joined), "session_offset_us": 0, "duration_us": ffprobe(joined).duration_us,
                  "width": info.width, "height": info.height, "audio_channels": 2, "run_no": 0}]}
    enc = EncodeParams(preset="ultrafast")
    parts = plan_parts([{"order": 0, "session_id": 1, "start_us": 1 * US, "end_us": 5 * US}], media, enc.fps)
    rec = render_part(parts[0], lay, {1: str(bg), 2: str(st)}, enc, 20, tmp_path)
    out = ffprobe(rec["path"])
    assert (out.width, out.height) == (1920, 1080) and out.duration_us >= 3.9 * US