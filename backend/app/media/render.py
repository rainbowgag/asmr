"""Per-part compositing and final concat.

Every selected piece is split into "parts" (one per recording file it touches).
Each part is decoded from an accurate seek point, cropped/scaled, composited
over the background with stickers, and encoded ONCE with fixed parameters.
Parts carry PCM audio so the final concat copies video and encodes AAC a
single time -- no per-part AAC priming, so A/V sync does not drift.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Callable

from ..core.geometry import Layout
from .ffmpeg import FFmpegError, ffprobe, run_ffmpeg, sha256_file


@dataclass
class Part:
    idx: int
    piece_order: int
    media_id: int
    media_path: str
    file_start_us: int     # seek position inside the media file
    duration_us: int       # frame-quantised
    session_id: int
    session_start_us: int  # position on the session timeline (for mapping back)
    fade_in: bool
    fade_out: bool
    src_w: int
    src_h: int
    audio_channels: int

    def to_json(self) -> dict:
        return asdict(self)


@dataclass
class EncodeParams:
    width: int = 1920
    height: int = 1080
    fps: int = 30
    preset: str = "veryfast"
    crf: int = 21
    gop: int = 60
    audio_bitrate: str = "192k"
    audio_rate: int = 48000
    threads: int = 0

    @classmethod
    def from_settings(cls, d: dict) -> "EncodeParams":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


SEAM_TOL_US = 350_000


def quantize_us(us: int, fps: int) -> int:
    frames = max(1, round(us * fps / 1_000_000))
    return frames * 1_000_000 // fps


def plan_parts(pieces: list[dict], media_by_session: dict[int, list[dict]], fps: int) -> list[Part]:
    """Map selection pieces (session timeline) onto recording files.

    ``media_by_session[session_id]`` is a list of dicts with keys
    id, path, session_offset_us, duration_us, width, height, audio_channels, run_no.
    """
    parts: list[Part] = []
    for piece in sorted(pieces, key=lambda p: p["order"]):
        files = sorted(media_by_session[piece["session_id"]], key=lambda m: m["session_offset_us"])
        segs = []
        for m in files:
            f0 = m["session_offset_us"]
            f1 = f0 + int(m["duration_us"])
            a, b = max(piece["start_us"], f0), min(piece["end_us"], f1)
            if b - a > 0:
                segs.append((m, a, b))
        covered = sum(b - a for _, a, b in segs)
        # consecutive segment files of one run can leave tiny holes at the seam
        # (~0.1 s); material planning treats seams up to 0.3 s as continuous.
        # A piece may also start/end inside such a hole, so judge every hole
        # (interior or at the piece edges) individually.
        holes, cur = [], piece["start_us"]
        for _, a, b in segs:
            if a > cur:
                holes.append(a - cur)
            cur = max(cur, b)
        if piece["end_us"] > cur:
            holes.append(piece["end_us"] - cur)
        if not segs or any(h > SEAM_TOL_US + 50_000 for h in holes):
            raise FFmpegError(f"piece {piece['order']} not fully covered by recordings "
                              f"({covered} of {piece['end_us'] - piece['start_us']} us)")
        for j, (m, a, b) in enumerate(segs):
            d = quantize_us(b - a, fps)
            if d < 1_000_000 // fps:
                continue
            parts.append(Part(
                idx=len(parts), piece_order=piece["order"], media_id=m["id"], media_path=m["path"],
                file_start_us=a - m["session_offset_us"], duration_us=d,
                session_id=piece["session_id"], session_start_us=a,
                fade_in=(j == 0), fade_out=(j == len(segs) - 1),
                src_w=int(m["width"]), src_h=int(m["height"]),
                audio_channels=int(m.get("audio_channels") or 2),
            ))
    return parts


def _sec(us: int) -> str:
    return f"{us / 1_000_000:.6f}"


def _frames(us: int, fps: int) -> int:
    return max(1, round(us * fps / 1_000_000))


# A still image is decoded and scaled once, then repeated as a stream; re-decoding
# and lanczos-scaling it for every frame cost ~40% of the render time.
def _hold(fps: int) -> str:
    return f",loop=loop=-1:size=1,setpts=N/{fps}/TB"


def build_part_args(part: Part, layout: Layout, asset_paths: dict[int, str], enc: EncodeParams,
                    fade_ms: int, out_path: str, preview_frames: int | None = None) -> list[str]:
    """FFmpeg arguments that render one part (or a single preview frame)."""
    W, H, fps = layout.canvas_w, layout.canvas_h, enc.fps
    D = part.duration_us
    dur = _sec(D)
    args: list[str] = ["-ss", _sec(part.file_start_us), "-t", dur, "-i", part.media_path]
    inputs = 1
    fc: list[str] = []

    if layout.background_asset_id is not None:
        args += ["-i", asset_paths[layout.background_asset_id]]
        bg_in = inputs
        inputs += 1
        if layout.background_fit == "contain":
            fc.append(f"[{bg_in}:v]scale={W}:{H}:force_original_aspect_ratio=decrease:flags=lanczos,"
                      f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color={layout.background_color},"
                      f"setsar=1,format=yuv420p{_hold(fps)}[bg]")
        else:
            fc.append(f"[{bg_in}:v]scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,"
                      f"crop={W}:{H},setsar=1,format=yuv420p{_hold(fps)}[bg]")
    else:
        fc.append(f"color=c={layout.background_color}:s={W}x{H}:r={fps}:d={dur},format=yuv420p[bg]")

    c, v = layout.crop, layout.video
    # After seeking into a live recording the first decodable video frame can
    # arrive up to ~2 s after the audio; start_time=0 repeats that frame back to
    # t=0 so the overlay never shows the bare background (black) at the start.
    # A live stream can change resolution in the middle of a file (1088x1920 -> 720x1270 seen
    # on Douyin); FFmpeg then rebuilds the filters with the new size and a crop made for the
    # probed size no longer fits.  Scaling to the probed size first keeps every frame at the
    # size the layout was made for (a no-op pass-through while the size is unchanged).
    norm = f"scale={part.src_w}:{part.src_h}:flags=lanczos," if part.src_w and part.src_h else ""
    fc.append(f"[0:v]{norm}crop={c.w}:{c.h}:{c.x}:{c.y},scale={v.w}:{v.h}:flags=lanczos,setsar=1,"
              f"fps={fps}:start_time=0[vid]")
    fc.append(f"[bg][vid]overlay=x={v.x}:y={v.y}:shortest=1:eof_action=endall[c0]")

    cur = "c0"
    for i, st in enumerate(layout.stickers):
        args += ["-i", asset_paths[st.asset_id]]
        sin = inputs
        inputs += 1
        chain = f"[{sin}:v]format=rgba,scale={st.scale_w}:{st.scale_h}:flags=lanczos"
        if st.crop is not None:
            chain += f",crop={st.crop.w}:{st.crop.h}:{st.crop.x}:{st.crop.y}"
        if st.opacity < 0.999:
            chain += f",colorchannelmixer=aa={st.opacity:.3f}"
        chain += f"{_hold(fps)}[s{i}]"
        fc.append(chain)
        nxt = f"c{i + 1}"
        fc.append(f"[{cur}][s{i}]overlay=x={st.x}:y={st.y}:format=auto:eof_action=pass[{nxt}]")
        cur = nxt
    # Exactly N frames and N * rate / fps samples per part: the parts are joined by
    # stream copy, so any audio/video length difference would add up across them.
    n = _frames(D, fps)
    samples = n * enc.audio_rate // fps
    fc.append(f"[{cur}]format=yuv420p,setsar=1,tpad=stop_mode=clone:stop=-1,trim=end_frame={n}[vout]")

    layout_name = "mono" if part.audio_channels == 1 else "stereo"
    # audio that starts later than the video (seen in live recordings) is filled with silence
    # from t=0, keeping it in sync instead of shifting it forward
    achain = (f"[0:a]aresample={enc.audio_rate}:async=1:first_pts=0,"
              f"aformat=sample_fmts=s16:channel_layouts={layout_name}")
    fd = fade_ms / 1000.0
    if fd > 0 and part.fade_in:
        achain += f",afade=t=in:st=0:d={fd:.3f}"
    if fd > 0 and part.fade_out:
        achain += f",afade=t=out:st={max(0.0, D / 1e6 - fd):.6f}:d={fd:.3f}"
    achain += f",apad=whole_len={samples},atrim=end_sample={samples}[aout]"
    if not preview_frames:
        fc.append(achain)

    args += ["-filter_complex", ";".join(fc), "-map", "[vout]"]
    if preview_frames:
        args += ["-frames:v", str(preview_frames)]
        if preview_frames == 1:
            args += ["-update", "1", out_path]
            return args
    else:
        args += ["-map", "[aout]"]
    args += [
        "-t", dur,
        "-c:v", "libx264", "-preset", enc.preset, "-crf", str(enc.crf),
        "-g", str(enc.gop), "-keyint_min", str(enc.gop), "-sc_threshold", "0",
        "-pix_fmt", "yuv420p", "-r", str(fps),
    ]
    if enc.threads:
        args += ["-threads", str(enc.threads)]
    if not preview_frames:
        args += ["-c:a", "pcm_s16le", "-ar", str(enc.audio_rate)]
    args += ["-f", "matroska" if out_path.endswith((".mkv", ".partial")) else "mp4", out_path]
    return args


def render_part(part: Part, layout: Layout, asset_paths: dict[int, str], enc: EncodeParams,
                fade_ms: int, out_dir: Path, *, cancel_check=None, on_progress=None) -> dict:
    """Render one part to ``out_dir/part_XXX.mkv`` (via .partial + atomic rename)."""
    final = out_dir / f"part_{part.idx:03d}.mkv"
    partial = out_dir / f"part_{part.idx:03d}.mkv.partial"
    if partial.exists():
        partial.unlink()
    args = build_part_args(part, layout, asset_paths, enc, fade_ms, str(partial))
    run_ffmpeg(args, cancel_check=cancel_check, on_progress=on_progress, total_us=part.duration_us)
    info = ffprobe(partial)
    if not info.has_video or not info.has_audio:
        raise FFmpegError(f"part {part.idx}: missing stream")
    if abs(info.duration_us - part.duration_us) > 200_000:
        raise FFmpegError(f"part {part.idx}: duration {info.duration_us} != {part.duration_us}")
    os.replace(partial, final)
    rec = {"idx": part.idx, "path": str(final), "duration_us": info.duration_us,
           "size": final.stat().st_size, "sha256": sha256_file(final)}
    (out_dir / f"part_{part.idx:03d}.json").write_text(json.dumps(rec))
    return rec


def part_done(out_dir: Path, idx: int) -> dict | None:
    """Return the completion record if the part exists AND matches its hash."""
    meta = out_dir / f"part_{idx:03d}.json"
    path = out_dir / f"part_{idx:03d}.mkv"
    if not meta.exists() or not path.exists():
        return None
    rec = json.loads(meta.read_text())
    if path.stat().st_size != rec.get("size"):
        return None
    if sha256_file(path) != rec.get("sha256"):
        return None
    return rec


def concat_parts(part_paths: list[str], out_path: Path, enc: EncodeParams, *,
                 cancel_check=None, on_progress=None, total_us: int | None = None) -> None:
    lst = out_path.parent / "concat.txt"
    with open(lst, "w") as f:
        for p in part_paths:
            safe = p.replace("'", "'\\''")
            f.write(f"file '{safe}'\n")
    partial = out_path.with_suffix(out_path.suffix + ".partial")
    args = ["-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0:v:0", "-map", "0:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", enc.audio_bitrate, "-ar", str(enc.audio_rate),
            "-movflags", "+faststart", "-f", "mp4", str(partial)]
    run_ffmpeg(args, cancel_check=cancel_check, on_progress=on_progress, total_us=total_us)
    os.replace(partial, out_path)


def render_outro_part(src: str, out_dir: Path, width: int, height: int, enc: EncodeParams, *,
                      cancel_check=None) -> dict:
    """Normalise the outro clip to the template canvas and the part format
    (H.264 with the same settings, PCM audio) so it concatenates like a part.
    The clip is scaled to fit and padded with black; a silent track is added
    when it has no audio."""
    final = out_dir / "outro_part.mkv"
    partial = out_dir / "outro_part.mkv.partial"
    info = ffprobe(src)
    fps = enc.fps
    n = _frames(info.duration_us, fps)
    samples = n * enc.audio_rate // fps
    vf = (f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
          f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={fps},format=yuv420p,"
          f"tpad=stop_mode=clone:stop=-1,trim=end_frame={n}[v]")
    args = ["-i", str(src)]
    if info.has_audio:
        af = (f"[0:a]aresample={enc.audio_rate}:async=1:first_pts=0,aformat=channel_layouts=stereo,"
              f"apad=whole_len={samples},atrim=end_sample={samples}[a]")
    else:
        args += ["-f", "lavfi", "-t", f"{info.duration_us / 1e6 + 1:.3f}", "-i",
                 f"anullsrc=r={enc.audio_rate}:cl=stereo"]
        af = f"[1:a]atrim=end_sample={samples}[a]"
    args += ["-filter_complex", vf + ";" + af, "-map", "[v]", "-map", "[a]",    # lengths set by trim / atrim
             "-c:v", "libx264", "-preset", enc.preset, "-crf", str(enc.crf),
             "-g", str(enc.gop), "-keyint_min", str(enc.gop), "-sc_threshold", "0",
             "-pix_fmt", "yuv420p", "-r", str(fps),
             "-c:a", "pcm_s16le", "-ar", str(enc.audio_rate), "-f", "matroska", str(partial)]
    run_ffmpeg(args, cancel_check=cancel_check, total_us=info.duration_us)
    out = ffprobe(partial)
    if not out.has_video or not out.has_audio:
        raise FFmpegError("outro: missing stream")
    os.replace(partial, final)
    return {"path": str(final), "duration_us": out.duration_us}


def mix_bgm(video_path: Path, bgm_path: str, out_path: Path, enc: EncodeParams, duration_us: int, *,
            volume: float = 0.3, fade_out_s: float = 3.0, music_us: int | None = None,
            cancel_check=None, on_progress=None) -> None:
    """Lay background music under the video's own audio.  Music shorter than
    the video is repeated (``-stream_loop -1``); the excess is cut at exactly
    the video length, with a short fade-out at the end.  Video is copied."""
    dur = duration_us / 1_000_000
    mdur = min(dur, (music_us or duration_us) / 1_000_000)     # music stops before an outro
    fade = min(max(fade_out_s, 0.0), mdur / 2)
    chain = f"[1:a]aresample={enc.audio_rate},aformat=channel_layouts=stereo,volume={volume:.3f}"
    if fade > 0:
        chain += f",afade=t=out:st={mdur - fade:.3f}:d={fade:.3f}"
    chain += f",atrim=0:{mdur:.6f}[m];[0:a]aformat=channel_layouts=stereo[v];" \
             f"[v][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]"
    partial = out_path.with_suffix(out_path.suffix + ".partial")
    args = ["-i", str(video_path), "-stream_loop", "-1", "-i", str(bgm_path),
            "-filter_complex", chain, "-map", "0:v:0", "-map", "[a]", "-t", f"{dur:.6f}",
            "-c:v", "copy", "-c:a", "aac", "-b:a", enc.audio_bitrate, "-ar", str(enc.audio_rate),
            "-movflags", "+faststart", "-f", "mp4", str(partial)]
    run_ffmpeg(args, cancel_check=cancel_check, on_progress=on_progress, total_us=duration_us)
    os.replace(partial, out_path)


def render_preview_frame(part: Part, layout: Layout, asset_paths: dict[int, str], enc: EncodeParams,
                         out_png: Path) -> None:
    partial = out_png.with_suffix(".partial.png")
    args = build_part_args(part, layout, asset_paths, enc, 0, str(partial), preview_frames=1)
    run_ffmpeg(args, timeout=120)
    os.replace(partial, out_png)
