import { html, useState, useEffect, put, del, Btn, Badge, jobState, Field, Switch, TagInput, useApi, useInterval, fmtTime, fmtAgo, fmtBytes, toast, toastErr, uploadWithProgress } from '../lib.js';

const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;

function SettingsCard({ data, onSaved }) {
  const [v, setV] = useState(data.settings);
  const [dirty, setDirty] = useState(false);
  // the page refreshes every 15 s: never overwrite what is being edited
  useEffect(() => { if (!dirty) setV(data.settings); }, [data.settings]);
  const set = (k, x) => { setV({ ...v, [k]: x }); setDirty(true); };
  const save = async () => {
    const bad = (v.publish_slots || []).filter((x) => !HHMM.test(x));
    if (bad.length) { toastErr(`发布时间格式应为 HH:MM：${bad.join('、')}`); return; }
    const r = await put('/uploads/settings', {
      channel_id: v.channel_id ? +v.channel_id : null, template_id: v.template_id ? +v.template_id : null,
      use_template: !!v.use_template, remove_speech: !!v.remove_speech, title_mode: v.title_mode,
      content_tags_ja: v.content_tags_ja, content_tags_en: v.content_tags_en, description: v.description,
      per_day: +v.per_day || 1, publish_slots: v.publish_slots, min_total_seconds: +v.min_total_seconds || 30,
    });
    setDirty(false); onSaved(r); toast('已保存', 'ok');
  };
  const autoName = data.channel_auto && (data.channels.find((c) => c.id === data.effective_channel_id) || {}).title;
  return html`<div class="card"><h2>发布设置 ${dirty && html`<span class="badge b-warn">未保存</span>`}</h2>
    <div class="fields-3">
      <${Field} label="发布到频道" hint=${autoName ? `未选择时自动使用唯一的已授权频道：${autoName}` : ''}><select value=${v.channel_id || ''} onChange=${(e) => set('channel_id', e.target.value)}>
        <option value="">${autoName ? `自动（${autoName}）` : '— 请选择 —'}</option>
        ${data.channels.map((c) => html`<option value=${c.id}>${c.title || '频道 #' + c.id}${c.enabled ? '' : '（已停用）'}${c.auth_status === 'ok' ? '' : '（未授权）'}</option>`)}</select><//>
      <${Field} label="默认模板" hint=${data.templates.length ? '上传时打开“使用模板”才会套用' : '还没有模板，可以先不用模板（按原画面发布）'}><select value=${v.template_id || ''} onChange=${(e) => set('template_id', e.target.value)}>
        <option value="">— 不设置 —</option>
        ${data.templates.map((t) => html`<option value=${t.id}>${t.name}${t.width ? `（${t.width}×${t.height}）` : ''}</option>`)}</select><//>
      <${Field} label="标题"><select value=${v.title_mode} onChange=${(e) => set('title_mode', e.target.value)}>
        <option value="ai">AI 生成（和直播视频一样）</option><option value="filename">使用文件名</option></select><//>
      <${Field} label="每天发布几个" hint="每天最多上传这么多个本地视频">
        <input type="number" min="1" max="20" value=${v.per_day} onInput=${(e) => set('per_day', e.target.value)} /><//>
      <${Field} label="每天发布时间" hint="例如 12:00、20:00；按顺序排到这些时间点"><${TagInput} value=${v.publish_slots} onChange=${(x) => set('publish_slots', x)} placeholder="HH:MM 回车" /><//>
      <${Field} label="去人声后最短（秒）" hint="剩下的内容比这短就不发布，进入异常中心">
        <input type="number" min="1" value=${v.min_total_seconds} onInput=${(e) => set('min_total_seconds', e.target.value)} /><//>
    </div>
    <div class="fields-2">
      <${Field} label="内容标签（日文，AI 标题用）"><${TagInput} value=${v.content_tags_ja} onChange=${(x) => set('content_tags_ja', x)} /><//>
      <${Field} label="内容标签（英文）"><${TagInput} value=${v.content_tags_en} onChange=${(x) => set('content_tags_en', x)} /><//>
    </div>
    <${Field} label="内容简介（AI 标题用）"><textarea value=${v.description} onInput=${(e) => set('description', e.target.value)} /><//>
    <div class="row"><${Switch} checked=${v.use_template && data.templates.length > 0} disabled=${!data.templates.length} onChange=${(x) => set('use_template', x)} label="上传时默认使用模板" />
      <${Switch} checked=${v.remove_speech} onChange=${(x) => set('remove_speech', x)} label="上传时默认去人声剪辑" />
      <span class="spacer" style="flex:1"></span><${Btn} kind="primary" onClick=${save}>保存<//></div>
    <p class="muted small">发布方式（公开 / 定时 / 私享）跟随频道设置；“公开”会按上面的时间点定时公开。需要在仪表盘打开“自动公开/定时公开”。</p>
  </div>`;
}

