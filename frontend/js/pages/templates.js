import { html, useState, useEffect, useRef, useMemo, api, get, post, put, del, Btn, Field, Modal, Switch, useApi, toast, toastErr, go, uid, fmtTime } from '../lib.js';
import { videoStickerToCanvas, canvasToVideoSticker } from '../geometry.js';

export function Templates() {
  const { data, reload } = useApi('/templates');
  const st = useApi('/settings');
  const defId = st.data?.settings?.uploads?.template_id;
  const setDefault = async (tpl) => { await put('/uploads/settings', { template_id: tpl.id }); toast(`已把「${tpl.name}」设为本地上传默认模板`, 'ok'); st.reload(); };
  const [name, setName] = useState('');
  const [orient, setOrient] = useState('landscape');
  const create = async () => { const t = await post('/templates', { name: name || (orient === 'portrait' ? 'Shorts 竖屏模板' : '新模板'), orientation: orient }); go('templates/' + t.id); };
  const remove = async (t) => {
    if (!confirm(`确定删除模板「${t.name}」？\n已经做好的视频不受影响。`)) return;
    try { await del(`/templates/${t.id}`); toast('已删除', 'ok'); reload(); } catch (e) { toastErr(e); }
  };
  return html`
    <div class="topbar"><h1>模板</h1><span class="spacer"></span>
      <input placeholder="新模板名称" value=${name} onInput=${(e) => setName(e.target.value)} />
      <select value=${orient} onChange=${(e) => setOrient(e.target.value)}><option value="landscape">横屏 1920×1080（长视频）</option><option value="portrait">竖屏 1080×1920（Shorts）</option></select>
      <${Btn} kind="primary" onClick=${create}>+ 新建模板<//></div>
    <div class="card">${!data ? '加载中…' : data.items.length === 0 ? html`<div class="empty">还没有模板</div>` : html`
      <table class="table"><thead><tr><th>名称</th><th>当前版本</th><th>画布</th><th>贴纸</th><th>创建</th><th></th></tr></thead><tbody>
      ${data.items.map((t) => html`<tr class="click" onClick=${() => go('templates/' + t.id)}>
        <td><b>${t.name}</b>${defId === t.id && html` <span class="badge b-ok">本地上传默认</span>`}</td><td>v${t.current_version}</td><td>${t.spec?.canvas.width}×${t.spec?.canvas.height} <span class="badge plain">${t.spec?.canvas.height > t.spec?.canvas.width ? '竖屏 · Shorts' : '横屏 · 长视频'}</span></td>
        <td>${t.spec?.stickers.length ?? 0}</td><td class="muted small">${fmtTime(t.created_at)}</td>
        <td onClick=${(e) => e.stopPropagation()} style="white-space:nowrap">${defId !== t.id && html`<${Btn} sm onClick=${() => setDefault(t)}>设为本地上传默认<//>`}
          <${Btn} kind="danger" sm onClick=${() => remove(t)}>删除<//></td></tr>`)}
      </tbody></table>`}</div>`;
}

const clone = (x) => JSON.parse(JSON.stringify(x));
const r1 = (v) => Math.round(v * 10) / 10;

function useStageWidth(ref) {
  const [w, setW] = useState(960);
  useEffect(() => {
    if (!ref.current) return;
    const ro = new ResizeObserver((es) => setW(es[0].contentRect.width));
    ro.observe(ref.current); return () => ro.disconnect();
  }, [ref.current]);
  return w;
}

function Num({ label, value, onChange, step = 1, min, max, w = 84 }) {
  return html`<label class="small" style="display:inline-flex;flex-direction:column;gap:2px;margin:0 8px 8px 0">
    <span class="muted">${label}</span>
    <input class="num" style=${`width:${w}px`} type="number" step=${step} min=${min} max=${max} value=${value}
      onChange=${(e) => { const v = parseFloat(e.target.value); if (!Number.isNaN(v)) onChange(v); }} /></label>`;
}

const fmtDur = (sec) => (sec == null ? '' : `${Math.floor(sec / 60)}:${String(Math.round(sec % 60)).padStart(2, '0')}`);

function BgmPanel({ spec, update, music, onUpload }) {
  const b = spec.bgm;
  const cur = b ? music.find((m) => m.id === b.asset_id) : null;
  const pick = (m) => update((n) => { n.bgm = { asset_id: m.id, volume: n.bgm?.volume ?? 0.3, fade_out_s: n.bgm?.fade_out_s ?? 3 }; });
  return html`<h3>背景音乐 <label class="btn sm" style="float:right">导入音乐<input type="file"
      accept="audio/*,.mp3,.m4a,.aac,.wav,.flac,.ogg,.opus" hidden onChange=${onUpload} /></label></h3>
    ${b ? html`<div class="small" style="margin-bottom:6px">
        <b>${cur ? cur.filename : '音乐 #' + b.asset_id}</b> <span class="muted">${cur ? fmtDur(cur.duration_s) : ''}</span>
        ${cur && html`<audio controls preload="none" src=${cur.url} style="width:100%;margin:6px 0"></audio>`}
        <label class="small" style="display:block">音乐音量 ${Math.round(b.volume * 100)}%
          <input type="range" min="0" max="150" step="5" value=${Math.round(b.volume * 100)} style="width:100%"
            onInput=${(e) => update((n) => { n.bgm.volume = +e.target.value / 100; })} /></label>
        <label class="small" style="display:block">结尾淡出 ${b.fade_out_s} 秒
          <input type="range" min="0" max="10" step="1" value=${b.fade_out_s} style="width:100%"
            onInput=${(e) => update((n) => { n.bgm.fade_out_s = +e.target.value; })} /></label>
        <${Btn} sm onClick=${() => update((n) => { n.bgm = null; })}>不用背景音乐<//></div>`
      : html`<div class="muted small" style="margin-bottom:6px">未使用背景音乐</div>`}
    ${music.length > 0 && html`<div class="small">${music.map((m) => html`<div class=${'ly' + (b && b.asset_id === m.id ? ' on' : '')}
        style="cursor:pointer" onClick=${() => pick(m)}>♪ ${m.filename} <span class="muted">${fmtDur(m.duration_s)}</span></div>`)}</div>`}
    <div class="muted small" style="margin-top:6px">音乐比成片短时会自动重复播放，超出成片的部分在结尾剪掉并淡出。原声保持不变，音量是相对原声的比例。</div>`;
}

// Zoom = a smaller crop of the same shape, centred where the user points it.
function ZoomCrop({ v, c, setCrop }) {
  const sw = v.source_width, sh = v.source_height, a = c.w / c.h;
  const fw = sw / sh > a ? sh * a : sw, fh = fw / a;           // largest crop of this shape
  const z = Math.max(1, fw / c.w);
  const px = sw - c.w > 0.5 ? c.x / (sw - c.w) : 0.5, py = sh - c.h > 0.5 ? c.y / (sh - c.h) : 0.5;
  const apply = (nz, nx, ny) => {
    const w = r1(fw / nz), h = r1(fh / nz);
    setCrop({ x: r1((sw - w) * nx), y: r1((sh - h) * ny), w, h });
  };
  return html`<h3>画面放大</h3>
    <label class="small" style="display:block">放大 ${Math.round(z * 100)}%
      <input type="range" min="100" max="400" step="5" value=${Math.round(z * 100)} style="width:100%"
        onInput=${(e) => apply(+e.target.value / 100, px, py)} /></label>
    <label class="small" style="display:block">左右位置
      <input type="range" min="0" max="100" value=${Math.round(px * 100)} style="width:100%" disabled=${z <= 1.001}
        onInput=${(e) => apply(z, +e.target.value / 100, py)} /></label>
    <label class="small" style="display:block">上下位置
      <input type="range" min="0" max="100" value=${Math.round(py * 100)} style="width:100%" disabled=${z <= 1.001}
        onInput=${(e) => apply(z, px, +e.target.value / 100)} /></label>
    <div class="muted small" style="margin-bottom:8px">放大只取原画面的一部分，视频框大小不变。也可以直接把视频框拖得比画布还大，画布外的部分会被裁掉。</div>`;
}

function OutroPanel({ spec, update, outros, onUpload }) {
  const o = spec.outro;
  const cur = o ? outros.find((m) => m.id === o.asset_id) : null;
  return html`<h3>片尾视频 <label class="btn sm" style="float:right">上传片尾<input type="file"
      accept="video/mp4,video/quicktime,video/webm,.mp4,.mov,.m4v,.mkv,.webm" hidden onChange=${onUpload} /></label></h3>
    ${o ? html`<div class="small" style="margin-bottom:6px"><b>${cur ? cur.filename : '片尾 #' + o.asset_id}</b>
        <span class="muted">${cur?.duration_s ? cur.duration_s + ' 秒' : ''}</span>
        ${cur && html`<video controls preload="metadata" src=${cur.url} style="width:100%;max-height:220px;margin:6px 0;background:#000"></video>`}
        <${Btn} sm onClick=${() => update((n) => { n.outro = null; })}>不加片尾<//></div>`
      : html`<div class="muted small" style="margin-bottom:6px">未设置片尾</div>`}
    ${outros.length > 0 && html`<div class="small">${outros.map((m) => html`<div class=${'ly' + (o && o.asset_id === m.id ? ' on' : '')}
        style="cursor:pointer" onClick=${() => update((n) => { n.outro = { asset_id: m.id }; })}>▶ ${m.filename} <span class="muted">${m.duration_s ?? ''} 秒</span></div>`)}</div>`}
    <div class="muted small" style="margin-top:6px">用这个模板做的每条视频，末尾都会自动接上片尾（一般用于竖屏 Shorts 模板）。
      片尾最长 30 秒，尺寸不同会等比缩放并补黑边；背景音乐在片尾开始前结束。</div>`;
}

export function TemplateEditor({ id, query = {} }) {
  const tpl = useApi(`/templates/${id}`);
  const assets = useApi('/assets');
  const sources = useApi('/sources');
  const library = useApi('/uploads');
  const [spec, setSpec] = useState(null);
  const [sel, setSel] = useState('video');
  const [frame, setFrame] = useState(null);       // {url, w, h, dur, at}
  const [atS, setAtS] = useState(null);           // chosen preview second (null: the default 10 s)
  const [slideS, setSlideS] = useState(null);     // slider position while dragging
  const [frameBusy, setFrameBusy] = useState(false);
  // preview material: 's:<live source id>' or 'u:<library video id>'
  const [pick, setPick] = useState(query.upload ? `u:${query.upload}` : null);
  const [overlay, setOverlay] = useState(null);   // server render url
  const [overlayOpacity, setOverlayOpacity] = useState(0.5);
  const [clip, setClip] = useState(null);
  const [note, setNote] = useState('');
  const [dirty, setDirty] = useState(false);
  const [err, setErr] = useState('');
  const stageRef = useRef(null);
  const width = useStageWidth(stageRef);

  useEffect(() => { if (tpl.data?.spec) { setSpec(clone(tpl.data.spec)); setDirty(false); } }, [tpl.data]);
  const libItems = (library.data?.items || []).filter((x) => x.file_ok);
  useEffect(() => {
    if (pick != null || !sources.data || !library.data) return;
    if (sources.data.items.length) setPick(`s:${sources.data.items[0].id}`);
    else if (libItems.length) setPick(`u:${libItems[0].id}`);
  }, [sources.data, library.data]);
  const pickBody = () => (pick && pick.startsWith('u:') ? { upload_id: +pick.slice(2) } : { source_id: pick ? +pick.slice(2) : null });
  // another video: start again from its default frame
  useEffect(() => { setAtS(null); setSlideS(null); }, [pick]);
  useEffect(() => {
    if (!pick) return;
    let url, gone = false;
    setFrameBusy(true);
    setOverlay(null);      // an earlier server render shows another frame
    (async () => {
      try {
        const q = atS == null ? '' : `?at_s=${atS.toFixed(1)}`;
        const r = await api((pick.startsWith('u:') ? `/uploads/${pick.slice(2)}/frame` : `/sources/${pick.slice(2)}/latest-frame`) + q, { raw: true });
        const b = await r.blob(); if (gone) return; url = URL.createObjectURL(b);
        setFrame({ url, w: +r.headers.get('X-Source-Width'), h: +r.headers.get('X-Source-Height'),
          dur: +r.headers.get('X-Duration-S') || 0, at: +r.headers.get('X-At-S') || 0 });
      } catch (e) { if (!gone && atS == null) setFrame(null); else if (!gone) toastErr(e); }
      finally { if (!gone) setFrameBusy(false); }
    })();
    return () => { gone = true; if (url) URL.revokeObjectURL(url); };
  }, [pick, atS]);
  const frameAt = frame ? frame.at : 10;     // second used by the server renders too
  const fmtS = (x) => { x = Math.max(0, Math.round(x)); const h = Math.floor(x / 3600), m = Math.floor(x / 60) % 60, sec = x % 60;
    return (h ? `${h}:${String(m).padStart(2, '0')}` : `${m}`) + ':' + String(sec).padStart(2, '0'); };
  const stepFrame = (d) => frame && setAtS(Math.max(0, Math.min(frame.dur - 0.5, frame.at + d)));
  useEffect(() => {
    const f = (e) => { if (dirty) { e.preventDefault(); e.returnValue = ''; } };
    window.addEventListener('beforeunload', f); return () => window.removeEventListener('beforeunload', f);
  }, [dirty]);
  // opened from the library ("做模板"): the template follows that video's frame
  const adoptRef = useRef(null);
  const adopted = useRef('');
  useEffect(() => {
    if (!query.upload || !frame || !spec || !adoptRef.current) return;
    if (frame.w === spec.video.source_width && frame.h === spec.video.source_height) return;
    const key = `${query.upload}:${frame.w}x${frame.h}`;
    if (adopted.current === key) return;
    adopted.current = key;
    adoptRef.current();
    toast(`已按素材画面 ${frame.w}×${frame.h} 调整视频框，确认后点“保存新版本”`, 'ok');
  }, [frame, spec, assets.data]);

  if (!spec || !assets.data) return html`<div class="muted">加载中…</div>`;
  const W = spec.canvas.width, H = spec.canvas.height;
  const s = width / W;
  const v = spec.video;
  const vbox = { x: v.x, y: v.y, w: v.width, h: v.height };
  const assetById = Object.fromEntries(assets.data.items.map((a) => [a.id, a]));
  const update = (fn) => { setSpec((old) => { const n = clone(old); fn(n); return n; }); setDirty(true); setOverlay(null); };
  const selSticker = spec.stickers.find((x) => x.id === sel);

  // ---------- pointer interactions (all math in canvas pixels) ----------
  const startDrag = (e, target, mode) => {
    e.stopPropagation(); e.preventDefault();
    setSel(target);
    const st = target === 'video' ? null : spec.stickers.find((x) => x.id === target);
    if (st && st.locked) return;
    const start = { px: e.clientX, py: e.clientY };
    const base = clone(spec);
    const baseRect = target === 'video' ? { ...vbox }
      : st.binding === 'video' ? videoStickerToCanvas(vbox, st.rect.x, st.rect.y, st.rect.w, st.rect.h) : { ...st.rect };
    const aspect = baseRect.w / baseRect.h;
    const move = (ev) => {
      const dx = (ev.clientX - start.px) / s, dy = (ev.clientY - start.py) / s;
      let r = { ...baseRect };
      if (mode === 'move') {
        r.x = baseRect.x + dx; r.y = baseRect.y + dy;
        // snap to canvas edges / centre
        const snaps = [[0, r.x], [W - r.w, r.x], [(W - r.w) / 2, r.x]];
        for (const [t] of snaps) if (Math.abs(r.x - t) < 8 / s * 1.0 && Math.abs(r.x - t) < 12) r.x = t;
        for (const t of [0, H - r.h, (H - r.h) / 2]) if (Math.abs(r.y - t) < 12) r.y = t;
      } else {
        let nw = Math.max(8, baseRect.w + dx);
        let nh = Math.max(8, baseRect.h + dy);
        const keep = target === 'video' ? base.video.keep_aspect : !ev.shiftKey;
        if (keep) { if (Math.abs(dx) > Math.abs(dy)) nh = nw / aspect; else nw = nh * aspect; }
        r.w = nw; r.h = nh;
      }
      const n = clone(base);
      if (target === 'video') { n.video.x = r1(r.x); n.video.y = r1(r.y); n.video.width = r1(r.w); n.video.height = r1(r.h); }
      else {
        const t = n.stickers.find((x) => x.id === target);
        if (t.binding === 'video') { const [u, vv, ww, hh] = canvasToVideoSticker(vbox, r); t.rect = { x: u, y: vv, w: ww, h: hh }; }
        else t.rect = { x: r1(r.x), y: r1(r.y), w: r1(r.w), h: r1(r.h) };
      }
      setSpec(n); setDirty(true); setOverlay(null);
    };
    const up = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); };
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', up);
  };

  // ---------- actions ----------
  const addSticker = (a) => update((n) => {
    const w = Math.min(400, a.width), h = w * a.height / a.width;
    const z = Math.max(20, ...n.stickers.map((x) => x.z_index)) + 1;
    const sid = 's' + uid().slice(0, 6);
    n.stickers.push({ id: sid, asset_id: a.id, binding: 'canvas', rect: { x: r1((W - w) / 2), y: r1((H - h) / 2), w: r1(w), h: r1(h) },
      opacity: 1, z_index: z, visible: true, locked: false });
    setTimeout(() => setSel(sid));
  });
  const setBinding = (st, b) => update((n) => {
    const t = n.stickers.find((x) => x.id === st.id);
    if (t.binding === b) return;
    if (b === 'video') { const [u, vv, ww, hh] = canvasToVideoSticker(vbox, t.rect); t.rect = { x: u, y: vv, w: ww, h: hh }; }
    else { const r = videoStickerToCanvas(vbox, t.rect.x, t.rect.y, t.rect.w, t.rect.h); t.rect = { x: r1(r.x), y: r1(r.y), w: r1(r.w), h: r1(r.h) }; }
    t.binding = b;
  });
  const stickerCanvasRect = (st) => st.binding === 'video' ? videoStickerToCanvas(vbox, st.rect.x, st.rect.y, st.rect.w, st.rect.h) : st.rect;
  const setStickerCanvasRect = (st, r) => update((n) => {
    const t = n.stickers.find((x) => x.id === st.id);
    if (t.binding === 'video') { const [u, vv, ww, hh] = canvasToVideoSticker(vbox, r); t.rect = { x: u, y: vv, w: ww, h: hh }; }
    else t.rect = { x: r.x, y: r.y, w: r.w, h: r.h };
  });
  const fitVideo = (how) => update((n) => {
    const c = n.video.crop_source_px; const a = c.w / c.h;
    if (how === 'height') { n.video.height = H; n.video.width = r1(H * a); n.video.y = 0; n.video.x = r1((W - n.video.width) / 2); }
    if (how === 'width') { n.video.width = W; n.video.height = r1(W / a); n.video.x = 0; n.video.y = r1((H - n.video.height) / 2); }
    if (how === 'center') { n.video.x = r1((W - n.video.width) / 2); n.video.y = r1((H - n.video.height) / 2); }
  });
  const setCrop = (c) => update((n) => {
    const sw = n.video.source_width, sh = n.video.source_height;
    c.x = Math.max(0, Math.min(c.x, sw - 2)); c.y = Math.max(0, Math.min(c.y, sh - 2));
    c.w = Math.max(2, Math.min(c.w, sw - c.x)); c.h = Math.max(2, Math.min(c.h, sh - c.y));
    n.video.crop_source_px = c;
    if (n.video.keep_aspect) n.video.width = r1(n.video.height * c.w / c.h);
  });
  const adoptFrameSize = () => update((n) => {
    const fw = frame.w, fh = frame.h; const ow = n.video.source_width, oh = n.video.source_height;
    if (Math.abs(fw / fh - ow / oh) / (ow / oh) < 0.01) {
      const k = fw / ow; const c = n.video.crop_source_px;
      n.video.crop_source_px = { x: r1(c.x * k), y: r1(c.y * k), w: r1(c.w * k), h: r1(c.h * k) };
    } else {
      // different shape: show the whole new frame, as large as fits on the canvas, centred
      const k = Math.min(W / fw, H / fh);
      n.video.crop_source_px = { x: 0, y: 0, w: fw, h: fh };
      n.video.width = r1(fw * k); n.video.height = r1(fh * k);
      n.video.x = r1((W - n.video.width) / 2); n.video.y = r1((H - n.video.height) / 2);
    }
    n.video.source_width = fw; n.video.source_height = fh;
  });
  adoptRef.current = adoptFrameSize;

  const save = async () => {
    setErr('');
    try { const r = await post(`/templates/${id}/versions`, { spec, note }); toast(`已保存为 v${r.current_version}（运行中的任务不受影响）`, 'ok'); setNote(''); setDirty(false); tpl.reload(); }
    catch (e) { setErr(e.message); }
  };
  const serverRender = async () => {
    setErr('');
    try { const r = await post('/templates/preview-frame', { spec, ...pickBody(), at_s: frameAt }); setOverlay(r.url); }
    catch (e) { setErr(e.message); }
  };
  const trialClip = async () => {
    setErr('');
    try { const r = await post('/templates/preview-clip', { spec, ...pickBody(), at_s: frameAt, seconds: 10 }); setClip(r.url); }
    catch (e) { setErr(e.message); }
  };
  const upload = async (e, kind) => {
    const f = e.target.files[0]; if (!f) return;
    const fd = new FormData(); fd.append('file', f); fd.append('kind', kind);
    try {
      const a = await api('/assets', { method: 'POST', form: fd }); assets.reload();
      if (kind === 'background') update((n) => { n.background.asset_id = a.id; });
      else if (kind === 'outro') { update((n) => { n.outro = { asset_id: a.id }; }); toast('片尾已导入，记得保存新版本', 'ok'); }
      else if (kind === 'music') { update((n) => { n.bgm = { asset_id: a.id, volume: n.bgm?.volume ?? 0.3, fade_out_s: n.bgm?.fade_out_s ?? 3 }; }); toast('已导入，记得保存新版本', 'ok'); }
      else addSticker(a);
    } catch (er) { toastErr(er); }
    e.target.value = '';
  };

  // ---------- render ----------
  const bgA = spec.background.asset_id ? assetById[spec.background.asset_id] : null;
  const c = v.crop_source_px;
  const imgSX = (v.width * s) / c.w, imgSY = (v.height * s) / c.h;
  const sizeMismatch = frame && (frame.w !== v.source_width || frame.h !== v.source_height);
  const sortedStickers = [...spec.stickers].sort((a, b) => b.z_index - a.z_index);

  const stickerEl = (st) => {
    const a = assetById[st.asset_id];
    if (!a || !st.visible) return null;
    if (st.binding === 'video') {
      return html`<div key=${st.id} style=${`position:absolute;left:${v.x * s}px;top:${v.y * s}px;width:${v.width * s}px;height:${v.height * s}px;overflow:hidden;z-index:${st.z_index};pointer-events:none`}>
        <div class=${'layer' + (sel === st.id ? ' sel' : '') + (st.locked ? ' locked' : '')} onPointerDown=${(e) => startDrag(e, st.id, 'move')}
          style=${`pointer-events:auto;left:${st.rect.x * v.width * s}px;top:${st.rect.y * v.height * s}px;width:${st.rect.w * v.width * s}px;height:${st.rect.h * v.height * s}px;opacity:${st.opacity}`}>
          <img src=${a.url} draggable="false" />${sel === st.id && !st.locked && html`<div class="handle" onPointerDown=${(e) => startDrag(e, st.id, 'resize')}></div>`}
        </div></div>`;
    }
    return html`<div key=${st.id} class=${'layer' + (sel === st.id ? ' sel' : '') + (st.locked ? ' locked' : '')} onPointerDown=${(e) => startDrag(e, st.id, 'move')}
      style=${`left:${st.rect.x * s}px;top:${st.rect.y * s}px;width:${st.rect.w * s}px;height:${st.rect.h * s}px;opacity:${st.opacity};z-index:${st.z_index}`}>
      <img src=${a.url} draggable="false" />${sel === st.id && !st.locked && html`<div class="handle" onPointerDown=${(e) => startDrag(e, st.id, 'resize')}></div>`}</div>`;
  };

  return html`
    <div class="topbar"><a class="btn ghost sm" href="#/templates">← 模板</a>
      <input style="font-size:16px;font-weight:600;width:220px" value=${tpl.data.name}
        onChange=${async (e) => { await put(`/templates/${id}`, { name: e.target.value }); tpl.reload(); }} />
      <span class="badge plain">当前 v${tpl.data.current_version}</span>${dirty && html`<span class="badge b-warn">未保存</span>`}
      <span class="spacer"></span>
      <select value=${pick ?? ''} onChange=${(e) => setPick(e.target.value)} title="用于预览和对齐的素材画面" style="max-width:260px">
        ${!(sources.data?.items || []).length && !libItems.length && html`<option value="">没有素材</option>`}
        ${(sources.data?.items || []).length > 0 && html`<optgroup label="直播源">${sources.data.items.map((x) => html`<option value=${'s:' + x.id}>预览：${x.display_name || x.room_id}</option>`)}</optgroup>`}
        ${libItems.length > 0 && html`<optgroup label="本地素材库">${libItems.map((x) => html`<option value=${'u:' + x.id}>素材：${x.filename}</option>`)}</optgroup>`}</select>
      <${Btn} onClick=${serverRender}>服务器真实渲染<//><${Btn} onClick=${trialClip}>10 秒试渲染<//>
      <input placeholder="版本备注" value=${note} onInput=${(e) => setNote(e.target.value)} style="width:120px" />
      <${Btn} kind="primary" onClick=${save}>保存新版本<//>
    </div>
    ${err && html`<div class="notice err">${err}</div>`}
    ${!frame && html`<div class="notice info">还没有可用的预览画面，视频区域显示为占位图。可以先到 <a href="#/uploads">本地上传</a> 把视频传进素材库，再在右上角“预览”里选择它。</div>`}
    ${sizeMismatch && html`<div class="notice warn">预览画面尺寸为 ${frame.w}×${frame.h}，模板记录的是 ${v.source_width}×${v.source_height}。
      <${Btn} sm onClick=${adoptFrameSize}>按此画面调整<//></div>`}
    <div class="editor">
      <div class="card" style="padding:12px">
        <h3 style="margin-top:0">图层</h3>
        <div class="layers">
          ${sortedStickers.map((st) => html`<div class=${'ly' + (sel === st.id ? ' on' : '')} onClick=${() => setSel(st.id)}>
            <img src=${assetById[st.asset_id]?.url} />贴纸 ${st.binding === 'video' ? '（跟随视频）' : ''}${!st.visible ? ' · 隐藏' : ''}${st.locked ? ' 🔒' : ''}</div>`)}
          <div class=${'ly' + (sel === 'video' ? ' on' : '')} onClick=${() => setSel('video')}>▶ 视频</div>
          <div class=${'ly' + (sel === 'bg' ? ' on' : '')} onClick=${() => setSel('bg')}>▦ 背景</div>
        </div>
        <h3>贴纸库 <label class="btn sm" style="float:right">上传<input type="file" accept="image/png,image/jpeg,image/webp" hidden onChange=${(e) => upload(e, 'sticker')} /></label></h3>
        <div class="asset-grid">${assets.data.items.filter((a) => a.kind === 'sticker').map((a) => html`<div class="a" title=${'添加 ' + a.filename} onClick=${() => addSticker(a)}><img src=${a.url} /></div>`)}</div>
        <h3>背景库 <label class="btn sm" style="float:right">上传<input type="file" accept="image/png,image/jpeg,image/webp" hidden onChange=${(e) => upload(e, 'background')} /></label></h3>
        <div class="asset-grid">${assets.data.items.filter((a) => a.kind === 'background').map((a) => html`<div class="a" title=${a.filename} onClick=${() => update((n) => { n.background.asset_id = a.id; })}><img src=${a.url} /></div>`)}</div>
        <${BgmPanel} spec=${spec} update=${update} music=${assets.data.items.filter((a) => a.kind === 'music')}
          onUpload=${(e) => upload(e, 'music')} />
        <${OutroPanel} spec=${spec} update=${update} outros=${assets.data.items.filter((a) => a.kind === 'outro')}
          onUpload=${(e) => upload(e, 'outro')} />
      </div>

      <div>
        <div class="stage-wrap"><div class="stage" ref=${stageRef} onPointerDown=${() => setSel('bg')}
            style=${`background:${spec.background.color};aspect-ratio:${W}/${H};${H > W ? `max-width:calc(72vh * ${W / H});margin:0 auto` : ''}`}>
          ${bgA && html`<img class="bgimg" src=${bgA.url} style=${`object-fit:${spec.background.fit};z-index:0`} draggable="false" />`}
          <div class=${'layer vbox' + (sel === 'video' ? ' sel' : '')} onPointerDown=${(e) => startDrag(e, 'video', 'move')}
            style=${`left:${v.x * s}px;top:${v.y * s}px;width:${v.width * s}px;height:${v.height * s}px;z-index:10`}>
            ${frame ? html`<img class="frame" src=${frame.url} draggable="false"
                style=${`width:${v.source_width * imgSX}px;height:${v.source_height * imgSY}px;left:${-c.x * imgSX}px;top:${-c.y * imgSY}px`} />`
              : html`<div class="ph">视频画面</div>`}
            ${sel === 'video' && html`<div class="handle" onPointerDown=${(e) => startDrag(e, 'video', 'resize')}></div>`}
          </div>
          ${spec.stickers.map(stickerEl)}
          ${overlay && html`<img class="overlay-img" src=${overlay} style=${`opacity:${overlayOpacity};z-index:20000`} />`}
        </div></div>
        ${frame && frame.dur > 1 && html`<div class="row small" style="margin-top:8px;gap:6px;flex-wrap:wrap;align-items:center" title="换一帧画面来对齐模板；服务器真实渲染和 10 秒试渲染也从这一秒开始">
          <span class="muted">预览画面</span>
          <${Btn} sm onClick=${() => stepFrame(-30)} title="后退 30 秒">« 30s<//><${Btn} sm onClick=${() => stepFrame(-5)} title="后退 5 秒">‹ 5s<//>
          <input type="range" min="0" max=${Math.max(0, frame.dur - 0.5)} step="0.5" value=${slideS ?? frame.at} style="flex:1;min-width:140px"
            onInput=${(e) => setSlideS(+e.target.value)} onChange=${(e) => { setSlideS(null); setAtS(+e.target.value); }} />
          <${Btn} sm onClick=${() => stepFrame(5)} title="前进 5 秒">5s ›<//><${Btn} sm onClick=${() => stepFrame(30)} title="前进 30 秒">30s »<//>
          <${Btn} sm onClick=${() => setAtS(Math.random() * Math.max(0, frame.dur - 0.5))}>随机一帧<//>
          <span class="muted" style="min-width:96px;text-align:right">${frameBusy ? '截取中…' : `${fmtS(slideS ?? frame.at)} / ${fmtS(frame.dur)}`}</span>
        </div>`}
        <div class="row small muted" style="margin-top:8px">
          画布 ${W}×${H}（${H > W ? '竖屏 · Shorts' : '横屏 · 长视频'}）
          <${Btn} sm onClick=${() => { if (!confirm(`改成${H > W ? '横屏 1920×1080' : '竖屏 1080×1920'}？视频会重新铺满画面高度，贴纸位置可能需要重新调整。`)) return;
            update((n) => { const nw = n.canvas.height, nh = n.canvas.width; n.canvas = { width: nw, height: nh };
              const c2 = n.video.crop_source_px; const a = c2.w / c2.h;
              n.video.height = nh; n.video.width = r1(nh * a); n.video.y = 0; n.video.x = r1((nw - n.video.width) / 2); }); }}>
            ${H > W ? '改成横屏' : '改成竖屏'}<//>
          · 显示比例 ${(s * 100).toFixed(0)}% · 拖动移动，右下角手柄缩放（贴纸按住 Shift 可自由缩放）
          ${overlay && html`<span class="spacer" style="flex:1"></span>真实渲染叠加 <input type="range" min="0" max="1" step="0.05" value=${overlayOpacity} onInput=${(e) => setOverlayOpacity(+e.target.value)} />
            <${Btn} sm onClick=${() => setOverlay(null)}>关闭叠加<//>`}
        </div>
      </div>

      <div class="card" style="padding:14px">
        ${sel === 'bg' && html`<h3 style="margin-top:0">背景</h3>
          <${Field} label="填充方式"><select value=${spec.background.fit} onChange=${(e) => update((n) => { n.background.fit = e.target.value; })}>
            <option value="cover">铺满裁切 (cover)</option><option value="contain">完整显示 (contain)</option></select><//>
          <${Field} label="底色"><input type="color" value=${spec.background.color} onInput=${(e) => update((n) => { n.background.color = e.target.value; })} /><//>
          ${spec.background.asset_id && html`<${Btn} sm onClick=${() => update((n) => { n.background.asset_id = null; })}>移除背景图<//>`}`}

        ${sel === 'video' && html`<h3 style="margin-top:0">视频位置（画布像素）</h3>
          <div><${Num} label="X" value=${v.x} onChange=${(x) => update((n) => { n.video.x = x; })} /><${Num} label="Y" value=${v.y} onChange=${(x) => update((n) => { n.video.y = x; })} />
            <${Num} label="宽" value=${v.width} onChange=${(x) => update((n) => { n.video.width = x; if (n.video.keep_aspect) n.video.height = r1(x * c.h / c.w); })} />
            <${Num} label="高" value=${v.height} onChange=${(x) => update((n) => { n.video.height = x; if (n.video.keep_aspect) n.video.width = r1(x * c.w / c.h); })} /></div>
          <${Switch} checked=${v.keep_aspect} onChange=${(x) => update((n) => { n.video.keep_aspect = x; if (x) n.video.width = r1(n.video.height * c.w / c.h); })} label="锁定宽高比" />
          <div class="row" style="margin:10px 0"><${Btn} sm onClick=${() => fitVideo('height')}>高度铺满</${Btn}><${Btn} sm onClick=${() => fitVideo('width')}>宽度铺满<//><${Btn} sm onClick=${() => fitVideo('center')}>居中<//></div>
          <${ZoomCrop} v=${v} c=${c} setCrop=${setCrop} />
          <h3>裁剪（原视频像素，${v.source_width}×${v.source_height}）</h3>
          <div><${Num} label="左" value=${c.x} onChange=${(x) => setCrop({ ...c, x })} /><${Num} label="上" value=${c.y} onChange=${(x) => setCrop({ ...c, y: x })} />
            <${Num} label="宽" value=${c.w} onChange=${(x) => setCrop({ ...c, w: x })} /><${Num} label="高" value=${c.h} onChange=${(x) => setCrop({ ...c, h: x })} /></div>
          <div class="row"><${Btn} sm onClick=${() => setCrop({ x: 0, y: 0, w: v.source_width, h: v.source_height })}>不裁剪<//>
            <${Btn} sm onClick=${() => { const t = Math.round(v.source_height * 0.1); setCrop({ x: 0, y: t, w: v.source_width, h: v.source_height - 2 * t }); }}>上下各裁 10%<//></div>`}

        ${selSticker && (() => {
          const st = selSticker; const cr = stickerCanvasRect(st); const a = assetById[st.asset_id];
          return html`<h3 style="margin-top:0">贴纸</h3>
            <${Field} label="绑定方式" hint=${st.binding === 'video' ? '跟随视频框移动缩放，超出视频框的部分被裁掉' : '固定在画布上'}>
              <select value=${st.binding} onChange=${(e) => setBinding(st, e.target.value)}><option value="canvas">固定在画布</option><option value="video">跟随视频</option></select><//>
            <div><${Num} label="X" value=${r1(cr.x)} onChange=${(x) => setStickerCanvasRect(st, { ...cr, x })} /><${Num} label="Y" value=${r1(cr.y)} onChange=${(x) => setStickerCanvasRect(st, { ...cr, y: x })} />
              <${Num} label="宽" value=${r1(cr.w)} onChange=${(x) => setStickerCanvasRect(st, { ...cr, w: x })} /><${Num} label="高" value=${r1(cr.h)} onChange=${(x) => setStickerCanvasRect(st, { ...cr, h: x })} /></div>
            <${Btn} sm onClick=${() => setStickerCanvasRect(st, { ...cr, h: cr.w * a.height / a.width })}>恢复原始比例<//>
            <${Field} label=${`不透明度 ${Math.round(st.opacity * 100)}%`}><input type="range" min="0" max="1" step="0.01" value=${st.opacity}
              onInput=${(e) => update((n) => { n.stickers.find((x) => x.id === st.id).opacity = +e.target.value; })} /><//>
            <div class="row"><${Switch} checked=${st.visible} onChange=${(x) => update((n) => { n.stickers.find((y) => y.id === st.id).visible = x; })} label="显示" />
              <${Switch} checked=${st.locked} onChange=${(x) => update((n) => { n.stickers.find((y) => y.id === st.id).locked = x; })} label="锁定" /></div>
            <div class="row" style="margin-top:10px">
              <${Btn} sm onClick=${() => update((n) => { n.stickers.find((x) => x.id === st.id).z_index += 1; })}>上移一层<//>
              <${Btn} sm onClick=${() => update((n) => { const t = n.stickers.find((x) => x.id === st.id); t.z_index = Math.max(20, t.z_index - 1); })}>下移一层<//>
              <${Btn} sm kind="danger" onClick=${() => { update((n) => { n.stickers = n.stickers.filter((x) => x.id !== st.id); }); setSel('video'); }}>删除<//></div>
            <div class="muted small" style="margin-top:6px">层级 z=${st.z_index}（视频为 10，背景为 0）</div>`;
        })()}

        <hr/>
        <details><summary class="small" style="cursor:pointer;font-weight:600">音频与封面</summary>
          <${Field} label="片段边界淡入淡出（毫秒，0 = 硬切）" hint="10–30ms 可减轻拼接处爆音"><input type="number" min="0" max="30" value=${spec.audio_policy.boundary_fade_ms}
            onChange=${(e) => update((n) => { n.audio_policy.boundary_fade_ms = Math.max(0, Math.min(30, +e.target.value)); })} /><//>
          <${Field} label="封面截图来源"><select value=${spec.thumbnail.frame_source} onChange=${(e) => update((n) => { n.thumbnail.frame_source = e.target.value; })}>
            <option value="video_crop">裁剪后的视频主体</option><option value="composite">最终合成画面</option></select><//>
          <${Field} label="封面提示词（留空则用 AI 设置里的统一提示词）" hint="封面的画面和文字都由提示词决定。可用变量：{content_tags} {duration_minutes} {title_ja}">
            <textarea value=${spec.thumbnail.prompt} onInput=${(e) => update((n) => { n.thumbnail.prompt = e.target.value; })} /><//>
        </details>
        <hr/>
        <details><summary class="small" style="cursor:pointer;font-weight:600">历史版本</summary>
          ${(tpl.data.versions || []).map((ver) => html`<div class="row small" style="padding:4px 0">v${ver.version} <span class="muted">${fmtTime(ver.created_at)} ${ver.note || ''}</span>
            <span class="spacer" style="flex:1"></span>${ver.version !== tpl.data.current_version && html`<${Btn} sm onClick=${async () => { await post(`/templates/${id}/versions/${ver.id}/restore`); tpl.reload(); toast('已恢复为新版本', 'ok'); }}>恢复<//>`}</div>`)}
        </details>
      </div>
    </div>
    ${clip && html`<${Modal} wide title="10 秒试渲染（真实编码参数）" onClose=${() => setClip(null)}><video class="player" controls autoplay src=${clip}></video><//>`}`;
}
