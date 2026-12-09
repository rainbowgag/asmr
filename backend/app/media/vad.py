"""Streaming speech detection with Silero VAD (ONNX, CPU).

* Audio is decoded by FFmpeg to 16 kHz mono s16le and read in small blocks;
  the whole broadcast never sits in memory.
* The model state, the 64-sample context and the hysteresis state survive
  across consecutive files of the same recorder run (``dump_state``/``load_state``),
  so a word split across a segment boundary is still detected.  A real stream
  gap starts a fresh state.
* Output intervals are on the session timeline in integer microseconds.
* This module only *detects*; padding (0.7 s) is applied when building
  selection candidates so it stays configurable without re-analysis.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from ..config import get_settings

SR = 16000
CHUNK = 512                     # samples per model step (32 ms)
CONTEXT = 64
CHUNK_US = CHUNK * 1_000_000 // SR   # 32000 us
STALL_S = 600                   # decoder gave no audio for this long: treat it as hung


@dataclass
class VadConfig:
    threshold: float = 0.5
    neg_threshold_delta: float = 0.15
    min_speech_ms: int = 90
    min_silence_ms: int = 120
    model_version: str = "silero_vad_v5_onnx"

    @property
    def neg_threshold(self) -> float:
        return max(0.01, self.threshold - self.neg_threshold_delta)

    def config_hash(self) -> str:
        d = json.dumps([self.threshold, self.neg_threshold_delta, self.min_speech_ms,
                        self.min_silence_ms, self.model_version])
        return hashlib.sha256(d.encode()).hexdigest()[:16]


_session_cache: dict[str, object] = {}


def _session(path: str):
    import onnxruntime as ort
    if path not in _session_cache:
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        _session_cache[path] = ort.InferenceSession(path, sess_options=opts,
                                                    providers=["CPUExecutionProvider"])
    return _session_cache[path]


@dataclass
class Segment:
    start_us: int
    end_us: int
    confidence: float


@dataclass
class VadStream:
    cfg: VadConfig
    model_path: str
    state: np.ndarray = field(default_factory=lambda: np.zeros((2, 1, 128), dtype=np.float32))
    context: np.ndarray = field(default_factory=lambda: np.zeros((1, CONTEXT), dtype=np.float32))
    triggered: bool = False
    speech_start_us: int = 0
    temp_end_us: int = 0
    seg_max_prob: float = 0.0
    leftover: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.float32))

    def __post_init__(self):
        self._sess = _session(self.model_path)
        self._sr = np.array(SR, dtype=np.int64)

    # ---- persistence across files of one run ----
    def dump_state(self) -> bytes:
        d = {
            "state": base64.b64encode(self.state.astype(np.float32).tobytes()).decode(),
            "context": base64.b64encode(self.context.astype(np.float32).tobytes()).decode(),
            "triggered": self.triggered,
            "speech_start_us": self.speech_start_us,
            "temp_end_us": self.temp_end_us,
            "seg_max_prob": self.seg_max_prob,
            "cfg": self.cfg.config_hash(),
        }
        return json.dumps(d).encode()

    def load_state(self, blob: bytes | None) -> bool:
        if not blob:
            return False
        d = json.loads(blob.decode())
        if d.get("cfg") != self.cfg.config_hash():
            return False
        self.state = np.frombuffer(base64.b64decode(d["state"]), dtype=np.float32).reshape(2, 1, 128).copy()
        self.context = np.frombuffer(base64.b64decode(d["context"]), dtype=np.float32).reshape(1, CONTEXT).copy()
        self.triggered = bool(d["triggered"])
        self.speech_start_us = int(d["speech_start_us"])
        self.temp_end_us = int(d["temp_end_us"])
        self.seg_max_prob = float(d["seg_max_prob"])
        return True

    # ---- core ----
    def prob(self, chunk: np.ndarray) -> float:
        x = np.concatenate([self.context, chunk.reshape(1, CHUNK)], axis=1)
        out, self.state = self._sess.run(None, {"input": x, "state": self.state, "sr": self._sr})
        self.context = x[:, -CONTEXT:]
        return float(out[0][0])

    def feed(self, samples: np.ndarray, t0_us: int, emit: Callable[[Segment], None],
             on_prob: Callable[[int, float], None] | None = None) -> int:
        """Feed float32 samples starting at session time ``t0_us``.

        Returns the session time right after the last fully processed chunk.
        Samples that do not fill a chunk are kept for the next call.
        """
        if self.leftover.size:
            t0_us -= self.leftover.size * 1_000_000 // SR
            samples = np.concatenate([self.leftover, samples])
        n = samples.size // CHUNK
        min_sil = self.cfg.min_silence_ms * 1000
        min_sp = self.cfg.min_speech_ms * 1000
        thr, neg = self.cfg.threshold, self.cfg.neg_threshold
        t = t0_us
        for i in range(n):
            p = self.prob(samples[i * CHUNK:(i + 1) * CHUNK])
            if on_prob:
                on_prob(t, p)
            if p >= thr:
                self.temp_end_us = 0
                if not self.triggered:
                    self.triggered = True
                    self.speech_start_us = t
                    self.seg_max_prob = p
                else:
                    self.seg_max_prob = max(self.seg_max_prob, p)
            elif p < neg and self.triggered:
                if not self.temp_end_us:
                    self.temp_end_us = t
                if t + CHUNK_US - self.temp_end_us >= min_sil:
                    end = self.temp_end_us
                    if end - self.speech_start_us >= min_sp:
                        emit(Segment(self.speech_start_us, end, round(self.seg_max_prob, 3)))
                    self.triggered = False
                    self.temp_end_us = 0
                    self.seg_max_prob = 0.0
            elif self.triggered:
                self.seg_max_prob = max(self.seg_max_prob, p)
            t += CHUNK_US
        self.leftover = samples[n * CHUNK:].copy()
        return t

    def flush_open(self, end_us: int, emit: Callable[[Segment], None]) -> None:
        """Emit an in-progress speech segment clipped at ``end_us`` (state is kept,
        so the next file continues it; overlapping output is merged later)."""
        if self.triggered:
            end = self.temp_end_us or end_us
            if end > self.speech_start_us:
                emit(Segment(self.speech_start_us, end, round(self.seg_max_prob, 3)))
            # the continuation in the next file starts from that file's beginning
            self.speech_start_us = end_us
            if self.temp_end_us:
                self.temp_end_us = end_us


@dataclass
class FileResult:
    segments: list[Segment]
    decoded_us: int
    decode_errors: list[str]
    state_blob: bytes


def _kill(proc: subprocess.Popen) -> None:
    """Kill the decoder and anything it started (its own session), so the pipe closes."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()


