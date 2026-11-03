"""AI provider adapters.

Text: OpenAI-compatible ``/chat/completions`` with JSON output.
Image: reference-image editing is required (the thumbnail must follow the
real screenshot).  Supported adapters:
  * openai_edit      POST {base}/images/edits  (multipart, image + prompt)
  * openai_generate  POST {base}/images/generations (no reference; last resort)
  * async_json       submit + poll a task API; result as URL or base64
  * qwen_comfy       self-hosted Qwen-Image (ComfyUI wrapper): POST {base}/api/v1/images/img2img
                     (multipart, images repeated), poll {base}/api/v1/jobs/{id}?wait=false,
                     download {base}/media/...; no API key needed
  * ark_seedream     火山方舟 Seedream: POST {base}/images/generations (JSON; reference images
                     as data URIs in "image"), base e.g. https://ark.cn-beijing.volces.com/api/v3
Responses may be base64 (b64_json) or a URL that is downloaded with checks.

``base_url`` may point at your US relay (e.g. https://m.yaml.uk/v1), which
forwards to the upstream API.
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from ..security import check_public_url, redact


class AIError(RuntimeError):
    """kind: auth | quota | rate_limit | timeout | bad_request | server | parse | budget | config"""

    def __init__(self, kind: str, message: str, retryable: bool = False, request_id: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable
        self.request_id = request_id


@dataclass
class AIResult:
    data: dict | bytes
    request_id: str | None = None
    latency_ms: int = 0
    usage: dict = field(default_factory=dict)


def _classify(r: httpx.Response) -> AIError:
    rid = r.headers.get("x-request-id")
    try:
        msg = r.json().get("error", {}).get("message") or r.text[:300]
    except Exception:
        msg = r.text[:300]
    msg = redact(str(msg))
    if r.status_code in (401, 403):
        return AIError("auth", f"HTTP {r.status_code}: {msg}", False, rid)
    if r.status_code == 429:
        quota = "quota" in msg.lower() or "insufficient" in msg.lower() or "billing" in msg.lower()
        return AIError("quota" if quota else "rate_limit", f"HTTP 429: {msg}", not quota, rid)
    if r.status_code in (400, 404, 413, 422):
        return AIError("bad_request", f"HTTP {r.status_code}: {msg}", False, rid)
    return AIError("server", f"HTTP {r.status_code}: {msg}", True, rid)


KEYLESS_ADAPTERS = {"qwen_comfy"}


def needs_key(cfg: dict) -> bool:
    return cfg.get("adapter") not in KEYLESS_ADAPTERS


def _headers(api_key: str, extra: dict | None) -> dict:
    h = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    for k, v in (extra or {}).items():
        if k.lower() not in ("authorization", "host", "content-length"):
            h[str(k)] = str(v)
    return h


def _base(cfg: dict) -> str:
    base = (cfg.get("base_url") or "").rstrip("/")
    check_public_url(base, allowed_schemes=("https",), resolve=False)
    return base


def _client(timeout: float) -> httpx.Client:
    # follow_redirects=False: redirects could leak the API key to another host
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=15), follow_redirects=False)


# --------------------------------------------------------------- text ---
def chat_json(cfg: dict, api_key: str, system: str, user: str) -> AIResult:
    url = _base(cfg) + "/chat/completions"
    body = {
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_object"},
        "temperature": 0.9,
    }
    t0 = time.monotonic()
    try:
        with _client(float(cfg.get("timeout_s", 60))) as c:
            r = c.post(url, headers=_headers(api_key, cfg.get("extra_headers")), json=body)
    except httpx.TimeoutException as e:
        raise AIError("timeout", "文字接口超时", True) from e
    except httpx.HTTPError as e:
        raise AIError("server", f"连接失败: {type(e).__name__}", True) from e
    if r.status_code != 200:
        raise _classify(r)
    try:
        j = r.json()
        content = j["choices"][0]["message"]["content"]
        data = json.loads(content)
    except Exception as e:
        raise AIError("parse", "文字接口返回格式无法解析", True) from e
    return AIResult(data=data, request_id=r.headers.get("x-request-id") or j.get("id"),
                    latency_ms=int((time.monotonic() - t0) * 1000), usage=j.get("usage") or {})


# -------------------------------------------------------------- image ---
def _fetch_image(url: str, timeout: float) -> bytes:
    check_public_url(url, allowed_schemes=("https",))
    with httpx.Client(timeout=timeout, follow_redirects=True, max_redirects=3) as c:
        with c.stream("GET", url) as r:
            if r.status_code != 200:
                raise AIError("server", f"下载图片失败 HTTP {r.status_code}", True)
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if len(buf) > 30 * 1024 * 1024:
                    raise AIError("bad_request", "生成的图片过大", False)
            return bytes(buf)


def _image_from_payload(j: dict, timeout: float) -> bytes:
    item = (j.get("data") or [{}])[0]
    if item.get("b64_json"):
        return base64.b64decode(item["b64_json"])
    if item.get("url"):
        return _fetch_image(item["url"], timeout)
    raise AIError("parse", "图片接口未返回图片", True)


def _dig(d, path: str):
    cur = d
    for part in path.split("."):
        if isinstance(cur, list):
            cur = cur[int(part)]
        else:
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur is None:
            return None
    return cur


def _mime(p: Path) -> str:
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(p.suffix.lower(), "image/png")


def image_edit(cfg: dict, api_key: str, prompt: str, reference_png: Path, extra_refs: list[Path] = ()) -> AIResult:
    """Generate an image from ``prompt`` with ``reference_png`` (image 1) and any
    ``extra_refs`` (image 2, ...) as references."""
    refs = [reference_png, *extra_refs]
    adapter = cfg.get("adapter", "openai_edit")
    timeout = float(cfg.get("timeout_s", 180))
    base = _base(cfg)
    h = _headers(api_key, cfg.get("extra_headers"))
    t0 = time.monotonic()
    try:
        with _client(timeout) as c:
            if adapter == "openai_edit":
                if len(refs) == 1:
                    files = {"image": (reference_png.name, reference_png.read_bytes(), _mime(reference_png))}
                else:   # several reference images: image[] (gpt-image models)
                    files = [("image[]", (p.name, p.read_bytes(), _mime(p))) for p in refs]
                data = {"model": cfg["model"], "prompt": prompt, "size": cfg.get("size", "1536x1024"), "n": "1"}
                if cfg.get("quality"):
                    data["quality"] = cfg["quality"]
                r = c.post(base + "/images/edits", headers=h, data=data, files=files)
                if r.status_code != 200:
                    raise _classify(r)
                j = r.json()
                img = _image_from_payload(j, timeout)
            elif adapter == "openai_generate":
                r = c.post(base + "/images/generations", headers=h,
                           json={"model": cfg["model"], "prompt": prompt, "size": cfg.get("size", "1536x1024"), "n": 1})
                if r.status_code != 200:
                    raise _classify(r)
                j = r.json()
                img = _image_from_payload(j, timeout)
            elif adapter == "async_json":
                a = cfg.get("async") or {}
                uris = [f"data:{_mime(p)};base64,{base64.b64encode(p.read_bytes()).decode()}" for p in refs]
                body = {"model": cfg["model"], "prompt": prompt, "image": uris[0], "size": cfg.get("size", "1536x1024")}
                if len(uris) > 1:
                    body["images"] = uris
                r = c.post(base + a.get("submit_path", "/images/tasks"), headers=h, json=body)
                if r.status_code not in (200, 201, 202):
                    raise _classify(r)
                j = r.json()
                task_id = _dig(j, a.get("id_field", "id"))
                if not task_id:
                    raise AIError("parse", "异步接口未返回任务 ID", True)
                deadline = time.monotonic() + timeout
                while True:
                    if time.monotonic() > deadline:
                        raise AIError("timeout", "图片任务超时", True)
                    time.sleep(float(a.get("poll_interval_s", 5)))
                    pr = c.get(base + a.get("poll_path", "/images/tasks/{id}").format(id=task_id), headers=h)
                    if pr.status_code != 200:
                        raise _classify(pr)
                    pj = pr.json()
                    st = str(_dig(pj, a.get("status_field", "status")) or "").lower()
                    if st in [v.lower() for v in a.get("fail_values", ["failed"])]:
                        raise AIError("server", f"图片任务失败: {redact(json.dumps(pj)[:200])}", True)
                    if st in [v.lower() for v in a.get("done_values", ["succeeded"])]:
                        res = _dig(pj, a.get("result_field", "data.0.url"))
                        if not res:
                            raise AIError("parse", "任务完成但无结果", True)
                        img = base64.b64decode(res.split(",", 1)[-1]) if str(res).startswith("data:") \
                            else _fetch_image(str(res), timeout)
                        j = pj
                        break
            elif adapter == "ark_seedream":
                body = {"model": cfg["model"], "prompt": prompt, "size": cfg.get("size") or "2560x1440",
                        "image": [f"data:{_mime(p)};base64,{base64.b64encode(p.read_bytes()).decode()}" for p in refs],
                        # no sequential_image_generation / stream: Seedream 5.0 rejects them, one image is the default
                        "response_format": "url", "watermark": bool(cfg.get("watermark", False))}
                r = c.post(base + "/images/generations", headers=h, json=body)
                if r.status_code != 200:
                    raise _classify(r)
                j = r.json()
                img = _image_from_payload(j, timeout)
            elif adapter == "qwen_comfy":
                img, j, r = _qwen_comfy(c, cfg, base, h, prompt, refs, timeout)
            else:
                raise AIError("config", f"未知图片适配器 {adapter}")
    except httpx.TimeoutException as e:
        raise AIError("timeout", "图片接口超时", True) from e
    except httpx.HTTPError as e:
        raise AIError("server", f"连接失败: {type(e).__name__}", True) from e
    return AIResult(data=img, request_id=r.headers.get("x-request-id"),
                    latency_ms=int((time.monotonic() - t0) * 1000), usage=(j or {}).get("usage") or {})


def _qwen_comfy(c: httpx.Client, cfg: dict, base: str, h: dict, prompt: str, refs: list[Path], timeout: float):
    """Self-hosted Qwen-Image: submit, poll without the server-side wait, download.
    The picture's size follows the first reference image, scaled by ``resolution``."""
    import random
    q = cfg.get("qwen") or {}
    data = {"prompt": prompt, "negative_prompt": str(q.get("negative_prompt") or ""),
            "steps": str(int(q.get("steps", 25))), "cfg": str(float(q.get("cfg", 1.0))),
            "resolution": str(int(q.get("resolution", 1024))),
            # the server's default seed is a fixed 0: every cover would look the same
            "seed": str(int(q["seed"]) if q.get("seed") else random.randint(1, 2**31 - 1))}
    if str(cfg.get("model") or "").endswith(".gguf"):
        data["model"] = cfg["model"]
    files = [("images", (p.name, p.read_bytes(), _mime(p))) for p in refs[:10]]
    r = c.post(base + "/api/v1/images/img2img", headers=h, data=data, files=files)
    if r.status_code in (502, 503, 504) and not r.content:
        raise AIError("server", "Qwen 接口连不上：电脑没开机，或电脑上的 API / frpc 没在运行（start_all.ps1）", True)
    if r.status_code != 200:
        raise _classify(r)
    task_id = (r.json() or {}).get("id")
    if not task_id:
        raise AIError("parse", "Qwen 接口未返回任务 ID", True)
    # a home GPU with --lowvram runs the 8B text encoder largely on the CPU: one reference took
    # ~5 min, screenshot + reference image ~23 min in testing.  Wait at least 45 minutes; a
    # timeout is not retried, since the job keeps running in ComfyUI and a retry only queues behind it.
    deadline = time.monotonic() + max(timeout, 2700)
    while True:
        if time.monotonic() > deadline:
            raise AIError("timeout", "Qwen 生图超过 45 分钟仍未完成（电脑上的 ComfyUI 可能卡住或排队太久）", False)
        time.sleep(float(q.get("poll_interval_s", 4)))
        pr = c.get(f"{base}/api/v1/jobs/{task_id}", params={"wait": "false"}, headers=h)
        if pr.status_code != 200:
            raise _classify(pr)
        pj = pr.json()
        st = str(pj.get("status") or "").lower()
        if st == "running":
            continue
        if st == "error":
            raise AIError("server", "Qwen 生图失败（ComfyUI 执行出错，请看电脑上的 comfy 日志）", True)
        url = next((o.get("url") for o in pj.get("outputs") or [] if o.get("type", "output") == "output"), None)
        if not url:
            raise AIError("parse", f"Qwen 任务结束但没有图片（状态 {st or '未知'}）", True)
        ir = c.get(base + "/" + url.lstrip("/"), headers=h)
        if ir.status_code != 200:
            raise AIError("server", f"下载 Qwen 图片失败 HTTP {ir.status_code}", True)
        return ir.content, pj, ir


def capability_test_text(cfg: dict, api_key: str) -> dict:
    res = chat_json(cfg, api_key, "Reply with JSON only.",
                    'Return {"ok": true, "lang": "ja", "sample": "<a short Japanese greeting>"}')
    ok = isinstance(res.data, dict) and res.data.get("ok") is True
    return {"ok": ok, "latency_ms": res.latency_ms, "request_id": res.request_id, "sample": res.data}


def capability_test_image(cfg: dict, api_key: str, ref_png: Path) -> dict:
    res = image_edit(cfg, api_key, "Make this image warmer and softer. No text.", ref_png)
    from PIL import Image
    import io
    im = Image.open(io.BytesIO(res.data))
    return {"ok": True, "latency_ms": res.latency_ms, "request_id": res.request_id,
            "size": f"{im.width}x{im.height}"}