function UploadCard({ data, onDone }) {
  const s = data.settings;
  const hasTpl = data.templates.length > 0;
  const [files, setFiles] = useState([]);
  const [useTpl, setUseTpl] = useState(!!s.use_template && hasTpl);
  const [tpl, setTpl] = useState(s.template_id || (data.templates.length === 1 ? data.templates[0].id : ''));
  const [rmSpeech, setRmSpeech] = useState(!!s.remove_speech);
  const [busy, setBusy] = useState(false);
  const [drag, setDrag] = useState(false);
  const add = (list) => setFiles((f) => [...f, ...[...list].map((file) => ({ file, progress: 0, state: 'wait', msg: '' }))]);
  const upd = (i, x) => setFiles((f) => f.map((y, j) => (j === i ? { ...y, ...x } : y)));
  const pickChannel = async (id) => { onDone(await put('/uploads/settings', { channel_id: id ? +id : null })); toast('已保存发布频道', 'ok'); };
  const start = async () => {
    setBusy(true);
    let ok = 0;
    for (let i = 0; i < files.length; i++) {
      if (files[i].state === 'done') continue;
      const fd = new FormData();
      fd.append('file', files[i].file);
      fd.append('use_template', useTpl ? 'true' : 'false');
      fd.append('remove_speech', rmSpeech ? 'true' : 'false');
      if (useTpl) fd.append('template_id', String(tpl));
      upd(i, { state: 'up', msg: '' });
      try {
        const r = await uploadWithProgress('/uploads', fd, (p) => upd(i, { progress: p }));
        upd(i, { state: 'done', progress: 1, msg: `任务 #${r.job_id} · ${Math.round(r.duration_s / 60 * 10) / 10} 分钟 · ${r.width}×${r.height}` });
        ok++;
      } catch (e) { upd(i, { state: 'err', msg: e.message }); }
    }
    setBusy(false);
    if (ok) { toast(`已上传 ${ok} 个视频`, 'ok'); onDone(); }
  };
  const channelId = data.effective_channel_id;
  const pending = files.filter((f) => f.state !== 'done').length;
  // why the start button is disabled, in words
  const blocker = !channelId ? '请先选择发布频道' : useTpl && !tpl ? '请选择模板，或关闭“使用模板”' : !pending ? '请先添加视频' : '';
  return html`<div class="card"><h2>上传视频</h2>
    <div class="row" style="gap:18px;flex-wrap:wrap;align-items:center">
      <label class="row" style="gap:8px">发布到
        <select value=${s.channel_id || ''} onChange=${(e) => pickChannel(e.target.value)} style="max-width:260px">
          <option value="">${data.channel_auto ? `自动（${(data.channels.find((c) => c.id === channelId) || {}).title || ''}）` : '— 选择频道 —'}</option>
          ${data.channels.map((c) => html`<option value=${c.id}>${c.title || '频道 #' + c.id}${c.auth_status === 'ok' ? '' : '（未授权）'}</option>`)}</select></label>
      <${Switch} checked=${useTpl} disabled=${!hasTpl} onChange=${setUseTpl} label="使用模板" />
      ${useTpl && html`<select value=${tpl} onChange=${(e) => setTpl(e.target.value)} style="max-width:260px">
        <option value="">— 选择模板 —</option>${data.templates.map((t) => html`<option value=${t.id}>${t.name}</option>`)}</select>`}
      <${Switch} checked=${rmSpeech} onChange=${setRmSpeech} label="去人声剪辑（剪掉讲话的部分）" />
    </div>
    ${!data.channels.length && html`<div class="notice warn" style="margin-top:10px">还没有授权 YouTube 频道，请先到 <a href="#/channels">频道</a> 页面授权。</div>`}
    ${channelId && (!data.auto_publication || data.channel_mode === 'private') && html`<div class="notice warn" style="margin-top:10px">${!data.auto_publication ? html`仪表盘的“自动公开/定时公开”还没打开：视频会上传到 YouTube 但保持<b>私享</b>。要按时间公开，请到 <a href="#/dashboard">仪表盘</a> 打开它。` : html`频道的发布方式是“私享”：视频会上传但不公开。要按时间公开，请到 <a href="#/channels">频道</a> 把发布方式改成“公开”或“定时”。`}</div>`}
    ${s.title_mode === 'ai' && !data.ai_ready && html`<p class="muted small">AI 还没配置，标题会用本地模板生成（带内容标签和编号）；想直接用文件名做标题，可在下方“发布设置 → 标题”里改成“使用文件名”。</p>`}
    ${!hasTpl && html`<p class="muted small">还没有模板，视频会按原画面发布；需要背景、贴纸、片尾时先到 <a href="#/templates">模板编辑器</a> 创建模板。</p>`}
    <p class="muted small">不使用模板：按原画面发布。去人声剪辑：先检测讲话，只保留没人讲话的部分拼接成片。每个文件生成一个视频，按“发布设置”里的时间每天发布。</p>
    <label class=${'dropzone' + (drag ? ' on' : '')} onDragOver=${(e) => { e.preventDefault(); setDrag(true); }}
      onDragLeave=${() => setDrag(false)} onDrop=${(e) => { e.preventDefault(); setDrag(false); add(e.dataTransfer.files); }}>
      <input type="file" multiple accept="video/*,.ts,.flv,.mkv" hidden onChange=${(e) => { add(e.target.files); e.target.value = ''; }} />
      点击选择或把视频拖到这里（可多选：mp4 / mkv / mov / ts / flv / webm）
    </label>
    ${files.length > 0 && html`<table class="table" style="margin-top:10px"><tbody>
      ${files.map((f, i) => html`<tr key=${i}>
        <td style="max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${f.file.name}</td>
        <td class="muted small">${fmtBytes(f.file.size)}</td>
        <td style="width:220px"><div class=${'bar' + (f.state === 'err' ? ' err' : '')} style="margin-top:4px"><i style=${`width:${Math.round(f.progress * 100)}%`}></i></div></td>
        <td class="small">${f.state === 'wait' ? '待上传' : f.state === 'up' ? `${Math.round(f.progress * 100)}%${f.progress >= 1 ? ' · 服务器检查中…' : ''}` : f.state === 'done' ? html`<span class="badge b-ok">已加入</span> ${f.msg}` : html`<span class="badge b-err">失败</span> ${f.msg}`}</td>
        <td>${!busy && f.state !== 'done' && html`<button class="btn ghost sm" onClick=${() => setFiles(files.filter((_, j) => j !== i))}>移除</button>`}</td>
      </tr>`)}</tbody></table>`}
    <div class="row" style="margin-top:10px">${!busy && blocker && html`<span class="small err-text">${blocker}</span>`}<span class="spacer" style="flex:1"></span>
      ${!busy && files.some((f) => f.state === 'done') && html`<${Btn} onClick=${() => setFiles(files.filter((f) => f.state !== 'done'))}>清除已完成<//>`}
      <${Btn} kind="primary" disabled=${busy || !!blocker} onClick=${start}>${busy ? '上传中…（请不要关闭页面）' : `开始上传${pending ? `（${pending} 个）` : ''}`}<//></div>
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
    <${UploadCard} data=${d} onDone=${() => ov.reload()} />
    <${SettingsCard} data=${d} onSaved=${(r) => ov.setData(r)} />
    <div class="card"><h2>上传任务 <span class="muted small">（最近 200 个）</span></h2>
      ${d.items.length === 0 ? html`<div class="empty">还没有上传的视频</div>` : html`<table class="table"><thead><tr>
        <th>#</th><th>文件</th><th>状态</th><th>处理</th><th>标题</th><th>发布时间</th><th>更新</th><th></th></tr></thead><tbody>
        ${d.items.map((j) => html`<tr key=${j.id}>
          <td><a href=${'#/jobs/' + j.id}>${j.id}</a></td>
          <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title=${j.filename}>${j.filename}</td>
          <td><${Badge} s=${jobState(j)} />${j.error_message && html`<div class="small err-text" title=${j.error_message}>${j.error_message.slice(0, 60)}</div>`}</td>
          <td class="small">${j.use_template ? '模板' : '原画面'}${j.remove_speech ? ' · 去人声' : ''}</td>
          <td class="small" style="max-width:260px">${j.title || '—'}</td>
          <td class="small">${j.publish_at ? fmtTime(j.publish_at) : (j.next_run_at && j.stage === 'UPLOADING' ? '排队：' + fmtTime(j.next_run_at) : '—')}</td>
          <td class="small muted">${fmtAgo(j.updated_at)}</td>
          <td>${!j.video_id && !['CANCELED'].includes(j.status) && !['PUBLISHED', 'SCHEDULED', 'READY_PRIVATE', 'PROCESSING'].includes(j.stage) && html`
            <${Btn} sm kind="ghost" onClick=${async () => { if (!confirm(`删除「${j.filename}」？视频文件会一起删除。`)) return; await del('/uploads/' + j.id); ov.reload(); }}>删除<//>`}</td>
        </tr>`)}</tbody></table>`}
    </div>`;
}
