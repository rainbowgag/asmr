import { html, useState, useEffect, api, get, post, put, del, Btn, Badge, Field, Modal, TagInput, Switch, useApi, fmtAgo, fmtTime, fmtMin, toast, toastErr, go } from '../lib.js';
const isPortrait = (t) => (t.spec?.canvas?.height || 0) > (t.spec?.canvas?.width || 0);

// Built-in resolver, link format and cookie advice per platform
const PLATFORMS = {
  douyin: { label: '抖音', adapter: 'douyin_web', placeholder: 'https://live.douyin.com/房间号', cookie: 'ttwid=...; sessionid=...',
    link: '支持 live.douyin.com/数字、v.douyin.com 分享链接（可直接粘贴整段分享文字）',
    hint: '一般留空：公开直播间会自动用匿名身份录制' },
  bilibili: { label: '哔哩哔哩', adapter: 'bilibili_web', placeholder: 'https://live.bilibili.com/房间号', cookie: 'SESSDATA=...',
    link: '支持 live.bilibili.com/数字、b23.tv 分享链接',
    hint: '留空也能录，但 B 站只给未登录用户 720P（超清）。要录原画，请填写已登录 B 站账号的 Cookie（包含 SESSDATA）；失效后自动改回匿名录制' },
  huya: { label: '虎牙', adapter: 'huya_web', placeholder: 'https://www.huya.com/房间号', cookie: '（虎牙一般不需要）',
    link: '支持 www.huya.com/数字、hy.fan 分享链接，或主播的个性网址', hint: '留空即可，匿名就能录原画' },
};
const platformOf = (v) => (PLATFORMS[v.platform] ? v.platform : 'douyin');

