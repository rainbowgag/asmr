"""Synthetic test media: an "ASMR broadcast" with speech spliced in at known times."""
from __future__ import annotations

import subprocess
from pathlib import Path

from PIL import Image, ImageDraw

SPEECH_SAMPLE = Path(__file__).parent / "data" / "speech.wav"   # Silero test sample (MIT)


def make_broadcast(out: Path, duration_s: float, speech_at: list[float], speech_len_s: float = 4.0,
                   w: int = 540, h: int = 960, fps: int = 30, stereo: bool = True) -> Path:
    """Pink noise + soft taps; speech (from 9.3 s of the sample) mixed in at ``speech_at``."""
    ch = "stereo" if stereo else "mono"
    inputs = ["-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate={fps}:duration={duration_s}",
              "-f", "lavfi", "-i", f"anoisesrc=color=pink:amplitude=0.02:sample_rate=48000:duration={duration_s}",
              "-f", "lavfi", "-i",
              f"aevalsrc='0.25*sin(2*PI*900*t)*exp(-60*mod(t,0.7))':s=48000:d={duration_s}"]
    fc = ["[1:a][2:a]amix=inputs=2:normalize=0[bed]"]
    mix_inputs = ["[bed]"]
    for i, t0 in enumerate(speech_at):
        inputs += ["-i", str(SPEECH_SAMPLE)]
        idx = 3 + i
        ms = int(t0 * 1000)
        fc.append(f"[{idx}:a]atrim=start=9.3:duration={speech_len_s},asetpts=PTS-STARTPTS,"
                  f"aresample=48000,volume=1.5,adelay={ms}|{ms}[sp{i}]")
        mix_inputs.append(f"[sp{i}]")
    fc.append("".join(mix_inputs) + f"amix=inputs={len(mix_inputs)}:normalize=0:duration=first,"
              f"aformat=channel_layouts={ch}[a]")
    cmd = ["ffmpeg", "-v", "error", "-y", *inputs, "-filter_complex", ";".join(fc),
           "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-g", str(fps * 2),
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-t", str(duration_s), "-f", "mpegts", str(out)]
    subprocess.run(cmd, check=True)
    return out


def split_ts(src: Path, at_s: float, a: Path, b: Path) -> None:
    """Split like the recorder's segment muxer would (stream copy at a keyframe)."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c", "copy", "-f", "segment",
                    "-segment_times", str(at_s), "-reset_timestamps", "1", "-segment_format", "mpegts",
                    str(a.parent / (a.stem.rsplit("_", 1)[0] + "_%d.ts"))], check=True)


def delay_video(src: Path, out: Path, delay_s: float) -> Path:
    """Remux so video starts ``delay_s`` after audio (like some live TS recordings)."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-itsoffset", str(delay_s), "-i", str(src), "-i", str(src),
                    "-map", "0:v", "-map", "1:a", "-c", "copy", "-f", "mpegts", str(out)], check=True)
    return out


def make_background(out: Path, w=1920, h=1080) -> Path:
    im = Image.new("RGB", (w, h), (40, 30, 60))
    d = ImageDraw.Draw(im)
    for y in range(0, h, 40):
        d.line([(0, y), (w, y)], fill=(60, 45, 90), width=2)
    im.save(out)
    return out


def make_sticker(out: Path, w=300, h=200, color=(255, 0, 0, 255), hole=True) -> Path:
    """Solid sticker with a fully transparent centre (tests alpha)."""
    im = Image.new("RGBA", (w, h), color)
    if hole:
        d = ImageDraw.Draw(im)
        d.rectangle([w // 4, h // 4, 3 * w // 4, 3 * h // 4], fill=(0, 0, 0, 0))
    im.save(out)
    return out
