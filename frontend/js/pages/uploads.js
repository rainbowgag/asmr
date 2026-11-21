import { html, useState, useEffect, useRef, post, put, del, Btn, Badge, jobState, Field, Modal, Switch, TagInput, useApi, useInterval, fmtTime, fmtAgo, fmtBytes, fmtDur, toast, toastErr, putChunk, go } from '../lib.js';

const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;
const ITEM_STATE = {
  checking: ['b-info', '检查中'], bad: ['b-err', '无法读取'], idle: ['', '未发布'], publishing: ['b-accent', '发布中'],
  published: ['b-ok', '已发布'], uploaded_private: ['b-ok', '已上传(私享)'], problem: ['b-err', '需处理'], missing: ['b-err', '文件缺失'],
  merging: ['b-accent', '合并中'],
};
const PRIVACY = { scheduled: '按时间定时公开', public: '上传后立即公开', private: '私享（只上传，不公开）' };
const FILTERS = [['all', '全部'], ['idle', '未发布'], ['shorts', '只发 Shorts'], ['publishing', '发布中'], ['done', '已发布'], ['problem', '需处理']];

// ------------------------------------------------------------- upload queue ---
// Files go up in 8 MB pieces, so each one can be paused and resumed (also after a
// page reload: select the same file again and it continues where it stopped).
const CHUNK = 8 * 1024 * 1024;
const UP_LABEL = { wait: '待上传', paused: '已暂停', cancel: '已取消' };