function SourceForm({ value, onChange, templates, channels }) {
  const v = value; const set = (k, x) => onChange({ ...v, [k]: x });
  return html`
    <div class="fields-2">
      <${Field} label="显示名称"><input value=${v.display_name} onInput=${(e) => set('display_name', e.target.value)} /><//>
      <${Field} label="备注"><input value=${v.note} onInput=${(e) => set('note', e.target.value)} /><//>
    </div>
    <${Field} label="真实内容标签（日文）" hint="只填写直播里真实出现的触发音，AI 标题只会使用这些标签，例如：タッピング、耳かき、咀嚼音"><${TagInput} value=${v.content_tags_ja} onChange=${(x) => set('content_tags_ja', x)} /><//>
    <${Field} label="真实内容标签（英文辅助）" hint="例如 tapping, ear cleaning"><${TagInput} value=${v.content_tags_en} onChange=${(x) => set('content_tags_en', x)} /><//>
    <${Field} label="内容简介（供 AI 参考）"><textarea value=${v.description} onInput=${(e) => set('description', e.target.value)} /><//>
    <div class="fields-2">
      <${Field} label="长视频模板（横屏）"><select value=${v.template_id ?? ''} onChange=${(e) => set('template_id', e.target.value ? +e.target.value : null)}>
        <option value="">（未绑定）</option>${templates.filter((t) => !isPortrait(t)).map((t) => html`<option value=${t.id}>${t.name}</option>`)}</select><//>
      <${Field} label="Shorts 模板（竖屏）" hint="不选就不做 Shorts"><select value=${v.short_template_id ?? ''} onChange=${(e) => set('short_template_id', e.target.value ? +e.target.value : null)}>
        <option value="">（不做 Shorts）</option>${templates.filter(isPortrait).map((t) => html`<option value=${t.id}>${t.name}</option>`)}</select><//>
      <${Field} label="发布频道"><select value=${v.channel_id ?? ''} onChange=${(e) => set('channel_id', e.target.value ? +e.target.value : null)}>
        <option value="">（未绑定）</option>${channels.map((c) => html`<option value=${c.id}>${c.title || c.yt_channel_id}</option>`)}</select><//>
    </div>
    <${Field} label="界面标签" hint="仅用于分类显示"><${TagInput} value=${v.tags} onChange=${(x) => set('tags', x)} /><//>
    <div class="fields-3">
      <${Field} label="监测间隔（秒）"><input type="number" min="30" value=${v.check_interval_s} onInput=${(e) => set('check_interval_s', +e.target.value)} /><//>
      <${Field} label="去人声" hint=${v.remove_speech === false ? '关闭：成片保留讲话，按整段素材选取，不做讲话抽检' : '开启：只用没人讲话的片段，成片抽检残余讲话'}>
        <${Switch} checked=${v.remove_speech !== false} onChange=${(x) => set('remove_speech', x)} label=${v.remove_speech === false ? '保留讲话' : '剪掉讲话的部分'} /><//>
      <${Field} label="讲话阈值" hint="耳语较多可适当调低；需用样片校准"><input type="number" step="0.05" min="0.05" max="0.95" value=${v.vad_threshold} onInput=${(e) => set('vad_threshold', +e.target.value)} /><//>
      <${Field} label="成片残余讲话上限" hint="抽检超过此比例则重新选段"><input type="number" step="0.005" min="0" max="0.5" value=${v.qc_speech_ratio} onInput=${(e) => set('qc_speech_ratio', +e.target.value)} /><//>
    </div>
    ${platformOf(v) === 'douyin' && html`<${Field} inline><${Switch} checked=${v.use_account} onChange=${(x) => set('use_account', x)} label="使用共享的抖音登录录制（失效时自动改用匿名）" /><//>`}
    <details><summary class="muted small" style="cursor:pointer">录制适配器（高级）</summary>
      <div class="fields-2" style="margin-top:10px">
        <${Field} label="适配器" hint="直播平台接口变化时，可改为外部脚本（放在服务器插件目录）"><select value=${v.adapter} onChange=${(e) => set('adapter', e.target.value)}>
          <option value=${PLATFORMS[platformOf(v)].adapter}>内置${PLATFORMS[platformOf(v)].label}网页解析</option><option value="command">外部脚本</option></select><//>
        <${Field} label="适配器参数（JSON）" hint='例如 {"script":"douyin.py","interpreter":"python3"}'>
          <textarea class="code" style="min-height:60px" value=${JSON.stringify(v.adapter_config || {})}
            onChange=${(e) => { try { set('adapter_config', JSON.parse(e.target.value || '{}')); } catch { toast('JSON 格式不正确', 'err'); } }} /><//>
      </div>
    </details>`;
}

const EMPTY = { url: '', room_id: '', display_name: '', note: '', tags: [], content_tags_ja: [], content_tags_en: [],
  description: '', platform: 'douyin', adapter: 'douyin_web', adapter_config: {}, template_id: null, channel_id: null, check_interval_s: 60,
  vad_threshold: 0.5, qc_speech_ratio: 0.02, use_account: true, remove_speech: true };

function AddSource({ onClose, onSaved, templates, channels }) {
  const [v, setV] = useState({ ...EMPTY });
  const [cookie, setCookie] = useState('');
  const [res, setRes] = useState(null);
  const pf = PLATFORMS[platformOf(v)];
  const setPlatform = (p) => {
    setRes(null);
    setV({ ...v, platform: p, adapter: v.adapter === 'command' ? 'command' : PLATFORMS[p].adapter, room_id: '' });
  };
  const resolve = async () => {
    const r = await post('/sources/resolve', { url: v.url, adapter: v.adapter, adapter_config: v.adapter_config, cookie: cookie || null });
    setRes(r);
    if (r.existing_source_id) toast('该直播间已在列表中', 'err');
    setV({ ...v, platform: r.platform, adapter: r.adapter, room_id: r.room_id, display_name: v.display_name || r.display_name, url: r.url || v.url });
  };
  const pick = (c) => { setV({ ...v, room_id: c.room_id, display_name: c.display_name }); setRes({ ...res, candidates: [], room_id: c.room_id }); };
  const save = async () => {
    const s = await post('/sources', v);
    if (cookie) await put(`/sources/${s.id}/cookie`, { cookie });
    toast('已添加', 'ok'); onSaved(s);
  };
  return html`<${Modal} wide title="添加直播源" onClose=${onClose} footer=${html`<${Btn} onClick=${onClose}>取消<//><${Btn} kind="primary" disabled=${!v.room_id || (res && res.candidates && res.candidates.length > 1)} onClick=${save}>保存<//>`}>
    <${Field} label="直播链接或房间号" hint=${pf.link + '。粘贴链接会自动识别平台；只填房间号时请先选对平台'}>
      <div class="row"><select style="width:auto" value=${platformOf(v)} onChange=${(e) => setPlatform(e.target.value)}>
        ${Object.entries(PLATFORMS).map(([k, p]) => html`<option value=${k}>${p.label}</option>`)}</select>
      <input style="flex:1" value=${v.url} onInput=${(e) => { setRes(null); setV({ ...v, url: e.target.value, room_id: '' }); }} placeholder=${pf.placeholder} />
      <${Btn} onClick=${resolve} disabled=${!v.url}>解析<//></div><//>
    <${Field} label="直播源专用 Cookie（一般留空）" hint=${pf.hint}>
      <textarea class="code" style="min-height:60px" value=${cookie} onInput=${(e) => setCookie(e.target.value)} placeholder=${pf.cookie} /><//>
    ${res && html`<div class="notice ${res.room_id ? 'ok' : 'warn'}">
      ${res.room_id ? html`${res.platform_label} · 房间号 <b>${res.room_id}</b> · 主播 <b>${res.display_name || '—'}</b> · ${res.status?.is_live ? '直播中：' + (res.status.title || '') : '当前未开播'}` : '未能确定房间号'}
      ${res.candidates && res.candidates.length > 1 && html`<div style="margin-top:8px">找到多个候选，请选择：${res.candidates.map((c) => html` <${Btn} sm onClick=${() => pick(c)}>${c.display_name} (${c.room_id})<//>`)}</div>`}
    </div>`}
    <hr/>
    <${SourceForm} value=${v} onChange=${setV} templates=${templates} channels=${channels} />
  <//>`;
}