def analyze_file(path: str | Path, session_offset_us: int, cfg: VadConfig, *,
                 prev_state: bytes | None = None, model_path: str | None = None,
                 start_us: int = 0, duration_us: int | None = None,
                 cancel_check: Callable[[], bool] | None = None,
                 on_prob: Callable[[int, float], None] | None = None) -> FileResult:
    """Detect speech in one recording file (or a part of it)."""
    s = get_settings()
    mp = str(model_path or s.vad_model_path)
    vs = VadStream(cfg, mp)
    if prev_state:
        vs.load_state(prev_state)
    cmd = [s.ffmpeg_bin, "-hide_banner", "-nostdin", "-v", "error"]
    if start_us:
        cmd += ["-ss", f"{start_us / 1e6:.6f}"]
    cmd += ["-i", str(path)]
    if duration_us:
        cmd += ["-t", f"{duration_us / 1e6:.6f}"]
    cmd += ["-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"]
    # stderr goes to a file, never a pipe: a damaged recording makes FFmpeg print decode errors
    # without end, and an unread stderr pipe fills up (~64 KB), FFmpeg blocks writing to it and
    # this loop blocks reading stdout -- the media worker hung for days on one file that way.
    err_file = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_file, start_new_session=True)
    errors: list[str] = []
    segs: list[Segment] = []
    base = session_offset_us + start_us
    block = CHUNK * 2 * 64  # ~2 s of audio per read
    odd = b""
    n_read = 0
    # watchdog: no audio at all for STALL_S seconds -> the decoder is stuck, stop it
    last = [time.monotonic()]
    stalled = threading.Event()
    done = threading.Event()

    def watch() -> None:
        while not done.wait(min(15, STALL_S)):
            if time.monotonic() - last[0] > STALL_S and proc.poll() is None:
                stalled.set()
                _kill(proc)
                return
    threading.Thread(target=watch, daemon=True).start()
    try:
        assert proc.stdout is not None
        while True:
            buf = proc.stdout.read(block)
            last[0] = time.monotonic()
            if not buf:
                break
            buf = odd + buf
            if len(buf) % 2:
                odd, buf = buf[-1:], buf[:-1]
            else:
                odd = b""
            arr = np.frombuffer(buf, dtype="<i2").astype(np.float32) / 32768.0
            # session time of the first *new* sample in this block
            t_new = base + n_read * 1_000_000 // SR
            n_read += arr.size
            vs.feed(arr, t_new, segs.append, on_prob)
            if cancel_check and n_read % (SR * 60) < arr.size and cancel_check():
                _kill(proc)
                raise RuntimeError("cancelled")
        proc.wait(timeout=60)
        err_file.seek(0)
        err = err_file.read(256 * 1024).decode(errors="replace")
        if err.strip():
            errors = [ln for ln in err.strip().splitlines() if ln.strip()][:50]
        if stalled.is_set():
            raise RuntimeError(f"ffmpeg decode stalled (no audio for {STALL_S} s): {' | '.join(errors[-3:])}")
        if proc.returncode not in (0, None):
            raise RuntimeError(f"ffmpeg decode failed ({proc.returncode}): {' | '.join(errors[-3:])}")
    finally:
        done.set()
        if proc.poll() is None:
            _kill(proc)
        err_file.close()
    end_t = session_offset_us + start_us + n_read * 1_000_000 // SR
    vs.flush_open(end_t, segs.append)
    vs.leftover = np.zeros(0, dtype=np.float32)
    return FileResult(segments=segs, decoded_us=n_read * 1_000_000 // SR,
                      decode_errors=errors, state_blob=vs.dump_state())


def speech_ratio(path: str | Path, cfg: VadConfig, windows: list[tuple[int, int]],
                 model_path: str | None = None) -> dict:
    """QC helper: fraction of 32 ms frames classified as speech in each window."""
    out = []
    for (a, b) in windows:
        probs: list[float] = []
        res = analyze_file(path, 0, cfg, model_path=model_path, start_us=a, duration_us=b - a,
                           on_prob=lambda _t, p: probs.append(p))
        speech_us = sum(sg.end_us - sg.start_us for sg in res.segments)
        out.append({
            "start_us": a, "end_us": b,
            "speech_ratio": speech_us / max(1, b - a),
            "frames_over_threshold": sum(1 for p in probs if p >= cfg.threshold),
            "max_prob": max(probs) if probs else 0.0,
            "segments": [(sg.start_us, sg.end_us) for sg in res.segments],
        })
    total = sum(w["end_us"] - w["start_us"] for w in out) or 1
    sp = sum(w["speech_ratio"] * (w["end_us"] - w["start_us"]) for w in out)
    longest = max((e - s for w in out for (s, e) in w["segments"]), default=0)
    return {"windows": out, "speech_ratio": sp / total, "longest_speech_us": longest}