function UploadQueue({ onUploaded }) {
  const [files, setFiles] = useState([]);   // {key, file, progress, state: wait|up|paused|done|err|cancel, msg, uid}
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(false);
  const latest = useRef([]);
  latest.current = files;
  const cur = useRef(null);                  // {key, ctrl} of the piece in flight
  const running = useRef(false);
  const held = useRef(false);                // "全部暂停"
  const get = (key) => latest.current.find((y) => y.key === key);
  const upd = (key, x) => setFiles((f) => { const n = f.map((y) => (y.key === key ? { ...y, ...x } : y)); latest.current = n; return n; });
  const add = (list) => setFiles((f) => { const n = [...f, ...[...list].map((file) => ({ key: Math.random(), file, progress: 0, state: 'wait', msg: '' }))]; latest.current = n; return n; });

  const uploadOne = async (key) => {
    const f = get(key).file;
    upd(key, { state: 'up', msg: '' });
    const begin = await post('/uploads/chunked', { filename: f.name, size: f.size });
    let off = begin.received;
    upd(key, { uid: begin.id, progress: off / f.size });
    while (off < f.size) {
      if (get(key)?.state !== 'up') return false;          // paused / cancelled meanwhile
      const ctrl = new AbortController();
      cur.current = { key, ctrl };
      try {
        off = (await putChunk(`/uploads/chunked/${begin.id}?offset=${off}`, f.slice(off, off + CHUNK), ctrl.signal)).received;
      } catch (e) {
        if (ctrl.signal.aborted) return false;
        if (e.status === 409) { off = (await post('/uploads/chunked', { filename: f.name, size: f.size })).received; continue; }
        throw e;
      } finally { cur.current = null; }
      upd(key, { progress: off / f.size });
    }
    upd(key, { msg: '服务器检查中…' });
    const r = await post(`/uploads/chunked/${begin.id}/finish`);
    upd(key, { state: 'done', progress: 1, msg: `${fmtDur(r.duration_s * 1e6)} · ${r.width}×${r.height}` });
    return true;
  };
  const run = async () => {
    if (running.current) return;
    running.current = true; setBusy(true);
    let ok = 0;
    for (;;) {
      const next = !held.current && latest.current.find((y) => y.state === 'wait');
      if (!next) break;
      try { if (await uploadOne(next.key)) ok++; } catch (e) { upd(next.key, { state: 'err', msg: e.message }); }
    }
    running.current = false; setBusy(false);
    if (ok) { toast(`已加入素材库 ${ok} 个视频`, 'ok'); onUploaded(); }
  };
  const stopCurrent = (key) => { if (cur.current && (key == null || cur.current.key === key)) cur.current.ctrl.abort(); };
  const pause = (key) => { upd(key, { state: 'paused' }); stopCurrent(key); };
  const resume = (key) => { upd(key, { state: 'wait', msg: '' }); held.current = false; run(); };
  const cancel = async (key) => {
    const f = get(key);
    upd(key, { state: 'cancel' }); stopCurrent(key);
    if (f?.uid) await del(`/uploads/chunked/${f.uid}`).catch(() => {});
  };
  const pauseAll = () => { held.current = true; latest.current.forEach((y) => { if (y.state === 'wait' || y.state === 'up') upd(y.key, { state: 'paused' }); }); stopCurrent(); };
  const resumeAll = () => { held.current = false; latest.current.forEach((y) => { if (y.state === 'paused') upd(y.key, { state: 'wait' }); }); run(); };
  const cancelAll = () => { if (!confirm('取消全部未完成的上传？已传的部分会删除。')) return; latest.current.forEach((y) => { if (['wait', 'up', 'paused', 'err'].includes(y.state)) cancel(y.key); }); };
  const n = (st) => files.filter((f) => f.state === st).length;
  const open = files.filter((f) => ['wait', 'up', 'paused', 'err'].includes(f.state)).length;
  return html`<div class="card"><h2>上传到素材库</h2>
    <p class="muted small" style="margin-top:0">视频先进入下面的“本地素材库”，不会马上发布。上传可以随时暂停、继续；刷新页面后重新选择同一个文件，会从断点继续。</p>
    <label class=${'dropzone' + (drag ? ' on' : '')} onDragOver=${(e) => { e.preventDefault(); setDrag(true); }}
      onDragLeave=${() => setDrag(false)} onDrop=${(e) => { e.preventDefault(); setDrag(false); add(e.dataTransfer.files); }}>
      <input type="file" multiple accept="video/*,.ts,.flv,.mkv" hidden onChange=${(e) => { add(e.target.files); e.target.value = ''; }} />
      点击选择或把视频拖到这里（可多选：mp4 / mkv / mov / ts / flv / webm）
    </label>
    ${files.length > 0 && html`<table class="table" style="margin-top:10px"><tbody>
      ${files.map((f) => html`<tr key=${f.key}>
        <td style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title=${f.file.name}>${f.file.name}</td>
        <td class="muted small">${fmtBytes(f.file.size)}</td>
        <td style="width:200px"><div class=${'bar' + (f.state === 'err' ? ' err' : f.state === 'paused' ? ' warn' : '')} style="margin-top:4px"><i style=${`width:${Math.round(f.progress * 100)}%`}></i></div></td>
        <td class="small">${f.state === 'done' ? html`<span class="badge b-ok">已入库</span> ${f.msg}` : f.state === 'err' ? html`<span class="badge b-err">失败</span> ${f.msg}`
          : html`${UP_LABEL[f.state] || ''}${f.state === 'up' || f.state === 'paused' ? ` ${Math.round(f.progress * 100)}%` : ''}${f.msg ? ` · ${f.msg}` : ''}`}</td>
        <td style="white-space:nowrap">
          ${(f.state === 'up' || f.state === 'wait') && html`<button class="btn ghost sm" onClick=${() => pause(f.key)}>暂停</button>`}
          ${(f.state === 'paused' || f.state === 'err') && html`<button class="btn ghost sm" onClick=${() => resume(f.key)}>${f.state === 'err' ? '重试' : '继续'}</button>`}
          ${['wait', 'up', 'paused', 'err'].includes(f.state) && html`<button class="btn ghost sm" onClick=${() => cancel(f.key)}>取消</button>`}
          ${(f.state === 'done' || f.state === 'cancel') && html`<button class="btn ghost sm" onClick=${() => setFiles(files.filter((y) => y.key !== f.key))}>移除</button>`}</td>
      </tr>`)}</tbody></table>
      <div class="row" style="margin-top:10px;gap:8px;flex-wrap:wrap">
        <span class="small muted">上传中 ${n('up')} · 等待 ${n('wait')} · 暂停 ${n('paused')} · 完成 ${n('done')}</span><span class="spacer" style="flex:1"></span>
        ${(busy || n('wait')) > 0 && html`<${Btn} onClick=${pauseAll}>全部暂停<//>`}
        ${n('paused') > 0 && html`<${Btn} onClick=${resumeAll}>全部继续<//>`}
        ${open > 0 && html`<${Btn} kind="danger" onClick=${cancelAll}>全部取消<//>`}
        ${!busy && files.some((f) => f.state === 'done' || f.state === 'cancel') && html`<${Btn} onClick=${() => setFiles(files.filter((f) => !['done', 'cancel'].includes(f.state)))}>清除已完成<//>`}
        <${Btn} kind="primary" disabled=${busy || !n('wait')} onClick=${() => { held.current = false; run(); }}>${busy ? '上传中…' : `开始上传${n('wait') ? `（${n('wait')} 个）` : ''}`}<//></div>`}
  </div>`;
}

// ------------------------------------------------------------ link downloads ---
const DL_STATE = { queued: ['b-info', '排队中'], downloading: ['b-accent', '下载中'], done: ['b-ok', '已入库'], failed: ['b-err', '失败'], canceled: ['', '已取消'] };

function Downloads({ data, setData, reload }) {
  const [text, setText] = useState('');
  const active = data.downloads.some((d) => d.status === 'queued' || d.status === 'downloading');
  useInterval(() => { if (active) reload(); }, 3000);
  const submit = async () => {
    const urls = text.split(/\s+/).map((x) => x.trim()).filter(Boolean);
    if (!urls.length) return;
    const r = await post('/uploads/downloads', { urls });
    setData(r); setText('');
    toast(`已加入下载 ${r.added} 个${r.rejected.length ? `，${r.rejected.length} 个链接不可用` : ''}`, r.rejected.length ? 'err' : 'ok');
  };
  const act = async (path) => setData(await post(path));
  return html`<div class="card"><h2>从链接下载到素材库</h2>
    <p class="muted small" style="margin-top:0">粘贴视频链接（每行一个）：B 站、YouTube 等视频网站的页面链接，或 .mp4 等视频文件直链。服务器在后台逐个下载，下载完成自动进入素材库。</p>
    <textarea rows="3" value=${text} onInput=${(e) => setText(e.target.value)} placeholder="https://www.bilibili.com/video/BV...&#10;https://example.com/video.mp4" style="width:100%"></textarea>
    <div class="row" style="margin-top:8px"><span class="spacer" style="flex:1"></span><${Btn} kind="primary" disabled=${!text.trim()} onClick=${submit}>开始下载<//></div>
    ${data.downloads.length > 0 && html`<table class="table small" style="margin-top:10px"><tbody>
      ${data.downloads.map((d) => html`<tr key=${d.id}>
        <td style="max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title=${d.url}>${d.title || d.url}</td>
        <td><span class=${'badge ' + DL_STATE[d.status][0]}>${DL_STATE[d.status][1]}</span></td>
        <td style="width:180px">${d.status === 'downloading' && html`<div class="bar"><i style=${`width:${Math.round(d.progress * 100)}%`}></i></div>
          <div class="muted">${d.downloaded_bytes ? fmtBytes(d.downloaded_bytes) : ''}${d.total_bytes ? ` / ${fmtBytes(d.total_bytes)}` : ''}</div>`}
          ${d.status === 'failed' && html`<span class="err-text" title=${d.error}>${(d.error || '').slice(0, 80)}</span>`}</td>
        <td style="white-space:nowrap">
          ${(d.status === 'queued' || d.status === 'downloading') && html`<button class="btn ghost sm" onClick=${() => act(`/uploads/downloads/${d.id}/cancel`)}>取消</button>`}
          ${(d.status === 'failed' || d.status === 'canceled') && html`<button class="btn ghost sm" onClick=${() => act(`/uploads/downloads/${d.id}/retry`)}>重试</button>`}
          ${!['queued', 'downloading'].includes(d.status) && html`<button class="btn ghost sm" onClick=${async () => setData(await del(`/uploads/downloads/${d.id}`))}>移除</button>`}</td>
      </tr>`)}</tbody></table>`}
  </div>`;
}

// --------------------------------------------------------------- trim intro ---
function TrimDialog({ items, onClose, onDone }) {
  const [sec, setSec] = useState(items.length === 1 && items[0].intro_s ? items[0].intro_s : 10);
  const go = async (s) => {
    const r = await post('/uploads/trim', { ids: items.map((x) => x.id), seconds: +s || 0 });
    onDone(r);
    if (r.skipped.length) toastErr(`有 ${r.skipped.length} 个没有修改：${r.skipped[0]}`); else toast(+s ? `已设置去掉前 ${+s} 秒` : '已取消去片头', 'ok');
    onClose();
  };
  return html`<${Modal} title=${`去片头（${items.length} 个视频）`} onClose=${onClose}
    footer=${html`<${Btn} onClick=${() => go(0)}>不去片头<//><${Btn} kind="primary" onClick=${() => go(sec)}>确定<//>`}>
    <${Field} label="去掉视频开头的秒数" hint="发布长视频和截取 Shorts 时都会跳过这一段；可以随时修改或取消">
      <input type="number" min="0" max="3600" step="0.5" value=${sec} onInput=${(e) => setSec(e.target.value)} style="max-width:160px" /> 秒<//>
  <//>`;
}