const MODE = { account: ['b-ok', '抖音登录'], anonymous: ['b-warn', '匿名'], source: ['b-info', '专用 Cookie'] };
function modeBadge(s) {
  const m = MODE[s.cookie_mode];
  return m ? html`<span class=${'badge ' + m[0]}>${m[1]}</span>` : html`<span class="muted small">未检测</span>`;
}

export function Sources() {
  const { data, reload } = useApi('/sources');
  const tpls = useApi('/templates'); const chs = useApi('/channels');
  const [adding, setAdding] = useState(false);
  const toggle = async (s) => { await post(`/sources/${s.id}/${s.enabled ? 'disable' : 'enable'}`); reload(); };
  const remove = async (s) => {
    if (!confirm(`确定删除直播源「${s.display_name || s.room_id}」？\n它的录像文件会一起删除（已上传的视频和历史记录保留），此操作不能撤销。`)) return;
    try { const r = await del(`/sources/${s.id}`); toast(r.message || '已删除', 'ok'); reload(); } catch (e) { toastErr(e); }
  };
  return html`
    <div class="topbar"><h1>直播源</h1><span class="spacer"></span><${Btn} kind="primary" onClick=${() => setAdding(true)}>+ 添加直播源<//></div>
    <div class="card">${!data ? '加载中…' : data.items.length === 0 ? html`<div class="empty">还没有直播源。点击右上角“添加直播源”。</div>` : html`
      <div class="table-wrap"><table class="table"><thead><tr><th>名称</th><th>状态</th><th>录制身份</th><th>模板 / 频道</th><th>最近检查</th><th>启用</th><th></th></tr></thead><tbody>
      ${data.items.map((s) => html`<tr class="click" onClick=${() => go('sources/' + s.id)}>
        <td><b>${s.display_name || s.room_id}</b><div class="muted small">${PLATFORMS[platformOf(s)].label} · 房间 ${s.room_id} ${s.live_info?.title ? '· ' + s.live_info.title : ''}</div></td>
        <td><${Badge} s=${s.enabled ? s.state : 'PAUSED'} /></td>
        <td>${modeBadge(s)}</td>
        <td class="small">${tpls.data?.items.find((t) => t.id === s.template_id)?.name || html`<span class="muted">未绑定模板</span>`}<br/>
          ${chs.data?.items.find((c) => c.id === s.channel_id)?.title || html`<span class="muted">未绑定频道</span>`}</td>
        <td class="muted small">${fmtAgo(s.last_check_at)}${s.last_error && html`<div style="color:var(--err)">${s.last_error.slice(0, 50)}</div>`}</td>
        <td onClick=${(e) => e.stopPropagation()}><${Switch} checked=${s.enabled} onChange=${() => toggle(s)} /></td>
        <td onClick=${(e) => e.stopPropagation()}><${Btn} kind="danger" sm onClick=${() => remove(s)}>删除<//></td>
      </tr>`)}</tbody></table></div>`}
    </div>
    ${adding && tpls.data && chs.data && html`<${AddSource} templates=${tpls.data.items} channels=${chs.data.items}
      onClose=${() => setAdding(false)} onSaved=${(s) => { setAdding(false); go('sources/' + s.id); }} />`}`;
}

