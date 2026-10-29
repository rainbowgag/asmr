"""The editor's geometry.js must produce exactly what the renderer's geometry.py produces."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "frontend" / "js" / "geometry.js"
VEC = Path(__file__).parent / "geometry_vectors.json"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_geometry_matches_vectors(tmp_path):
    runner = tmp_path / "run.mjs"
    runner.write_text(f"""
import * as g from {json.dumps(JS.as_uri())};
import fs from 'node:fs';
const vec = JSON.parse(fs.readFileSync({json.dumps(str(VEC))}, 'utf8'));
const out = {{ video_sticker: [], layouts: [] }};
for (const c of vec.video_sticker) {{
  const r = g.videoStickerToCanvas(c.video_box, ...c.uvwh);
  out.video_sticker.push({{ canvas: r, back: g.canvasToVideoSticker(c.video_box, r) }});
}}
for (const c of vec.layouts) out.layouts.push(g.resolveLayout(c.template, c.src_w, c.src_h));
console.log(JSON.stringify(out));
""")
    p = subprocess.run(["node", str(runner)], capture_output=True, text=True, check=True)
    got = json.loads(p.stdout)
    vec = json.loads(VEC.read_text())
    for c, g in zip(vec["video_sticker"], got["video_sticker"]):
        assert g["canvas"] == pytest.approx(c["canvas"])
        assert g["back"] == pytest.approx(c["uvwh"])
    for c, g in zip(vec["layouts"], got["layouts"]):
        assert g == c["expected"], c["name"]