// -------------------------------------------------------------------- merge ---
function MergeDialog({ data, items, onClose, onDone }) {
  const [list, setList] = useState(items);
  const [title, setTitle] = useState('');
  const [busy, setBusy] = useState(false);
  const move = (i, d) => { const n = [...list]; [n[i], n[i + d]] = [n[i + d], n[i]]; setList(n); };
  const total = list.reduce((s, x) => s + Math.max(0, (x.duration_s || 0) - (x.intro_s || 0)), 0);
  const sizes = new Set(list.map((x) => `${x.width}×${x.height}`));
  const auto = data.settings.auto_publish;
  const submit = async () => {
    setBusy(true);
    try {
      const r = await post('/uploads/merge', { ids: list.map((x) => x.id), title: title.trim() });
      onDone(r); toast('已加入合并队列，服务器在后台合并', 'ok'); onClose();
    } catch (e) { toastErr(e); setBusy(false); }
  };
  return html`<${Modal} title=${`合并 ${list.length} 个视频`} onClose=${onClose}
    footer=${html`<${Btn} onClick=${onClose}>取消<//><${Btn} kind="primary" disabled=${busy} onClick=${submit}>${busy ? '提交中…' : '开始合并'}<//>`}>
    <p class="small muted" style="margin-top:0">按下面的顺序首尾相接合成一个新视频（约 ${fmtDur(total * 1e6)}）。设置过“去片头”的视频，会先去掉片头再合并。</p>
    <table class="table small"><tbody>${list.map((x, i) => html`<tr key=${x.id}>
      <td style="width:28px" class="muted">${i + 1}</td>
      <td style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title=${x.filename}>${x.filename}</td>
      <td class="muted">${x.duration_s != null ? fmtDur(x.duration_s * 1e6) : ''}${x.intro_s > 0 ? ` · 去片头 ${x.intro_s} 秒` : ''}</td>
      <td style="white-space:nowrap"><button class="btn ghost sm" disabled=${i === 0} onClick=${() => move(i, -1)}>↑</button><button class="btn ghost sm" disabled=${i === list.length - 1} onClick=${() => move(i, 1)}>↓</button></td>
    </tr>`)}</tbody></table>
    ${sizes.size > 1 && html`<div class="notice warn small">这些视频的画面尺寸不同（${[...sizes].join('、')}），会统一成第一个视频的 ${list[0].width}×${list[0].height}，不足的部分加黑边，需要重新编码，耗时较长。</div>`}
    <${Field} label="新视频文件名" hint="留空则用第一个视频的文件名加“（合并N个）”；标题方式选“用文件名”时它就是标题">
      <input value=${title} maxlength="200" onInput=${(e) => setTitle(e.target.value)} placeholder=${`${(list[0].filename || '').replace(/\.[^.]+$/, '')}（合并${list.length}个）`} style="width:100%" /><//>
    <div class="notice warn small">合并成功后，原来这 ${list.length} 个视频会从素材库<b>删除</b>（文件一起删除）。合并失败或取消时原视频保持不变。</div>
    <p class="small muted">${auto ? '新视频进入素材库后，按“自动发布素材库”的计划（每天条数、发布时间）排队发布。' : '“自动发布素材库”目前是关闭的：新视频进入素材库后，需要手动点“发布”，或在下面的设置里开启自动发布。'}</p>
  <//>`;
}

const MG_STATE = { queued: ['b-info', '排队中'], merging: ['b-accent', '合并中'], done: ['b-ok', '已完成'], failed: ['b-err', '失败'], canceled: ['', '已取消'] };

function Merges({ data, setData, reload }) {
  const rows = data.merges || [];
  const active = rows.some((m) => m.status === 'queued' || m.status === 'merging');
  useInterval(() => { if (active) reload(); }, 3000);
  if (!rows.length) return null;
  const act = async (path, method = post) => { try { setData(await method(path)); } catch (e) { toastErr(e); } };
  return html`<div style="margin-bottom:12px"><div class="small muted" style="margin-bottom:4px">合并任务</div>
    <table class="table small"><tbody>${rows.map((m) => html`<tr key=${m.id}>
      <td style="max-width:320px"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title=${m.names.join('\n')}>${m.title}</div>
        <div class="muted">${m.count} 个视频合并</div></td>
      <td><span class=${'badge ' + MG_STATE[m.status][0]}>${MG_STATE[m.status][1]}</span></td>
      <td style="width:180px">${m.status === 'merging' && html`<div class="bar"><i style=${`width:${Math.round(m.progress * 100)}%`}></i></div><div class="muted">${Math.round(m.progress * 100)}%</div>`}
        ${m.status === 'failed' && html`<span class="err-text" title=${m.error}>${(m.error || '').slice(0, 80)}</span>`}
        ${m.status === 'queued' && m.error && html`<span class="muted">${m.error}</span>`}</td>
      <td style="white-space:nowrap">
        ${(m.status === 'queued' || m.status === 'merging') && html`<button class="btn ghost sm" onClick=${() => confirm('取消这个合并？原视频会回到素材库。') && act(`/uploads/merges/${m.id}/cancel`)}>取消</button>`}
        ${(m.status === 'failed' || m.status === 'canceled') && html`<button class="btn ghost sm" onClick=${() => act(`/uploads/merges/${m.id}/retry`)}>重试</button>`}
        ${!['queued', 'merging'].includes(m.status) && html`<button class="btn ghost sm" onClick=${() => act(`/uploads/merges/${m.id}`, del)}>移除</button>`}</td>
    </tr>`)}</tbody></table></div>`;
}