export function SourceDetail({ id }) {
  const src = useApi(`/sources/${id}`);
  const tpls = useApi('/templates'); const chs = useApi('/channels');
  const mat = useApi(`/sources/${id}/material`);
  const sess = useApi(`/sources/${id}/sessions`);
  const [v, setV] = useState(null);
  const [cookie, setCookie] = useState('');
  const [probe, setProbe] = useState(null);
  const [rec, setRec] = useState(null);
  useEffect(() => { if (src.data) setV({ ...src.data }); }, [src.data]);
  if (!v || !tpls.data || !chs.data) return html`<div class="muted">加载中…</div>`;
  const s = src.data;
  const pf = PLATFORMS[platformOf(s)];
  const save = async () => { const r = await put(`/sources/${id}`, v); src.setData(r); toast('已保存', 'ok'); };
  const doProbe = async () => { const r = await post(`/sources/${id}/probe`); setProbe(r); src.reload(); };
  const doRec = async () => { setRec(null); const r = await post(`/sources/${id}/record-test`, { seconds: 20 }); setRec(r); src.reload(); };
  const saveCookie = async () => { const r = await put(`/sources/${id}/cookie`, { cookie }); setCookie(''); src.setData(r); toast('Cookie 已加密保存', 'ok'); };
  const upload = async (e) => {
    const f = e.target.files[0]; if (!f) return;
    const fd = new FormData(); fd.append('file', f); fd.append('title', f.name);
    toast('上传中，请勿关闭页面…');
    try { const r = await api(`/sources/${id}/upload-recording`, { method: 'POST', form: fd }); toast(`已导入 ${Math.round(r.duration_s / 60)} 分钟录像，后台开始检测`, 'ok'); sess.reload(); }
    catch (er) { toastErr(er); }
    e.target.value = '';
  };
  const m = mat.data;
  return html`
    <div class="topbar"><a class="btn ghost sm" href="#/sources">← 返回</a><h1>${s.display_name || s.room_id}</h1>
      <${Badge} s=${s.enabled ? s.state : 'PAUSED'} /><span class="spacer"></span>
      <${Btn} onClick=${async () => { await post(`/sources/${id}/${s.enabled ? 'disable' : 'enable'}`); src.reload(); }}>${s.enabled ? '停用监测' : '启用监测'}<//>
      <${Btn} onClick=${async () => { try { await post('/jobs', { source_id: id }); toast('已创建长视频任务', 'ok'); } catch (e) { toastErr(e); } }}>立即做长视频<//>
      <${Btn} onClick=${async () => { try { await post('/jobs', { source_id: id, kind: 'short' }); toast('已创建 Shorts 任务', 'ok'); } catch (e) { toastErr(e); } }}>立即做一条 Shorts<//>
    </div>
    ${s.last_error && html`<div class="notice err">最近错误：${s.last_error}</div>`}
    <div class="grid g2">
      <div class="card"><h2>录制连接</h2>
        <div class="kv"><div>平台</div><div>${pf.label}</div><div>房间号</div><div class="mono">${s.room_id}</div><div>链接</div><div><a href=${s.url} target="_blank" rel="noopener">${s.url}</a></div>
          <div>录制身份</div><div>${modeBadge(s)} ${platformOf(s) === 'douyin' && html`<a class="small" href="#/douyin">管理抖音登录</a>`}</div>
          ${s.cookie_set && html`<div>专用 Cookie</div><div><${Badge} s=${s.cookie_status} /></div>`}<div>最近开播</div><div>${fmtTime(s.last_live_at)}</div>
          <div>下次检查</div><div>${fmtTime(s.next_check_at)}</div></div>
        <hr/>
        <${Field} label=${s.cookie_set ? '更新专用 Cookie' : '专用 Cookie（可选）'} hint=${pf.hint}>
          <textarea class="code" style="min-height:60px" value=${cookie} onInput=${(e) => setCookie(e.target.value)} placeholder=${pf.cookie} /><//>
        <div class="row">
          <${Btn} kind="primary" disabled=${cookie.length < 10} onClick=${saveCookie}>保存 Cookie<//>
          ${s.cookie_set && html`<${Btn} kind="danger" onClick=${async () => { src.setData(await del(`/sources/${id}/cookie`)); }}>清除<//>`}
          <span class="spacer" style="flex:1"></span>
          <${Btn} onClick=${doProbe}>检测开播状态<//><${Btn} onClick=${doRec}>录制测试（20 秒）<//>
        </div>
        ${probe && html`<div class="notice info" style="margin-top:10px">${probe.status.is_live ? `直播中：${probe.status.title}（${probe.status.anchor}），拉流地址${probe.has_stream ? '可用' : '缺失'}` : '当前未开播（接口可用）'} · 身份：${probe.cookie_mode_label}</div>`}
        ${rec && html`<div class=${'notice ' + (rec.ok ? 'ok' : 'warn')} style="margin-top:10px">录制测试${rec.ok ? '成功' : '异常'}：${rec.duration_s} 秒，${rec.width}×${rec.height}，${rec.video_codec}/${rec.audio_codec}，${rec.audio_channels} 声道，画质 ${rec.quality}，身份 ${rec.cookie_mode_label}
          <video class="player" style="margin-top:8px" controls src=${rec.file}></video></div>`}
      </div>
      <div class="card"><h2>素材积累</h2>
        ${!m ? '加载中…' : html`
          <div class="grid g3">
            <div class="stat"><div class="k">已分析录像</div><div class="v">${fmtMin(m.stats.coverage_us / 1e6)}</div></div>
            <div class="stat"><div class="k">可用无讲话</div><div class="v">${fmtMin(m.stats.usable_ge_min_us / 1e6)}</div><div class="s">≥ 最短档位</div></div>
            <div class="stat"><div class="k">规划门槛</div><div class="v">${fmtMin(m.buffer_s)}</div><div class="s">目标成片 ${fmtMin(m.target_s)}</div></div>
          </div>
          <div class="bar" style="margin:6px 0 12px"><i style=${`width:${Math.min(100, m.stats.usable_ge_min_us / 1e6 / m.buffer_s * 100)}%`}></i></div>
          <h3>最长的可用片段</h3>
          ${m.longest.length === 0 ? html`<div class="muted small">暂无</div>` : html`<div class="row">${m.longest.slice(0, 16).map((c) => html`<span class="badge plain">${fmtMin(c.length_s)}</span>`)}</div>`}
          <hr/>
          <${Field} label="上传本地录像" hint="测试用或录制故障时的备用入口；支持 mp4/mkv/ts/flv/mov"><input type="file" accept="video/*,.ts,.flv,.mkv" onChange=${upload} /><//>`}
      </div>
    </div>
    <div class="card"><h2>直播源设置<span class="spacer"></span>
      <${Btn} kind="danger" sm onClick=${async () => { if (!confirm('确定删除该直播源？\n它的录像文件会一起删除（已上传的视频和历史记录保留），此操作不能撤销。')) return; try { const r = await del(`/sources/${id}`); toast(r.message || '已删除', 'ok'); go('sources'); } catch (e) { toastErr(e); } }}>删除直播源<//></h2>
      <${SourceForm} value=${v} onChange=${setV} templates=${tpls.data.items} channels=${chs.data.items} />
      <div class="row"><${Btn} kind="primary" onClick=${save}>保存设置<//></div>
    </div>
    <div class="card"><h2>录制会话<span class="spacer"></span><${Btn} sm onClick=${() => { sess.reload(); mat.reload(); }}>刷新<//></h2>
      ${!sess.data ? '加载中…' : sess.data.items.length === 0 ? html`<div class="empty">还没有录像</div>` : sess.data.items.map((x) => html`
        <details style="border-bottom:1px solid var(--line);padding:8px 0">
          <summary style="cursor:pointer"><b>#${x.id}</b> ${x.is_upload ? '本地上传' : '直播'} · ${fmtTime(x.started_at)} · ${x.files.length} 个文件 · 讲话 ${fmtMin(x.speech_s)}
            · <${Badge} s=${x.status === 'active' ? 'RECORDING' : 'OFFLINE'} label=${x.status === 'active' ? '进行中' : '已结束'} /> ${x.title}</summary>
          <table class="table small" style="margin-top:6px"><thead><tr><th>段</th><th>偏移</th><th>时长</th><th>尺寸</th><th>状态</th><th>检测</th><th></th></tr></thead><tbody>
          ${x.files.map((f) => html`<tr><td>${f.run_no}-${f.seq}${f.gap_before ? html` <span class="badge b-warn plain">断流后</span>` : ''}</td><td>${fmtMin(f.offset_s)}</td>
            <td>${fmtMin(f.duration_s)}</td><td>${f.width ? `${f.width}×${f.height}` : '—'}</td><td>${f.status}</td>
            <td>${f.vad_status}${f.error && html`<div class="muted">${f.error.slice(0, 60)}</div>`}</td>
            <td>${f.status !== 'deleted' && html`<a href=${f.url} target="_blank">播放</a>`}</td></tr>`)}
          </tbody></table></details>`)}
    </div>`;
}
