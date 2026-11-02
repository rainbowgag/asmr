import { html, useState, useEffect, get, post, put, Btn, Badge, jobState, Switch, fmtAgo, fmtTime, fmtBytes, toast, toastErr, go } from '../lib.js';

function Checklist({ dash }) {
  const [info, setInfo] = useState(null);
  const load = async () => {
    try {
      const [src, tpl, ch, st, jobs, assets] = await Promise.all([
        get('/sources'), get('/templates'), get('/channels'), get('/settings'), get('/jobs?status=done&size=1'), get('/assets'),
      ]);
      setInfo({ src: src.items, tpl: tpl.items, ch: ch.items, st, jobs, assets: assets.items });
    } catch (e) { /* ignore */ }
  };
  useEffect(() => { load(); }, []);
  if (!info) return null;
  const s = info.st;
  const steps = [
    ['管理员密码', '已在首次启动时设置', true, null],
    ['添加直播链接', '解析抖音直播间，得到稳定房间号', info.src.length > 0, 'sources'],
    ['测试录制', '开播时点击“录制测试”，或上传一段本地录像', info.src.some((x) => !!x.cookie_mode || x.state === 'RECORDING'), 'sources'],
    ['上传背景和贴纸', 'PNG 透明贴纸会保留透明度', info.assets.length > 0, 'templates'],
    ['保存模板', '在模板编辑器里摆放视频和贴纸后保存', info.tpl.some((t) => (t.current_version || 0) >= 2), 'templates'],
    ['绑定频道', 'Google OAuth 授权并确认频道', info.ch.some((c) => c.authorized && c.confirmed), 'channels'],
    ['配置 AI', '文字与图片接口密钥（可指向美国中转）', s.secrets.ai_text_key && (s.secrets.ai_image_key || s.settings.ai_image.adapter === 'qwen_comfy'), 'ai'],
    ['邮件通知', 'SMTP 设置并发送测试邮件', s.settings.mail.enabled && s.settings.mail.recipients.length > 0, 'system/mail'],
    ['端到端试跑', '至少一个任务完成（私享上传即可）', info.jobs.total > 0, 'jobs'],
    ['开启自动运行', '之后无需逐条确认', s.settings.auto_run, null],
  ];
  const done = steps.filter((x) => x[2]).length;
  if (done === steps.length && s.settings.setup_completed) return null;
  return html`<div class="card">
    <h2>首次设置 <span class="badge b-accent plain">${done}/${steps.length}</span><span class="spacer"></span>
      ${done === steps.length && html`<${Btn} sm onClick=${async () => { await post('/system/flags', { setup_completed: true }); load(); }}>隐藏清单<//>`}</h2>
    ${steps.map(([t, d, ok, link], i) => html`<div class=${'check' + (ok ? ' done' : '')}>
      <div class="dot">${ok ? '✓' : i + 1}</div>
      <div><div class="t">${t}</div><div class="d">${d}</div></div>
      ${link && !ok && html`<a class="go btn sm" href=${'#/' + link}>去设置</a>`}
    </div>`)}
  </div>`;
}

function pct(v) { return v == null ? 0 : Math.max(0, Math.min(100, v)); }

function DurationSettings() {
  const [p, setP] = useState(null);
  const [rec, setRec] = useState('');
  const [tgt, setTgt] = useState('');
  const [mode, setMode] = useState('always');
  const [ws, setWs] = useState('20:00');
  const [sf, setSf] = useState('wait');
  const [smin, setSmin] = useState('5');
  useEffect(() => {
    get('/settings').then((s) => {
      const pc = s.settings.pipeline; setP(pc);
      setRec(String(pc.record_max_minutes || 0)); setTgt(String(Math.round(pc.target_seconds / 60 * 10) / 10));
      setMode(pc.record_mode || 'always'); setWs(pc.record_window_start || '20:00');
      setSf(pc.shortfall_policy || 'wait'); setSmin(String(Math.round((pc.short_min_seconds || 1800) / 60)));
    }).catch(() => {});
  }, []);
  if (!p) return null;
  const save = async () => {
    const r = Number(rec), t = Number(tgt);
    if (!(r >= 0) || !(t >= 1)) { toast('请输入有效的分钟数（成片至少 1 分钟）', 'err'); return; }
    const target = Math.round(t * 60);
    if (mode === 'window' && !/^([01]\d|2[0-3]):[0-5]\d$/.test(ws)) { toast('开始时间格式为 HH:MM，例如 20:00', 'err'); return; }
    const sm = Math.max(1, Number(smin) || 5);
    const body = { record_mode: mode, record_window_start: ws, record_max_minutes: r, target_seconds: target,
      shortfall_policy: sf, short_min_seconds: Math.round(sm * 60),
      material_buffer_seconds: Math.max(target, Math.round(target * 1.08)) };
    if (target < 300) body.selection_tiers = [...new Set([Math.min(300, target), Math.min(120, target), Math.min(60, target), 30].filter((x) => x <= target))].sort((a, b) => b - a);
    else body.selection_tiers = [300, 120, 60];
    try { const res = await put('/settings/pipeline', body); setP(res.value); toast('已保存，立即生效', 'ok'); } catch (e) { toastErr(e); }
  };
  const warn = Number(rec) > 0 && Number(rec) < Number(tgt) * 1.1;
  return html`<div class="card"><h2>录制设置</h2>
    <div class="row" style="gap:20px;margin-bottom:12px;flex-wrap:wrap">
      <label class="small" style="display:flex;gap:6px;align-items:center;cursor:pointer">
        <input type="radio" name="recmode" checked=${mode === 'always'} onChange=${() => setMode('always')} />开播就录（每分钟检查一次直播间）</label>
      <label class="small" style="display:flex;gap:6px;align-items:center;cursor:pointer">
        <input type="radio" name="recmode" checked=${mode === 'window'} onChange=${() => setMode('window')} />每天固定时间开始录</label>
      ${mode === 'window' && html`<span class="row small" style="gap:6px;align-items:center">每天
        <input type="time" style="width:110px" value=${ws} onInput=${(e) => setWs(e.target.value)} /> 开始</span>`}
    </div>
    <div class="row" style="gap:24px;align-items:flex-end">
      <label class="field" style="margin:0"><span class="small muted">单场直播最多录制（分钟，0 = 录完整场）</span>
        <input class="num" style="width:140px" type="number" min="0" step="1" value=${rec} onInput=${(e) => setRec(e.target.value)} /></label>
      <label class="field" style="margin:0"><span class="small muted">每条成片时长（分钟）</span>
        <input class="num" style="width:140px" type="number" min="1" step="1" value=${tgt} onInput=${(e) => setTgt(e.target.value)} /></label>
      <label class="field" style="margin:0"><span class="small muted">素材不够一条成片时</span>
        <select value=${sf} onChange=${(e) => setSf(e.target.value)}>
          <option value="wait">等素材够了再做</option><option value="short_after_end">下播后有多少做多少</option></select></label>
      ${sf === 'short_after_end' && html`<label class="field" style="margin:0"><span class="small muted">至少多少分钟才做</span>
        <input class="num" style="width:90px" type="number" min="1" step="1" value=${smin} onInput=${(e) => setSmin(e.target.value)} /></label>`}
      <${Btn} kind="primary" onClick=${save}>保存<//>
    </div>
    <div class="muted small" style="margin-top:8px">${mode === 'window'
        ? `每天 ${ws}（北京时间）起，主播在播或之后开播就开始录；录满下面的时长上限或主播下播为止，过了午夜也不会中断。${ws} 之前开播的不录（当天 0 点重新计算）。`
        : '直播间一开播就自动开始录，下播自动停止。'}
      到达录制上限后本场直播停止录制，下一场开播再录。成片从已录素材中挑选无人讲话的片段凑满所设时长；
      素材达到成片时长的约 1.08 倍时开始制作。测试时可以设成“录 10 分钟、成片 3 分钟”。</div>
    ${warn && html`<div class="notice warn" style="margin-top:8px">录制时长比成片时长多不了多少：如果主播讲话较多，扣掉讲话后的素材可能凑不够一条成片。</div>`}
  </div>`;
}

function ShortsSettings() {
  const [v, setV] = useState(null);
  const [slots, setSlots] = useState('');
  useEffect(() => { get('/settings').then((s) => { setV(s.settings.shorts); setSlots((s.settings.shorts.publish_slots || []).join(', ')); }).catch(() => {}); }, []);
  if (!v) return null;
  const save = async () => {
    const sl = slots.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
    if (sl.some((x) => !/^([01]\d|2[0-3]):[0-5]\d$/.test(x))) { toast('发布时间格式为 HH:MM，多个用逗号分隔', 'err'); return; }
    const body = { enabled: !!v.enabled, per_day: +v.per_day, clip_seconds: +v.clip_seconds, lookback_days: +v.lookback_days, publish_slots: sl };
    try { const r = await put('/settings/shorts', body); setV(r.value); toast('已保存', 'ok'); } catch (e) { toastErr(e); }
  };
  const num = (k, min, max, w = 90) => html`<input class="num" style=${`width:${w}px`} type="number" min=${min} max=${max} value=${v[k]}
    onInput=${(e) => setV({ ...v, [k]: e.target.value })} />`;
  return html`<div class="card"><h2>YouTube Shorts<span class="spacer"></span>
      <${Switch} checked=${!!v.enabled} onChange=${(x) => setV({ ...v, enabled: x })} label="每天自动做 Shorts" /></h2>
    <div class="row" style="gap:20px;align-items:flex-end;flex-wrap:wrap">
      <label class="field" style="margin:0"><span class="small muted">每个直播源每天几条</span>${num('per_day', 0, 6)}</label>
      <label class="field" style="margin:0"><span class="small muted">每条片段秒数（不含片尾）</span>${num('clip_seconds', 5, 60)}</label>
      <label class="field" style="margin:0"><span class="small muted">从最近几天的录像里选</span>${num('lookback_days', 1, 30)}</label>
      <label class="field" style="margin:0"><span class="small muted">发布时间（逗号分隔）</span>
        <input style="width:160px" value=${slots} onInput=${(e) => setSlots(e.target.value)} /></label>
      <${Btn} kind="primary" onClick=${save}>保存<//>
    </div>
    <div class="muted small" style="margin-top:8px">只截取无人说话的片段，做过的片段不会重复使用；竖屏模板里设置的背景音乐和片尾会自动加上，标题自动带 #Shorts，不生成封面。
      需要同时打开上方“自动运行”，并在直播源里选好“Shorts 模板（竖屏）”。发布方式（公开 / 定时 / 私享）跟随频道设置，按这里的时间排期。</div>
  </div>`;
}

function RemoteBrowser() {
  const [open, setOpen] = useState(false);
  const [state, setState] = useState(null);   // null | 'ok' | 'down'
  const [tall, setTall] = useState(false);
  const check = () => fetch('/browser/', { credentials: 'same-origin' })
    .then((r) => setState(r.ok ? 'ok' : 'down')).catch(() => setState('down'));
  const start = () => { setOpen(true); check(); };
  return html`<div class="card"><h2>远程浏览器<span class="spacer"></span>
      ${open && html`<${Btn} sm onClick=${() => setTall(!tall)}>${tall ? '缩小' : '放大'}<//>
        <a class="btn sm" href="/browser/" target="_blank" rel="noopener">新窗口打开 ↗</a>
        <${Btn} sm onClick=${() => setOpen(false)}>关闭<//>`}</h2>
    ${!open ? html`<div class="row" style="align-items:center;gap:12px">
        <${Btn} kind="primary" onClick=${start}>打开远程浏览器<//>
        <span class="muted small">运行在服务器上的 Chromium，默认打开 YouTube Studio。第一次需要在里面登录绑定频道的 Google 账号，之后会保持登录。</span></div>`
      : state === 'down' ? html`<div class="notice warn">远程浏览器还没启动（第一次启动需要几分钟下载）。稍后点
          <${Btn} sm onClick=${check}>重试<//></div>`
      : html`<iframe src="/browser/" title="远程浏览器" allow="clipboard-read; clipboard-write; fullscreen"
          style=${`width:100%;height:${tall ? '88vh' : '62vh'};border:0;border-radius:8px;background:#000`}></iframe>
        <div class="muted small" style="margin-top:6px">在画面里点一下再打字。不用时点“关闭”，可以节省服务器带宽和 CPU。
          登录状态保存在服务器上，只有登录了本面板的人才能打开。</div>`}
  </div>`;
}

export function Dashboard() {
  const [d, setD] = useState(null);
  const [err, setErr] = useState(null);
  useEffect(() => {
    get('/dashboard').then(setD).catch(setErr);
    const es = new EventSource('/api/v1/events');
    es.addEventListener('dashboard', (e) => { try { setD(JSON.parse(e.data)); } catch {} });
    es.onerror = () => {};
    return () => es.close();
  }, []);
  if (err) return html`<div class="notice err">${err.message}</div>`;
  if (!d) return html`<div class="muted">加载中…</div>`;
  const f = d.flags;
  const setFlag = async (k, v) => {
    if (k === 'auto_publication' && v && !confirm('开启后，处理完成的视频将按各频道策略自动公开或定时公开，不再逐条确认。确定开启？')) return;
    try { const r = await post('/system/flags', { [k]: v }); setD({ ...d, flags: r }); toast('已保存', 'ok'); } catch (e) { toastErr(e); }
  };
  const c = d.counts;
  const active = ['WAITING_MATERIAL', 'PLANNED', 'RENDERING', 'QC', 'GENERATING', 'UPLOADING', 'PROCESSING', 'RETRY_WAIT']
    .reduce((a, k) => a + (c[k] || 0), 0);
  const problems = (c.BLOCKED || 0) + (c.FAILED || 0) + (c.UNKNOWN_REMOTE_RESULT || 0);
  const r = d.resources;
  const disk = r.disk || {}, mem = r.memory || {};
  return html`
    <div class="topbar"><h1>仪表盘</h1><span class="sub">更新于 ${fmtAgo(d.time)}</span><span class="spacer"></span></div>
    <div class="card"><div class="row" style="gap:28px">
      <${Switch} checked=${f.auto_run} onChange=${(v) => setFlag('auto_run', v)} label="自动运行（自动创建任务）" />
      <${Switch} checked=${f.auto_publication} onChange=${(v) => setFlag('auto_publication', v)} label="自动公开/定时公开" />
      <${Switch} checked=${f.global_pause} onChange=${(v) => setFlag('global_pause', v)} label="全局暂停新任务" />
      <span class="muted small">暂停不会中断正在合成或上传中的文件</span>
    </div>
    ${!f.auto_publication && html`<div class="notice warn" style="margin:12px 0 0">“自动公开/定时公开”已关闭：做好的视频会上传到 YouTube，但都保持<b>私享</b>，不会公开。需要自动发布时请打开它。</div>`}
    ${!f.auto_run && html`<div class="notice warn" style="margin:12px 0 0">“自动运行”已关闭：不会自动创建新的长视频、Shorts 任务，也不会自动发布素材库。</div>`}</div>
    <${Checklist} dash=${d} />
    <${DurationSettings} />
    <${ShortsSettings} />
    <${RemoteBrowser} />
    <div class="grid g4">
      <div class="card stat"><div class="k">进行中任务</div><div class="v">${active}</div><div class="s">已定时 ${c.SCHEDULED || 0}</div></div>
      <div class="card stat"><div class="k">今日发布 / 上传</div><div class="v">${d.published_today} / ${d.uploaded_today}</div><div class="s">累计公开 ${c.PUBLISHED || 0} · 私享 ${c.READY_PRIVATE || 0}</div></div>
      <div class="card stat" style="cursor:pointer" onClick=${() => go('alerts')}><div class="k">需要处理</div>
        <div class="v" style=${problems ? 'color:var(--err)' : ''}>${problems}</div><div class="s">阻断 ${c.BLOCKED || 0} · 失败 ${c.FAILED || 0} · 待核对 ${c.UNKNOWN_REMOTE_RESULT || 0}</div></div>
      <div class="card stat"><div class="k">服务器</div>
        <div class="s">CPU ${r.cpu ?? '—'}% · 负载 ${(r.load || []).join(' / ')} · ${r.cpus} 核</div>
        <div class="bar ${r.cpu > 90 ? 'warn' : ''}"><i style=${`width:${pct(r.cpu)}%`}></i></div>
        <div class="s" style="margin-top:6px">内存 ${mem.percent ?? '—'}%（可用 ${mem.available_mb ?? '—'} MB）</div>
        <div class="bar ${mem.percent > 90 ? 'err' : ''}"><i style=${`width:${pct(mem.percent)}%`}></i></div>
        <div class="s" style="margin-top:6px">磁盘 ${disk.percent ?? '—'}%（剩余 ${disk.free_gb ?? '—'} GB）</div>
        <div class="bar ${disk.percent > 90 ? 'err' : disk.percent > 80 ? 'warn' : ''}"><i style=${`width:${pct(disk.percent)}%`}></i></div>
      </div>
    </div>
    <div class="grid g2">
      <div class="card"><h2>直播源<span class="spacer"></span><a class="btn sm" href="#/sources">管理</a></h2>
        ${d.sources.length === 0 ? html`<div class="empty">还没有直播源</div>` : html`<table class="table"><tbody>
          ${d.sources.map((s) => html`<tr class="click" onClick=${() => go('sources/' + s.id)}>
            <td><b>${s.name}</b><div class="muted small">${s.title || ''}</div></td>
            <td><${Badge} s=${s.enabled ? s.state : 'PAUSED'} /></td>
            <td class="muted small">检查于 ${fmtAgo(s.last_check_at)}${s.last_error && html`<div style="color:var(--err)">${s.last_error.slice(0, 60)}</div>`}</td>
          </tr>`)}</tbody></table>`}
      </div>
      <div class="card"><h2>最近异常<span class="spacer"></span><a class="btn sm" href="#/alerts">异常中心</a></h2>
        ${d.alerts.length === 0 ? html`<div class="empty">一切正常</div>` : d.alerts.map((a) => html`<div class="row" style="padding:6px 0;border-bottom:1px solid var(--line)">
          <${Badge} s=${a.severity} /><b>${a.object_name}</b><span class="muted small">${a.summary.slice(0, 80)}</span>
          <span class="spacer" style="flex:1"></span><span class="muted small">${a.count} 次 · ${fmtAgo(a.last_at)}</span></div>`)}
      </div>
    </div>
    <div class="card"><h2>任务队列</h2>
      ${d.queue.length === 0 ? html`<div class="empty">队列为空。开启“自动运行”后，系统会在素材足够时自动创建任务。</div>` : html`<div class="table-wrap"><table class="table">
        <thead><tr><th>#</th><th>状态</th><th>进度</th><th>标题</th><th>更新</th></tr></thead><tbody>
        ${d.queue.map((j) => html`<tr class="click" onClick=${() => go('jobs/' + j.id)}>
          <td>${j.id}${j.kind === 'short' ? html` <span class="badge plain">Shorts</span>` : ''}</td><td><${Badge} s=${jobState(j)} />${j.running && html` <span class="badge b-accent">运行中</span>`}</td>
          <td style="min-width:120px">${j.running ? html`<div class="bar"><i style=${`width:${Math.round(j.progress * 100)}%`}></i></div>` : html`<span class="muted small">${j.next_run_at ? '下次 ' + fmtTime(j.next_run_at) : ''}</span>`}</td>
          <td>${j.title || html`<span class="muted">—</span>`}</td><td class="muted small">${fmtAgo(j.updated_at)}</td></tr>`)}
      </tbody></table></div>`}
    </div>
    <div class="card"><h2>后台服务心跳</h2><div class="row">
      ${['scheduler', 'recorder', 'worker-media', 'worker-render', 'publisher', 'notifier'].map((n) => {
        const at = d.services[n]; const age = at ? (Date.now() - new Date(at).getTime()) / 1000 : null;
        return html`<span class=${'badge ' + (age == null ? 'b-warn' : age < 120 ? 'b-ok' : 'b-err')}>${n} ${age == null ? '未启动' : fmtAgo(at)}</span>`;
      })}
    </div></div>`;
}