// ----------------------------------------------------------- publish dialog ---
function PublishDialog({ data, ids, onClose, onDone }) {
  const s = data.settings;
  const hasTpl = data.templates.length > 0;
  const [o, setO] = useState({
    channel_id: s.channel_id || data.effective_channel_id || '',
    template_mode: hasTpl ? (s.template_mode || 'item') : 'none',
    template_id: s.template_id || (data.templates.length === 1 ? data.templates[0].id : ''), remove_speech: !!s.remove_speech,
    title_mode: s.title_mode || 'ai', privacy: s.privacy || 'scheduled', per_day: s.per_day || 1,
    publish_slots: s.publish_slots?.length ? s.publish_slots : ['20:00'],
  });
  const [remember, setRemember] = useState(true);
  const [res, setRes] = useState(null);
  const set = (k, v) => setO({ ...o, [k]: v });
  const picked = data.items.filter((x) => ids.includes(x.id));
  const noTpl = o.template_mode === 'item' ? picked.filter((x) => !x.template_name) : [];
  const blocker = !o.channel_id ? '请选择发布频道' : o.template_mode === 'fixed' && !o.template_id ? '请选择要统一使用的模板'
    : noTpl.length ? `${noTpl.length} 个视频没有模板，也没有默认模板` 
    : o.privacy === 'scheduled' && (!o.publish_slots.length || o.publish_slots.some((x) => !HHMM.test(x))) ? '发布时间格式应为 HH:MM' : '';
  const submit = async () => {
    const body = { ids, ...o, channel_id: +o.channel_id, use_template: o.template_mode !== 'none',
      template_id: o.template_id ? +o.template_id : null, per_day: +o.per_day || 1 };
    const r = await post('/uploads/publish', body);
    if (remember) {
      const { ids: _ids, template_id: _t, ...defaults } = body;   // the default template is set separately
      await put('/uploads/settings', defaults).catch(() => {});
    }
    setRes(r); onDone();
  };
  const failed = res ? res.results.filter((x) => !x.ok) : [];
  return html`<${Modal} title=${`发布 ${ids.length} 个视频`} onClose=${onClose} wide
    footer=${res ? html`<${Btn} kind="primary" onClick=${onClose}>完成<//>` : html`${blocker && html`<span class="small err-text" style="margin-right:auto">${blocker}</span>`}
      <${Btn} onClick=${onClose}>取消<//><${Btn} kind="primary" disabled=${!!blocker} onClick=${submit}>加入发布队列<//>`}>
    ${res ? html`<div class=${'notice ' + (failed.length ? 'warn' : 'ok')}>已加入发布队列 ${res.queued} 个${failed.length ? `，${failed.length} 个没有加入：` : '。'}</div>
      ${failed.map((x) => html`<div class="small">· ${x.filename || '#' + x.id}：${x.error}</div>`)}` : html`
      ${!data.auto_publication && o.privacy !== 'private' && html`<div class="notice warn">仪表盘的“自动公开/定时公开”还没打开：视频会上传但保持<b>私享</b>。要公开请先到 <a href="#/dashboard">仪表盘</a> 打开它。</div>`}
      <div class="fields-2">
        <${Field} label="发布到频道"><select value=${o.channel_id} onChange=${(e) => set('channel_id', e.target.value)}>
          <option value="">— 选择频道 —</option>
          ${data.channels.map((c) => html`<option value=${c.id}>${c.title || '频道 #' + c.id}${c.auth_status === 'ok' ? '' : '（未授权）'}</option>`)}</select><//>
        <${Field} label="标题" hint=${o.title_mode === 'ai' && !data.ai_ready ? 'AI 未配置：会用本地标题模板（带内容标签和编号）' : ''}><select value=${o.title_mode} onChange=${(e) => set('title_mode', e.target.value)}>
          <option value="ai">AI 生成（和直播视频一样）</option><option value="filename">使用文件名</option></select><//>
      </div>
      <${Field} label="模板">
        <div style="display:grid;gap:6px">
          <label class="row" style="gap:6px"><input type="radio" name="tm" disabled=${!hasTpl} checked=${o.template_mode === 'item'} onChange=${() => set('template_mode', 'item')} />
            按素材设置：单独做过模板的视频用自己的模板，其余用默认模板${data.default_template ? `「${data.default_template.name}」` : '（还没有设置默认模板）'}</label>
          <label class="row" style="gap:6px"><input type="radio" name="tm" disabled=${!hasTpl} checked=${o.template_mode === 'fixed'} onChange=${() => set('template_mode', 'fixed')} />
            全部用同一个模板
            ${o.template_mode === 'fixed' && html`<select value=${o.template_id} onChange=${(e) => set('template_id', e.target.value)} style="max-width:240px">
              <option value="">— 选择模板 —</option>${data.templates.map((t) => html`<option value=${t.id}>${t.name}${t.width ? `（${t.width}×${t.height}）` : ''}</option>`)}</select>`}</label>
          <label class="row" style="gap:6px"><input type="radio" name="tm" checked=${o.template_mode === 'none'} onChange=${() => set('template_mode', 'none')} />不用模板（按原画面发布）</label>
        </div>
        ${o.template_mode === 'item' && picked.length > 0 && html`<div class="small muted" style="margin-top:6px">${picked.slice(0, 6).map((x) => html`<div>· ${x.filename.slice(0, 40)} → ${x.template_name ? `${x.template_name}${x.template_source === 'default' ? '（默认）' : ''}` : html`<span class="err-text">没有模板</span>`}</div>`)}${picked.length > 6 ? html`<div>…共 ${picked.length} 个</div>` : ''}</div>`}<//>
      <div class="row" style="gap:18px;flex-wrap:wrap;margin:0 0 12px">
        <${Switch} checked=${o.remove_speech} onChange=${(x) => set('remove_speech', x)} label="去人声剪辑（剪掉讲话的部分）" />
      </div>
      <${Field} label="发布方式">
        <div class="row" style="gap:16px;flex-wrap:wrap">${Object.entries(PRIVACY).map(([k, l]) => html`<label class="row" style="gap:6px">
          <input type="radio" name="privacy" checked=${o.privacy === k} onChange=${() => set('privacy', k)} />${l}</label>`)}</div><//>
      <div class="fields-2">
        <${Field} label="每天发布几个" hint="手动发布的视频每天最多上传这么多个，其余顺延到第二天；不占“自动发布素材库”的每日名额">
          <input type="number" min="1" max="20" value=${o.per_day} onInput=${(e) => set('per_day', e.target.value)} /><//>
        ${o.privacy === 'scheduled' && html`<${Field} label="每天发布时间" hint="例如 12:00、20:00；按顺序排到这些时间点">
          <${TagInput} value=${o.publish_slots} onChange=${(x) => set('publish_slots', x)} placeholder="HH:MM 回车" /><//>`}
      </div>
      <label class="row small" style="gap:6px"><input type="checkbox" checked=${remember} onChange=${(e) => setRemember(e.target.checked)} />记住这些选项，下次默认使用</label>`}
  <//>`;
}

// ------------------------------------------------------- make a template ---
function TemplateFor({ item, templates, onClose }) {
  const land = (item.width || 16) >= (item.height || 9);
  const fits = (t) => t.width && t.height && (t.width >= t.height) === land;
  const [tid, setTid] = useState((templates.find(fits) || {}).id || '');
  const createNew = async () => {
    const t = await post('/templates', { name: (item.filename || '新模板').replace(/\.[^.]+$/, '').slice(0, 60), upload_id: item.id });
    go(`templates/${t.id}?upload=${item.id}`);
  };
  const createShorts = async () => {
    const t = await post('/templates', { name: `Shorts · ${(item.filename || '').replace(/\.[^.]+$/, '').slice(0, 50)}`, upload_id: item.id, shorts: true });
    go(`templates/${t.id}?upload=${item.id}`);
  };
  return html`<${Modal} title="用这个视频做模板" onClose=${onClose}>
    <p class="small muted" style="margin-top:0">素材画面 ${item.width}×${item.height}（${land ? '横屏' : '竖屏'}）。模板会按这个画面对齐；套用到其他视频时，画面比例需要一致。</p>
    <div class="row" style="gap:8px;margin-bottom:12px;flex-wrap:wrap"><${Btn} kind="primary" onClick=${createNew}>新建模板（${land ? '横屏 1920×1080' : '竖屏 1080×1920'}，按这个视频）<//>
      ${land && html`<${Btn} onClick=${createShorts}>新建 Shorts 竖屏模板（按这个视频）<//>`}</div>
    ${land && html`<p class="small muted" style="margin-top:-4px">Shorts 竖屏模板：横屏画面铺满竖屏高度、两边裁掉，可以在编辑器里拖动选取要保留的部分。用于“本地视频自动做 Shorts”。</p>`}
    ${templates.length > 0 && html`<div class="row" style="gap:8px;align-items:center">或在现有模板里调整：
      <select value=${tid} onChange=${(e) => setTid(e.target.value)} style="max-width:240px">
        ${templates.map((t) => html`<option value=${t.id}>${t.name}${t.width ? `（${t.width}×${t.height}）` : ''}</option>`)}</select>
      <${Btn} disabled=${!tid} onClick=${async () => { try { await put(`/uploads/${item.id}/template`, { template_id: +tid }); } catch (e) { toastErr(e); return; } go(`templates/${tid}?upload=${item.id}`); }}>用它并打开<//></div>`}
    <p class="small muted">新建或选中的模板会成为这个视频的模板；没单独设置模板的视频发布时用默认模板。</p>
  <//>`;
}

// ------------------------------------------------- whole video or Shorts only ---
function ModeDialog({ item, data, onClose, onDone }) {
  const ls = data.library_shorts;
  const o = item.shorts || {};
  const [mode, setMode] = useState(item.mode || 'full');
  const [sec, setSec] = useState(o.seconds || ls.clip_seconds || 30);
  const [tid, setTid] = useState((item.shorts && (item.shorts.template_id !== ls.template_id ? item.shorts.template_id : '')) || '');
  const [max, setMax] = useState(o.max || 0);
  const [rs, setRs] = useState(o.remove_speech ?? ls.remove_speech ?? true);
  const portrait = data.templates.filter((t) => t.height > t.width);
  const deflt = data.templates.find((t) => t.id === ls.template_id);
  const save = async () => {
    try {
      onDone(await put(`/uploads/${item.id}/mode`, { mode, seconds: +sec || null, template_id: tid ? +tid : null, max: +max || 0, remove_speech: rs }));
      toast(mode === 'shorts' ? '已设为只发 Shorts' : '已设为发布完整视频', 'ok'); onClose();
    } catch (e) { toastErr(e); }
  };
  return html`<${Modal} title=${'发布方式 · ' + item.filename.slice(0, 40)} onClose=${onClose} footer=${html`<${Btn} onClick=${onClose}>取消<//><${Btn} kind="primary" onClick=${save}>保存<//>`}>
    <div class="row" style="gap:20px;margin-bottom:12px">
      <label><input type="radio" checked=${mode === 'full'} onChange=${() => setMode('full')} /> 发布完整视频</label>
      <label><input type="radio" checked=${mode === 'shorts'} onChange=${() => setMode('shorts')} /> 只发 Shorts（不发完整视频）</label></div>
    ${mode === 'full' ? html`<p class="small muted">完整视频在素材库里点“发布”（或开启自动发布）后按发布设置发出。</p>` : html`
      <p class="small muted" style="margin-top:0">从这个视频里截取片段，套上竖屏 Shorts 模板逐条发布，截过的片段不会重复使用。
        每天条数和发布时间用下面“本地视频自动做 Shorts”的设置；这里设置后即使那个开关关着也会做（需要仪表盘“自动运行”已打开）。
        多个视频设为只发 Shorts 时轮流做。</p>
      <div class="fields-2">
        <${Field} label="每条 Shorts 秒数" hint="5–180 秒（不含模板片尾）"><input type="number" min="5" max="180" value=${sec} onInput=${(e) => setSec(e.target.value)} /><//>
        <${Field} label="最多做几条" hint="0 = 一直做到这个视频没有可用片段"><input type="number" min="0" max="1000" value=${max} onInput=${(e) => setMax(e.target.value)} /><//>
        <${Field} label="Shorts 模板（竖屏）" hint=${portrait.length ? '模板的画面比例要和这个视频一致' : '还没有竖屏模板：点这个视频的“做模板”→“新建 Shorts 竖屏模板”'}>
          <select value=${tid} onChange=${(e) => setTid(e.target.value)}>
            <option value="">${deflt ? `默认：${deflt.name}` : '默认（未设置，请选一个）'}</option>
            ${[...portrait, ...data.templates.filter((t) => !(t.height > t.width))].map((t) => html`<option value=${t.id}>${t.name}${t.width ? `（${t.width}×${t.height}）` : ''}</option>`)}</select><//>
        <${Field} label="去人声" hint=${rs ? '只截没人讲话的片段' : '任意片段都可以截'}>
          <${Switch} checked=${rs} onChange=${setRs} label=${rs ? '只用无人声片段' : '保留讲话'} /><//>
      </div>
      ${item.shorts && html`<p class="small muted">已做 ${item.shorts.made} 条${item.shorts.exhausted ? '，片段已用完' : ''}。</p>`}`}
  <//>`;
}

// ------------------------------------------------------------------ library ---
function Library({ data, reload, setData }) {
  const [sel, setSel] = useState(new Set());
  const [filter, setFilter] = useState('all');
  const [dialog, setDialog] = useState(null);
  const [tplFor, setTplFor] = useState(null);
  const [trim, setTrim] = useState(null);
  const [modeFor, setModeFor] = useState(null);
  const [merge, setMerge] = useState(null);
  const isDone = (x) => x.state === 'published' || x.state === 'uploaded_private';
  const isShorts = (x) => x.mode === 'shorts';
  const match = (x) => filter === 'all' || (filter === 'shorts' ? isShorts(x) : filter === 'done' ? isDone(x)
    : filter === 'idle' ? x.state === 'idle' && !isShorts(x) : x.state === filter);
  const items = data.items.filter(match);
  const selectable = (x) => x.state === 'idle' && !isShorts(x);
  const chosen = data.items.filter((x) => sel.has(x.id) && selectable(x));
  const toggle = (id) => { const n = new Set(sel); if (n.has(id)) n.delete(id); else n.add(id); setSel(n); };
  const allIdle = items.filter(selectable);
  const counts = {
    idle: data.items.filter((x) => x.state === 'idle' && !isShorts(x)).length, shorts: data.items.filter(isShorts).length, publishing: data.items.filter((x) => x.state === 'publishing').length,
    done: data.items.filter(isDone).length, problem: data.items.filter((x) => x.state === 'problem').length,
  };
  const setTpl = async (x, tid) => {
    try { setData(await put(`/uploads/${x.id}/template`, { template_id: tid ? +tid : null })); toast('已设置这个视频的模板', 'ok'); }
    catch (e) { toastErr(e); }
  };
  const cancel = async (x) => { if (!confirm(`取消发布「${x.filename}」？视频会留在素材库里。`)) return; setData(await post(`/uploads/${x.id}/cancel`)); toast('已取消发布', 'ok'); };
  const remove = async (list) => {
    if (!confirm(list.length === 1 ? `删除「${list[0].filename}」？视频文件会一起删除。` : `删除选中的 ${list.length} 个视频？视频文件会一起删除。`)) return;
    let d = null;
    for (const x of list) { try { d = await del(`/uploads/${x.id}`); } catch (e) { toastErr(`${x.filename}：${e.message}`); } }
    if (d) setData(d);
    setSel(new Set());
  };
  return html`<div class="card"><h2>本地素材库 <span class="muted small">（${data.items.length} 个）</span></h2>
    <div class="row" style="gap:8px;flex-wrap:wrap;margin-bottom:10px">
      <div class="tabs" style="margin:0">${FILTERS.map(([k, l]) => html`<button class=${filter === k ? 'on' : ''} onClick=${() => setFilter(k)}>${l}${k !== 'all' && counts[k] ? ` ${counts[k]}` : ''}</button>`)}</div>
      <span class="spacer" style="flex:1"></span>
      ${allIdle.length > 0 && html`<${Btn} sm onClick=${() => setSel(chosen.length === allIdle.length ? new Set() : new Set(allIdle.map((x) => x.id)))}>${chosen.length === allIdle.length ? '取消全选' : `全选未发布（${allIdle.length}）`}<//>`}
      <${Btn} sm disabled=${!chosen.length} onClick=${() => setTrim(chosen)}>去片头${chosen.length ? `（${chosen.length}）` : ''}<//>
      <${Btn} sm disabled=${chosen.length < 2} title="把选中的视频按顺序合成一个新视频，原视频删除" onClick=${() => setMerge(chosen)}>合并所选${chosen.length >= 2 ? `（${chosen.length}）` : ''}<//>
      <${Btn} sm kind="danger" disabled=${!chosen.length} onClick=${() => remove(chosen)}>删除所选<//>
      <${Btn} kind="primary" disabled=${!chosen.length} onClick=${() => setDialog(chosen.map((x) => x.id))}>发布所选${chosen.length ? `（${chosen.length}）` : ''}<//>
    </div>
    <${Merges} data=${data} setData=${setData} reload=${reload} />
    ${items.length === 0 ? html`<div class="empty">${data.items.length ? '没有符合条件的视频' : '素材库是空的，先在上面上传视频'}</div>` : html`<div class="table-wrap"><table class="table"><thead><tr>
      <th></th><th></th><th>视频</th><th>模板</th><th>状态</th><th>发布设置</th><th>标题 / 发布时间</th><th></th></tr></thead><tbody>
      ${items.map((x) => html`<tr key=${x.id}>
        <td><input type="checkbox" disabled=${!selectable(x)} checked=${sel.has(x.id) && selectable(x)} onChange=${() => toggle(x.id)} /></td>
        <td style="width:96px">${x.file_ok ? html`<img src=${`/api/v1/uploads/${x.id}/thumb.jpg`} loading="lazy" style="width:88px;height:50px;object-fit:cover;border-radius:6px;background:var(--panel-2)" />` : html`<div class="muted small">${x.file_deleted ? '已删除' : '—'}</div>`}</td>
        <td style="max-width:260px"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title=${x.filename}>${x.filename}</div>
          <div class="small muted">${x.duration_s != null ? fmtDur(x.duration_s * 1e6) : '—'}${x.width ? ` · ${x.width}×${x.height}` : ''}${x.size ? ` · ${fmtBytes(x.size)}` : ''} · ${fmtAgo(x.created_at)}</div>
          ${x.intro_s > 0 && html`<div class="small"><span class="badge b-info">去片头 ${x.intro_s} 秒</span></div>`}</td>
        <td class="small" style="min-width:150px">${x.state === 'idle' && data.templates.length ? html`<select value=${x.template_id || ''} onChange=${(e) => setTpl(x, e.target.value)} style="max-width:180px">
            <option value="">${data.default_template ? `默认：${data.default_template.name}` : '默认（未设置）'}</option>
            ${data.templates.map((t) => html`<option value=${t.id}>${t.name}</option>`)}</select>`
          : x.template_name ? html`${x.template_name}${x.template_source === 'default' ? html` <span class="muted">（默认）</span>` : ''}` : html`<span class="muted">—</span>`}</td>
        <td>${isShorts(x) ? html`<span class="badge b-accent">只发 Shorts</span>
            <div class="small muted">${x.shorts.seconds} 秒/条 · 已做 ${x.shorts.made}${x.shorts.max ? ` / ${x.shorts.max}` : ''} 条${x.shorts.exhausted ? ' · 已做完' : ''}${x.shorts.remove_speech ? ' · 去人声' : ''}</div>`
          : (() => { const [c, l] = ITEM_STATE[x.state] || ['', x.state]; return html`<span class=${'badge ' + c}>${l}</span>`; })()}
          ${x.job && html`<div class="small"><a href=${'#/jobs/' + x.job.id}>任务 #${x.job.id}</a> · <${Badge} s=${jobState(x.job)} /></div>`}
          ${x.job?.error_message && x.state === 'problem' && html`<div class="small err-text" title=${x.job.error_message}>${x.job.error_message.slice(0, 60)}</div>`}</td>
        <td class="small">${x.publish ? html`${x.publish.use_template ? (x.publish.template_mode === 'item' ? '按素材模板' : '统一模板') : '原画面'}${x.publish.remove_speech ? ' · 去人声' : ''}<br />${PRIVACY[x.publish.privacy] || ''}${x.publish.privacy === 'scheduled' ? `（每天 ${x.publish.per_day} 个 · ${(x.publish.publish_slots || []).join('、')}）` : ''}` : html`<span class="muted">—</span>`}</td>
        <td class="small" style="max-width:240px">${x.job?.title || '—'}${x.job?.publish_at ? html`<div class="muted">${fmtTime(x.job.publish_at)}</div>` : ''}</td>
        <td style="white-space:nowrap">
          ${x.state === 'idle' && !isShorts(x) && html`<${Btn} sm kind="primary" onClick=${() => setDialog([x.id])}>发布<//>`}
          ${x.file_ok && (x.state === 'idle' || isShorts(x)) && html`<${Btn} sm onClick=${() => setModeFor(x)}>${isShorts(x) ? 'Shorts 设置' : '发布方式'}<//>`}
          ${x.state === 'publishing' && !x.job?.video_id && html`<${Btn} sm onClick=${() => cancel(x)}>取消发布<//>`}
          ${x.file_ok && html`<${Btn} sm kind="ghost" onClick=${() => setTplFor(x)}>做模板<//>`}
          ${x.state !== 'publishing' && x.state !== 'merging' && html`<${Btn} sm kind="ghost" onClick=${() => remove([x])}>${x.file_deleted ? '移除记录' : '删除'}<//>`}</td>
      </tr>`)}</tbody></table></div>`}
    ${merge && html`<${MergeDialog} data=${data} items=${merge} onClose=${() => setMerge(null)} onDone=${(r) => { setData(r); setSel(new Set()); }} />`}
    ${trim && html`<${TrimDialog} items=${trim} onClose=${() => setTrim(null)} onDone=${(r) => { setData(r); setSel(new Set()); }} />`}
    ${tplFor && html`<${TemplateFor} item=${tplFor} templates=${data.templates} onClose=${() => setTplFor(null)} />`}
    ${modeFor && html`<${ModeDialog} item=${modeFor} data=${data} onClose=${() => setModeFor(null)} onDone=${setData} />`}
    ${dialog && html`<${PublishDialog} data=${data} ids=${dialog} onClose=${() => setDialog(null)} onDone=${() => { setSel(new Set()); reload(); }} />`}
  </div>`;
}

// ------------------------------------------------------------------ Shorts ---
function ShortsCard({ data, onSaved }) {
  const [v, setV] = useState(data.library_shorts);
  const [dirty, setDirty] = useState(false);
  useEffect(() => { if (!dirty) setV(data.library_shorts); }, [data.library_shorts]);
  const set = (k, x) => { setV({ ...v, [k]: x }); setDirty(true); };
  const portrait = data.templates.filter((t) => t.height > t.width);
  const save = async () => {
    const r = await put('/uploads/shorts', { ...v, per_day: +v.per_day || 1, clip_seconds: +v.clip_seconds || 18,
      template_id: v.template_id ? +v.template_id : null, channel_id: v.channel_id ? +v.channel_id : null });
    setDirty(false); onSaved(r); toast('已保存', 'ok');
  };
  return html`<div class="card"><h2>本地视频自动做 Shorts ${dirty && html`<span class="badge b-warn">未保存</span>`}
      <span style="float:right"><${Switch} checked=${v.enabled} onChange=${(x) => set('enabled', x)} label=${v.enabled ? '已开启' : '已关闭'} /></span></h2>
    <p class="small muted" style="margin-top:0">每天从素材库的视频里自动截取片段，套上竖屏模板做成 Shorts 发布；截过的片段不会重复使用。
      在素材库里把某个视频的“发布方式”设为“只发 Shorts”，就只从那个视频截（用它自己的秒数和模板），而且这个开关关着也会做；每天条数、发布时间、频道用这里的设置。</p>
    ${v.enabled && !data.auto_run && html`<div class="notice warn">仪表盘的“自动运行”还没打开：Shorts 不会自动生成。请到 <a href="#/dashboard">仪表盘</a> 打开它。</div>`}
    ${v.enabled && !data.auto_publication && html`<div class="notice warn">“自动公开/定时公开”没打开：Shorts 会上传但保持私享。</div>`}
    <div class="fields-3">
      <${Field} label="每天几条"><input type="number" min="1" max="10" value=${v.per_day} onInput=${(e) => set('per_day', e.target.value)} /><//>
      <${Field} label="每条秒数（不含片尾）" hint="5–180 秒"><input type="number" min="5" max="180" value=${v.clip_seconds} onInput=${(e) => set('clip_seconds', e.target.value)} /><//>
      <${Field} label="每天发布时间"><${TagInput} value=${v.publish_slots} onChange=${(x) => set('publish_slots', x)} placeholder="HH:MM 回车" /><//>
      <${Field} label="Shorts 模板（竖屏）" hint=${portrait.length ? '只会从画面比例和模板一致的视频里截取' : '还没有竖屏模板：在素材库点横屏视频的“做模板”→“新建 Shorts 竖屏模板”'}>
        <select value=${v.template_id || ''} onChange=${(e) => set('template_id', e.target.value)}>
          <option value="">— 选择模板 —</option>
          ${[...portrait, ...data.templates.filter((t) => !(t.height > t.width))].map((t) => html`<option value=${t.id}>${t.name}${t.width ? `（${t.width}×${t.height}）` : ''}</option>`)}</select><//>
      <${Field} label="发布到频道"><select value=${v.channel_id || ''} onChange=${(e) => set('channel_id', e.target.value)}>
        <option value="">和本地视频相同</option>
        ${data.channels.map((c) => html`<option value=${c.id}>${c.title || '频道 #' + c.id}</option>`)}</select><//>
      <${Field} label="去人声" hint=${v.remove_speech ? '只截没人讲话的片段' : '任意片段都可以截'}>
        <${Switch} checked=${v.remove_speech} onChange=${(x) => set('remove_speech', x)} label=${v.remove_speech ? '只用无人声片段' : '保留讲话'} /><//>
    </div>
    <div class="row"><span class="spacer" style="flex:1"></span><${Btn} kind="primary" disabled=${v.enabled && !v.template_id} onClick=${save}>保存<//></div>
    ${data.library_shorts_jobs.length > 0 && html`<h3>最近的 Shorts</h3><table class="table small"><tbody>
      ${data.library_shorts_jobs.map((j) => html`<tr><td><a href=${'#/jobs/' + j.id}>#${j.id}</a></td><td><${Badge} s=${jobState(j)} /></td>
        <td style="max-width:360px">${j.title || (j.error_message ? html`<span class="err-text">${j.error_message.slice(0, 80)}</span>` : '—')}</td>
        <td class="muted">${j.publish_at ? fmtTime(j.publish_at) : fmtAgo(j.updated_at)}</td></tr>`)}</tbody></table>`}
  </div>`;
}

// ----------------------------------------------------------------- defaults ---
function SettingsCard({ data, onSaved }) {
  const [v, setV] = useState(data.settings);
  const [dirty, setDirty] = useState(false);
  // the page refreshes every 15 s: never overwrite what is being edited
  useEffect(() => { if (!dirty) setV(data.settings); }, [data.settings]);
  const set = (k, x) => { setV({ ...v, [k]: x }); setDirty(true); };
  const save = async () => {
    const r = await put('/uploads/settings', {
      content_tags_ja: v.content_tags_ja, content_tags_en: v.content_tags_en, description: v.description,
      min_total_seconds: +v.min_total_seconds || 30, delete_after_publish: !!v.delete_after_publish,
      template_id: v.template_id ? +v.template_id : null,
      per_day: +v.per_day || 1, privacy: v.privacy, remove_speech: !!v.remove_speech, auto_publish: !!v.auto_publish,
      auto_trim: !!v.auto_trim, trim_seconds: Math.max(0, +v.trim_seconds || 0),
      publish_slots: (v.publish_slots || []).filter((x) => HHMM.test(x)).length ? v.publish_slots.filter((x) => HHMM.test(x)) : ['20:00'],
    });
    setDirty(false); onSaved(r); toast('已保存', 'ok');
  };
  return html`<div class="card"><h2>素材库设置 ${dirty && html`<span class="badge b-warn">未保存</span>`}</h2>
    <div class="notice ${v.auto_publish ? 'ok' : 'info'}" style="display:flex;gap:12px;align-items:center">
      <${Switch} checked=${v.auto_publish} onChange=${(x) => set('auto_publish', x)} label="自动发布素材库" />
      <span class="small">${v.auto_publish ? `每天自动把 ${v.per_day} 个还没发布的视频（按上传先后）加入发布队列，用下面的默认设置发布；手动点“发布所选”的视频不占这个名额。` :'关闭时，素材库里的视频只有点“发布所选”才会发布。'}${v.auto_publish && !data.auto_run ? ' 需要仪表盘的“自动运行”已打开。' : ''}</span></div>
    <${Field} label="默认模板" hint=${data.templates.length ? '没有单独设置模板的视频，发布时用这个模板（也可以在“模板编辑器”列表里设置）' : '还没有模板：在素材库点“做模板”新建一个'}>
      <select value=${v.template_id || ''} onChange=${(e) => set('template_id', e.target.value)} style="max-width:320px">
        <option value="">— 不设置 —</option>
        ${data.templates.map((x) => html`<option value=${x.id}>${x.name}${x.width ? `（${x.width}×${x.height}）` : ''}</option>`)}</select><//>
    <div class="fields-3">
      <${Field} label="每天发布几条" hint="自动发布的本地视频每天最多上传这么多条，其余顺延到第二天；手动点“发布所选”的不算在内">
        <input type="number" min="1" max="20" value=${v.per_day} onInput=${(e) => set('per_day', e.target.value)} /><//>
      <${Field} label="每天发布时间" hint="定时公开时按这些时间点排期"><${TagInput} value=${v.publish_slots} onChange=${(x) => set('publish_slots', x)} placeholder="HH:MM 回车" /><//>
      <${Field} label="发布方式"><select value=${v.privacy} onChange=${(e) => set('privacy', e.target.value)}>
        ${Object.entries(PRIVACY).map(([k, l]) => html`<option value=${k}>${l}</option>`)}</select><//>
      <${Field} label="默认去片头" hint=${v.auto_trim ? `所有本地视频默认去掉开头 ${v.trim_seconds || 0} 秒再发布（单个视频在素材库里设置过“去片头”的以它为准）` : '关闭：只有在素材库里单独设置过“去片头”的视频才去'}>
        <div class="row" style="gap:10px;align-items:center"><${Switch} checked=${v.auto_trim} onChange=${(x) => set('auto_trim', x)} label="开启" />
          <input type="number" min="0" max="600" step="0.5" value=${v.trim_seconds} onInput=${(e) => set('trim_seconds', e.target.value)} style="width:90px" disabled=${!v.auto_trim} /> 秒</div><//>
      <${Field} label="去人声剪辑" hint=${v.remove_speech ? '发布时先检测讲话，只保留没人讲话的部分' : '保留讲话，整段发布'}>
        <${Switch} checked=${v.remove_speech} onChange=${(x) => set('remove_speech', x)} label=${v.remove_speech ? '剪掉讲话的部分' : '保留讲话'} /><//>
    </div>
    <div class="fields-2">
      <${Field} label="内容标签（日文，AI 标题用）"><${TagInput} value=${v.content_tags_ja} onChange=${(x) => set('content_tags_ja', x)} /><//>
      <${Field} label="内容标签（英文）"><${TagInput} value=${v.content_tags_en} onChange=${(x) => set('content_tags_en', x)} /><//>
    </div>
    <${Field} label="内容简介（AI 标题用）"><textarea value=${v.description} onInput=${(e) => set('description', e.target.value)} /><//>
    <div class="fields-2">
      <${Field} label="去人声后最短（秒）" hint="剩下的内容比这短就不发布，进入异常中心">
        <input type="number" min="1" value=${v.min_total_seconds} onInput=${(e) => set('min_total_seconds', e.target.value)} /><//>
      <${Field} label="发布成功后" hint="已公开或已上传为私享后，删除素材库里的原视频和合成文件，节省磁盘">
        <${Switch} checked=${v.delete_after_publish} onChange=${(x) => set('delete_after_publish', x)} label="自动删除本地视频" /><//>
    </div>
    <div class="row"><span class="spacer" style="flex:1"></span><${Btn} kind="primary" onClick=${save}>保存<//></div>
    <p class="muted small">这里是发布时的默认值；每次“发布所选”时还可以单独修改（勾选“记住这些选项”会更新这里）。</p>
  </div>`;
}

export function Uploads() {
  const ov = useApi('/uploads');
  useInterval(() => ov.reload(), 15000);
  if (!ov.data) return html`<div class="muted">加载中…</div>`;
  const d = ov.data;
  return html`
    <div class="topbar"><h1>本地上传</h1><span class="spacer"></span>
      <a class="btn ghost sm" href="/static/docs/guide.html#uploads" target="_blank" rel="noopener">使用说明 ↗</a></div>
    ${!d.channels.length && html`<div class="notice warn">还没有授权 YouTube 频道。可以先上传视频进素材库；发布前请到 <a href="#/channels">频道</a> 页面授权。</div>`}
    <${UploadQueue} onUploaded=${() => ov.reload()} />
    <${Downloads} data=${d} setData=${(x) => ov.setData(x)} reload=${() => ov.reload()} />
    <${Library} data=${d} reload=${() => ov.reload()} setData=${(x) => ov.setData(x)} />
    <${ShortsCard} data=${d} onSaved=${(r) => ov.setData(r)} />
    <${SettingsCard} data=${d} onSaved=${(r) => ov.setData(r)} />`;
}
