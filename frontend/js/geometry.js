// Line-for-line port of backend/app/core/geometry.py (keep both in sync).
// Checked against backend/tests/geometry_vectors.json by backend/tests/test_frontend_geometry.py.

export class LayoutError extends Error {}

export const rnd = (v) => Math.floor(v + 0.5);
export const even = (v) => Math.max(2, Math.floor(v / 2 + 0.5) * 2);

export function migrateCrop(crop, tplW, tplH, srcW, srcH, tolerance = 0.01) {
  if (tplW <= 0 || tplH <= 0 || srcW <= 0 || srcH <= 0) throw new LayoutError('invalid source size');
  if (tplW === srcW && tplH === srcH) return crop;
  const a1 = tplW / tplH, a2 = srcW / srcH;
  if (Math.abs(a1 - a2) / a1 > tolerance) {
    throw new LayoutError(`source aspect changed from ${tplW}x${tplH} to ${srcW}x${srcH}; re-check the crop`);
  }
  const sx = srcW / tplW, sy = srcH / tplH;
  return { x: crop.x * sx, y: crop.y * sy, w: crop.w * sx, h: crop.h * sy };
}

export function clampCrop(crop, srcW, srcH) {
  const x = Math.max(0, Math.min(rnd(crop.x), srcW - 2));
  const y = Math.max(0, Math.min(rnd(crop.y), srcH - 2));
  let w = Math.min(even(crop.w), srcW - x);
  let h = Math.min(even(crop.h), srcH - y);
  w -= w % 2; h -= h % 2;
  if (w < 2 || h < 2) throw new LayoutError('crop rectangle is empty');
  return { x, y, w, h };
}

export function videoStickerToCanvas(vb, u, v, w, h) {
  return { x: vb.x + u * vb.w, y: vb.y + v * vb.h, w: w * vb.w, h: h * vb.h };
}

export function canvasToVideoSticker(vb, r) {
  if (vb.w <= 0 || vb.h <= 0) throw new LayoutError('video box is empty');
  return [(r.x - vb.x) / vb.w, (r.y - vb.y) / vb.h, r.w / vb.w, r.h / vb.h];
}

export function displayToCanvas(px, py, displayW, canvasW = 1920) {
  const s = canvasW / displayW;
  return [px * s, py * s];
}

export function intersect(a, b) {
  const x1 = Math.max(a.x, b.x), y1 = Math.max(a.y, b.y);
  const x2 = Math.min(a.x + a.w, b.x + b.w), y2 = Math.min(a.y + a.h, b.y + b.h);
  if (x2 <= x1 || y2 <= y1) return null;
  return { x: x1, y: y1, w: x2 - x1, h: y2 - y1 };
}

export function placeSticker(rect, clip, assetId, opacity, z, cw, ch) {
  const sw = Math.max(1, rnd(rect.w)), sh = Math.max(1, rnd(rect.h));
  const sx = rnd(rect.x), sy = rnd(rect.y);
  let vis = intersect({ x: sx, y: sy, w: sw, h: sh }, { x: 0, y: 0, w: cw, h: ch });
  if (!vis) return null;
  if (clip) {
    vis = intersect(vis, { x: rnd(clip.x), y: rnd(clip.y), w: rnd(clip.w), h: rnd(clip.h) });
    if (!vis) return null;
  }
  const vx = rnd(vis.x), vy = rnd(vis.y), vw = rnd(vis.w), vh = rnd(vis.h);
  if (vw < 1 || vh < 1) return null;
  let crop = null;
  if (vx !== sx || vy !== sy || vw !== sw || vh !== sh) crop = { x: vx - sx, y: vy - sy, w: vw, h: vh };
  return { asset_id: assetId, scale_w: sw, scale_h: sh, crop, x: vx, y: vy, opacity, z };
}

export function resolveLayout(tpl, srcW, srcH) {
  const cw = Math.trunc(tpl.canvas.width), ch = Math.trunc(tpl.canvas.height);
  const bg = tpl.background || {};
  const v = tpl.video;
  const c = v.crop_source_px;
  const crop = migrateCrop({ x: c.x, y: c.y, w: c.w, h: c.h },
    Math.trunc(v.source_width || srcW), Math.trunc(v.source_height || srcH), srcW, srcH);
  const cropI = clampCrop(crop, srcW, srcH);
  const vx = rnd(v.x), vy = rnd(v.y), vw = even(v.width), vh = even(v.height);
  if (vw > cw || vh > ch) throw new LayoutError('video box larger than canvas');
  const box = { x: vx, y: vy, w: vw, h: vh };
  const stickers = [...(tpl.stickers || [])].sort((a, b) => {
    const za = Math.trunc(a.z_index ?? 20), zb = Math.trunc(b.z_index ?? 20);
    if (za !== zb) return za - zb;
    return (a.id || '') < (b.id || '') ? -1 : (a.id || '') > (b.id || '') ? 1 : 0;
  });
  const placements = [];
  for (const s of stickers) {
    if (s.visible === false) continue;
    const r = s.rect;
    let rect, clip;
    if ((s.binding || 'canvas') === 'video') { rect = videoStickerToCanvas(box, r.x, r.y, r.w, r.h); clip = box; }
    else { rect = { x: r.x, y: r.y, w: r.w, h: r.h }; clip = null; }
    const p = placeSticker(rect, clip, Math.trunc(s.asset_id), Number(s.opacity ?? 1), Math.trunc(s.z_index ?? 20), cw, ch);
    if (p) placements.push(p);
  }
  return {
    canvas: { w: cw, h: ch },
    background: { asset_id: bg.asset_id ?? null, fit: bg.fit || 'cover', color: bg.color || '#000000' },
    crop: cropI, video: box, stickers: placements,
  };
}
