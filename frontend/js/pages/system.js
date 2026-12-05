import { html, useState, useEffect, get, post, put, Btn, Badge, Field, Switch, TagInput, useApi, useInterval, fmtTime, fmtBytes, toast, toastErr, go } from '../lib.js';

const TABS = [['production', '生产参数'], ['storage', '存储与保留'], ['mail', '邮件通知'], ['diagnostics', '部署诊断'], ['update', '版本更新'], ['audit', '操作记录'], ['account', '账号']];

function useSection(key) {
  const st = useApi('/settings');
  const [v, setV] = useState(null);
  useEffect(() => { if (st.data) setV(st.data.settings[key]); }, [st.data]);
  const save = async () => { const r = await put(`/settings/${key}`, v); setV(r.value); toast('已保存', 'ok'); };
  return [v, setV, save, st.data];
}

const N = (v, setV, k, props = {}) => html`<input type="number" step=${props.step || 1} value=${v[k]} onInput=${(e) => setV({ ...v, [k]: e.target.value === '' ? '' : +e.target.value })} />`;

function Production() {
  const [p, setP, saveP] = useSection('pipeline');
  const [e, setE, saveE] = useSection('encode');
  const [q, setQ, saveQ] = useSection('qc');
  const [vad, setVad, saveVad] = useSection('vad');
  if (!p || !e || !q || !vad) return html`<div class="muted">加载中…</div>`;
  return html`
    <div class="card"><h2>选段与素材</h2>
      <div class="fields-3">
        <${Field} label="目标成片时长（秒）">${N(p, setP, 'target_seconds')}<//>
        <${Field} label="规划前需要的可用素材（秒）" hint="默认 3900 = 65 分钟缓冲">${N(p, setP, 'material_buffer_seconds')}<//>
        <${Field} label="最多片段数" hint="超过则继续积累素材，不硬凑碎片">${N(p, setP, 'max_segments')}<//>
        <${Field} label="讲话保护区（秒）" hint="讲话前后各剔除这么长">${N(p, setP, 'speech_pad_s', { step: 0.1 })}<//>
        <${Field} label="录制分段（秒）">${N(p, setP, 'record_segment_seconds')}<//>
        <${Field} label="每个直播源最多未完成任务">${N(p, setP, 'max_pending_jobs')}<//>
      </div>
      <${Field} label="长度档位（秒，从长到短依次选取）"><${TagInput} value=${p.selection_tiers.map(String)} onChange=${(x) => setP({ ...p, selection_tiers: x.map((y) => parseInt(y, 10)).filter((y) => y > 0).sort((a, b) => b - a) })} /><//>
      <div class="fields-2">
        <${Field} label="决策窗口" hint="持续模式按“当前已关闭素材”取最长；整场模式等下播后再全局取最长">
          <select value=${p.decision_mode} onChange=${(ev) => setP({ ...p, decision_mode: ev.target.value })}>
            <option value="rolling">持续直播：分段关闭后滚动更新</option><option value="after_stream">下播后扫描整场</option></select><//>
        <${Field} label="素材不足时" hint="默认不循环、不复制、不补黑屏">
          <select value=${p.shortfall_policy} onChange=${(ev) => setP({ ...p, shortfall_policy: ev.target.value })}>
            <option value="wait">继续等待更多素材</option><option value="short_after_end">下播后生成较短版本</option></select><//>
      </div>
      ${p.shortfall_policy === 'short_after_end' && html`<${Field} label="较短版本最短时长（秒）">${N(p, setP, 'short_min_seconds')}<//>`}
      <${Btn} kind="primary" onClick=${saveP}>保存<//>
    </div>
    <div class="card"><h2>语音检测（Silero VAD）</h2>
      <div class="notice info">阈值需要用代表性录音校准（耳语、口腔音、吹气声）。系统默认允许非语言口腔音；质检通过不代表绝对无人声。每个直播源也可单独设置阈值。</div>
      <div class="fields-3">
        <${Field} label="默认讲话阈值">${N(vad, setVad, 'threshold', { step: 0.05 })}<//>
        <${Field} label="最短讲话（毫秒）" hint="较短的片段仍会被剔除，不会粗暴忽略">${N(vad, setVad, 'min_speech_ms')}<//>
        <${Field} label="讲话结束需静音（毫秒）">${N(vad, setVad, 'min_silence_ms')}<//>
      </div>
      <${Btn} kind="primary" onClick=${saveVad}>保存<//><span class="muted small" style="margin-left:10px">修改只影响之后分析的录像</span>
    </div>
    <div class="card"><h2>编码输出</h2>
      <div class="fields-3">
        <${Field} label="preset"><select value=${e.preset} onChange=${(ev) => setE({ ...e, preset: ev.target.value })}>${['ultrafast', 'superfast', 'veryfast', 'faster', 'fast', 'medium'].map((x) => html`<option>${x}</option>`)}</select><//>
        <${Field} label="CRF" hint="越小画质越好、文件越大">${N(e, setE, 'crf')}<//>
        <${Field} label="帧率">${N(e, setE, 'fps')}<//>
        <${Field} label="GOP">${N(e, setE, 'gop')}<//>
        <${Field} label="音频码率"><input value=${e.audio_bitrate} onInput=${(ev) => setE({ ...e, audio_bitrate: ev.target.value })} /><//>
        <${Field} label="编码线程（0=自动）">${N(e, setE, 'threads')}<//>
      </div>
      <${Btn} kind="primary" onClick=${saveE}>保存<//>
    </div>
    <div class="card"><h2>质检</h2>
      <div class="fields-3">
        <${Field} label="解码检查"><select value=${q.decode_check} onChange=${(ev) => setQ({ ...q, decode_check: ev.target.value })}>
          <option value="full">完整解码</option><option value="sample">分段抽查（更快）</option><option value="none">不检查</option></select><//>
        <${Field} label="时长误差上限（秒）">${N(q, setQ, 'duration_tolerance_s', { step: 0.1 })}<//>
        <${Field} label="最多自动重新选段次数">${N(q, setQ, 'max_replans')}<//>
        <${Field} label="残余讲话抽检窗口数">${N(q, setQ, 'speech_windows')}<//>
        <${Field} label="每个窗口（秒）">${N(q, setQ, 'window_s')}<//>
      </div>
      <${Btn} kind="primary" onClick=${saveQ}>保存<//>
    </div>`;
}

function Storage() {
  const [r, setR, saveR] = useSection('retention');
  const [d, setD, saveD] = useSection('disk');
  const [rt, setRt, saveRt] = useSection('retry');
  if (!r || !d || !rt) return html`<div class="muted">加载中…</div>`;
  return html`
    <div class="card"><h2>保留策略</h2>
      <div class="fields-2">
        <${Field} label="未消费录制保留（天）" hint="仍可用的素材最长保留这么久">${N(r, setR, 'unconsumed_days', { step: 0.5 })}<//>
        <${Field} label="已消费原片在平台确认后保留（小时）">${N(r, setR, 'consumed_hours')}<//>
        <${Field} label="已发布视频的源素材最多保留（天）" hint="视频已上传到 YouTube 的录制素材，录制满这么久就删除">${N(r, setR, 'published_source_days', { step: 0.5 })}<//>
        <${Field} label="中间片段保留（小时）">${N(r, setR, 'intermediate_hours')}<//>
        <${Field} label="成片发布后保留（天）">${N(r, setR, 'final_days', { step: 0.5 })}<//>
      </div>
      <div class="notice info">未上传成功、失败或远端结果不确定的任务所需文件不会被自动删除。</div>
      <${Btn} kind="primary" onClick=${saveR}>保存<//>
    </div>
    <div class="card"><h2>磁盘保护</h2>
      <div class="fields-3">
        <${Field} label="最少保留空间（GB）" hint="低于此值暂停新录制和新合成">${N(d, setD, 'min_free_gb')}<//>
        <${Field} label="预留倍数" hint="合成前按预计占用 × 倍数检查">${N(d, setD, 'reserve_factor', { step: 0.1 })}<//>
        <${Field} label="直播码率估算（Mbps）" hint="1 小时 ≈ 码率 × 0.45 GB">${N(d, setD, 'recording_mbps_estimate', { step: 0.5 })}<//>
      </div>
      <${Btn} kind="primary" onClick=${saveD}>保存<//>
    </div>
    <div class="card"><h2>重试</h2>
      <div class="fields-3">
        <${Field} label="最多重试次数">${N(rt, setRt, 'max_attempts')}<//>
        <${Field} label="初始间隔（秒）">${N(rt, setRt, 'base_s')}<//>
        <${Field} label="最长间隔（秒）">${N(rt, setRt, 'max_backoff_s')}<//>
      </div>
      <${Btn} kind="primary" onClick=${saveRt}>保存<//>
    </div>`;
}

function Mail() {
  const m = useApi('/settings/mail');
  const [v, setV] = useState(null);
  const [pwd, setPwd] = useState('');
  const [n, setN, saveN] = useSection('notify');
  const list = useApi('/notifications');
  const [test, setTest] = useState(null);
  useEffect(() => { if (m.data) setV(m.data); }, [m.data]);
  if (!v || !n) return html`<div class="muted">加载中…</div>`;
  const save = async () => {
    const body = { ...v, password: pwd === '' ? null : pwd };
    delete body.password_set; delete body.password_masked;
    m.setData(await put('/settings/mail', body)); setPwd(''); toast('已保存（保存不会发送测试邮件）', 'ok');
  };
  const doTest = async () => { setTest(null); try { await save(); const r = await post('/settings/mail/test'); setTest({ ok: true, msg: `已发送到 ${r.recipients.join(', ')}` }); } catch (e) { setTest({ ok: false, msg: e.message }); } list.reload(); };
  return html`
    ${!v.enabled && html`<div class="notice warn">邮件通知未启用：异常只会显示在网页异常中心。</div>`}
    <div class="card"><h2>SMTP 设置<span class="spacer"></span><${Switch} checked=${v.enabled} onChange=${(x) => setV({ ...v, enabled: x })} label="启用邮件通知" /></h2>
      <div class="fields-3">
        <${Field} label="SMTP 主机"><input value=${v.host} onInput=${(e) => setV({ ...v, host: e.target.value })} placeholder="smtp.example.com" /><//>
        <${Field} label="端口" hint="465 = SSL，587 = STARTTLS"><input type="number" value=${v.port} onInput=${(e) => setV({ ...v, port: +e.target.value })} /><//>
        <${Field} label="加密方式"><select value=${v.security} onChange=${(e) => setV({ ...v, security: e.target.value, port: e.target.value === 'ssl' ? 465 : 587 })}>
          <option value="ssl">SSL/TLS</option><option value="starttls">STARTTLS</option></select><//>
        <${Field} label="用户名" hint="一般是完整的邮箱地址"><input value=${v.username} name="smtp-account-address" onInput=${(e) => setV({ ...v, username: e.target.value })}
          autocomplete="off" data-lpignore="true" data-1p-ignore spellcheck="false" placeholder="name@gmail.com" /><//>
        <${Field} label="密码 / 邮箱授权码" hint=${v.password_set ? `已设置 ${v.password_masked}` : '不是邮箱登录密码：Gmail 用“应用专用密码”，QQ/163 用“授权码”'}><input type="text" class="secret-text" value=${pwd} onInput=${(e) => setPwd(e.target.value)}
          name="smtp-app-password" placeholder=${v.password_set ? '留空保持不变' : '应用专用密码 / 授权码'} autocomplete="off" data-lpignore="true" data-1p-ignore spellcheck="false" /><//>
        <${Field} label="超时（秒）"><input type="number" value=${v.timeout_s} onInput=${(e) => setV({ ...v, timeout_s: +e.target.value })} /><//>
        <${Field} label="发件地址"><input value=${v.from_addr} onInput=${(e) => setV({ ...v, from_addr: e.target.value })} /><//>
        <${Field} label="显示名"><input value=${v.from_name} onInput=${(e) => setV({ ...v, from_name: e.target.value })} /><//>
      </div>
      ${/gmail|googlemail/i.test(v.host || '') && !/@/.test(v.username || '') && html`<div class="notice warn">Gmail 的用户名必须是完整邮箱地址（例如 ${v.from_addr || 'name@gmail.com'}），密码填 Google 账号里生成的 16 位“应用专用密码”（需要先开启两步验证：Google 账号 → 安全性 → 两步验证 → 应用专用密码）。</div>`}
      ${/smtp\.google\.com/i.test(v.host || '') && html`<div class="notice warn">smtp.google.com 是 Google Workspace 的中继服务器，个人 Gmail 请填 smtp.gmail.com。</div>`}
      <${Field} label="收件人"><${TagInput} value=${v.recipients} onChange=${(x) => setV({ ...v, recipients: x })} placeholder="name@example.com" /><//>
      <div class="row"><${Btn} kind="primary" onClick=${save}>保存<//><${Btn} onClick=${doTest}>保存并发送测试邮件<//></div>
      ${test && html`<div class=${'notice ' + (test.ok ? 'ok' : 'err')} style="margin-top:10px">${test.msg}${test.ok ? '（SMTP 已接受；请同时检查垃圾邮件文件夹）' : ''}</div>`}
    </div>
    <div class="card"><h2>告警策略</h2>
      <div class="fields-3">
        <${Field} label="同类故障冷却（分钟）" hint="冷却期内只累计次数">${N(n, setN, 'cooldown_min')}<//>
        <${Field} label="未解决时重复提醒（小时）">${N(n, setN, 'reminder_hours', { step: 0.5 })}<//>
        <${Field} label="录制连续失败几次告警">${N(n, setN, 'record_fail_threshold')}<//>
      </div>
      <${Field} label="备用 Webhook（可选，https）" hint="邮件通道故障时的独立备用"><input value=${n.webhook_url} onInput=${(e) => setN({ ...n, webhook_url: e.target.value })} /><//>
      <${Btn} kind="primary" onClick=${saveN}>保存<//>
    </div>
    <div class="card"><h2>发送记录<span class="spacer"></span><${Btn} sm onClick=${list.reload}>刷新<//></h2>
      ${!list.data ? '加载中…' : list.data.items.length === 0 ? html`<div class="empty">暂无</div>` : html`<div class="table-wrap"><table class="table small">
        <thead><tr><th>时间</th><th>类型</th><th>主题</th><th>状态</th><th>次数</th><th></th></tr></thead><tbody>
        ${list.data.items.map((r) => html`<tr><td>${fmtTime(r.created_at)}</td><td>${r.kind}</td>
          <td style="max-width:420px"><details><summary style="cursor:pointer">${r.subject}</summary><div class="pre" style="margin-top:6px">${r.body}</div></details>
            ${r.last_error && html`<div style="color:var(--err)">${r.last_error}</div>`}</td>
          <td><${Badge} s=${r.status} /></td><td>${r.attempts}</td>
          <td>${['failed', 'skipped'].includes(r.status) && html`<${Btn} sm onClick=${async () => { await post(`/notifications/${r.id}/retry`); list.reload(); }}>重发<//>`}</td></tr>`)}
      </tbody></table></div>`}
    </div>`;
}

function Diagnostics() {
  const h = useApi('/system/health');
  const d = useApi('/system/diagnostics');
  const [secs, setSecs] = useState(120);
  useInterval(() => d.data?.benchmark?.running && d.reload(), 5000);
  const run = async (bench) => { d.setData(await post(`/system/diagnostics?bench_seconds=${bench ? secs : 0}`)); };
  const x = d.data || {}; const b = x.benchmark;
  return html`
    <div class="card"><h2>健康状态</h2>${!h.data ? '加载中…' : html`<div class="kv">
      <div>数据库</div><div><${Badge} s=${h.data.database ? 'ok' : 'invalid'} /></div>
      <div>FFmpeg</div><div><${Badge} s=${h.data.ffmpeg ? 'ok' : 'invalid'} /></div>
      <div>语音模型</div><div><${Badge} s=${h.data.vad_model ? 'ok' : 'invalid'} /></div>
      <div>Google OAuth</div><div><${Badge} s=${h.data.oauth_configured ? 'ok' : 'unset'} /></div>
      <div>邮件</div><div><${Badge} s=${h.data.mail_configured ? 'ok' : 'unset'} /></div>
      <div>访问地址</div><div class="mono">${h.data.public_base_url}</div>
      <div>OAuth 回调</div><div class="mono">${h.data.oauth_redirect_uri}</div>
      <div>后台服务</div><div class="row">${Object.entries(h.data.services).map(([k, s]) => html`<span class=${'badge ' + (s.age_s < 120 ? 'b-ok' : 'b-err')}>${k} ${s.age_s}s</span>`)}</div>
    </div>`}</div>
    <div class="card"><h2>部署诊断与基准测试<span class="spacer"></span>
      <${Btn} onClick=${() => run(false)}>采集环境信息<//>
      <input type="number" class="num" value=${secs} min="30" max="1200" onInput=${(e) => setSecs(+e.target.value)} /> 秒
      <${Btn} kind="primary" disabled=${b?.running} onClick=${() => run(true)}>${b?.running ? '测试中…' : '运行合成基准'}<//></h2>
      <div class="notice info">基准测试用 1080×1920 合成源按生产参数合成到 1920×1080，报告实测速度。速度 = 成片时长 ÷ 耗时；大于 1 表示快于实时。请在空闲时运行。</div>
      ${x.time && html`<div class="kv">
        <div>采集时间</div><div>${x.time}</div>
        <div>CPU</div><div>${x.cpu?.count} 核 ${x.cpu?.model} · 负载 ${(x.cpu?.load || []).join(' / ')}</div>
        <div>内存</div><div>${x.memory?.total_mb} MB（可用 ${x.memory?.available_mb} MB）</div>
        <div>磁盘</div><div>${x.disk?.total_gb} GB（剩余 ${x.disk?.free_gb} GB）· 写入 ${x.data_dir_write?.write_mb_s ?? '—'} MB/s</div>
        <div>FFmpeg</div><div>${x.ffmpeg}</div>
        <div>编码器</div><div class="row">${Object.entries(x.encoders || {}).map(([k, v]) => html`<span class=${'badge ' + (v ? 'b-ok' : '')}>${k}</span>`)}</div>
        <div>网络</div><div class="row">${Object.entries(x.network || {}).map(([k, v]) => html`<span class=${'badge ' + (v.ok ? 'b-ok' : 'b-err')}>${k} ${v.ok ? v.ms + 'ms' : v.error}</span>`)}</div>
      </div>`}
      ${b && !b.running && html`<h3>基准结果</h3>${b.error ? html`<div class="notice err">${b.error}</div>` : html`<div class="kv">
        <div>测试长度</div><div>${b.seconds} 秒</div><div>耗时</div><div>${b.elapsed_s} 秒</div>
        <div>合成速度</div><div><b>${b.speed_x}×</b>（合成 1 小时成片约需 ${(1 / b.speed_x).toFixed(2)} 小时）</div>
        <div>峰值内存</div><div>${b.peak_rss_mb} MB</div><div>输出码率</div><div>${b.output_mbps} Mbps（1 小时约 ${(b.output_mbps * 0.45).toFixed(1)} GB）</div>
        <div>语音检测速度</div><div>${b.vad_speed_x}× 实时</div></div>`}`}
    </div>`;
}

function Audit() {
  const [page, setPage] = useState(1);
  const { data } = useApi(`/audit?page=${page}`, [page]);
  return html`<div class="card"><h2>操作记录</h2>${!data ? '加载中…' : html`<table class="table small"><thead><tr><th>时间</th><th>操作者</th><th>对象</th><th>动作</th><th>内容（已脱敏）</th></tr></thead><tbody>
    ${data.items.map((a) => html`<tr><td>${fmtTime(a.at)}</td><td>${a.actor}</td><td>${a.object_type} ${a.object_id}</td><td>${a.action}</td>
      <td class="mono" style="max-width:420px;word-break:break-all">${JSON.stringify(a.diff).slice(0, 300)}</td></tr>`)}</tbody></table>
    <div class="row" style="margin-top:8px"><${Btn} sm disabled=${page <= 1} onClick=${() => setPage(page - 1)}>上一页<//><${Btn} sm disabled=${data.items.length < 50} onClick=${() => setPage(page + 1)}>下一页<//></div>`}</div>`;
}

function Account() {
  const [o, setO] = useState(''); const [n, setN] = useState(''); const [n2, setN2] = useState('');
  const change = async () => {
    if (n !== n2) { toast('两次输入的新密码不一致', 'err'); return; }
    await post('/auth/password', { old_password: o, new_password: n }); setO(''); setN(''); setN2(''); toast('密码已修改，其他会话已退出', 'ok');
  };
  return html`<div class="card" style="max-width:480px"><h2>修改管理员密码</h2>
    <${Field} label="原密码"><input type="password" value=${o} onInput=${(e) => setO(e.target.value)} /><//>
    <${Field} label="新密码" hint="至少 12 位，包含大写、小写、数字、符号中的三类"><input type="password" value=${n} onInput=${(e) => setN(e.target.value)} autocomplete="new-password" /><//>
    <${Field} label="确认新密码"><input type="password" value=${n2} onInput=${(e) => setN2(e.target.value)} autocomplete="new-password" /><//>
    <${Btn} kind="primary" onClick=${change}>修改密码<//></div>`;
}

const UPDATE_STATE = { running: ['b-accent', '正在更新'], done: ['b-ok', '更新完成'], failed: ['b-err', '更新失败'] };

function Update() {
  const u = useApi('/system/update');
  const d = u.data;
  const busy = d && (d.requested || d.status?.state === 'running');
  useInterval(() => { if (busy) u.reload(); }, 4000);
  if (!d) return html`<div class="muted">${u.error ? u.error.message : '加载中…'}</div>`;
  const l = d.latest || {};
  const st = d.status || {};
  const start = async () => {
    if (!confirm(`更新到 ${l.version}？\n更新时会先自动备份数据库，期间面板会重启 1–3 分钟，正在录制的直播会在当前分段结束后继续。`)) return;
    await post('/system/update'); toast('已提交更新请求，服务器会在 1 分钟内开始更新', 'ok'); u.reload();
  };
  return html`<div class="card"><h2>版本更新</h2>
      <div class="kv">
        <div>当前版本</div><div><b>v${d.current}</b></div>
        <div>最新版本</div><div>${l.ok ? html`<b>v${l.version}</b> <span class="muted small">${l.date || ''} · 来自 ${l.mirror}</span>` : html`<span class="err-text">${l.error || '未知'}</span>`}</div>
        <div>更新程序</div><div>${d.updater_ok ? html`<span class="badge b-ok">运行中</span>` : html`<span class="badge b-warn">未检测到</span> <span class="small muted">需在服务器执行一次 bash deploy/upgrade.sh 安装</span>`}</div>
        ${st.state && html`<div>上次更新</div><div><${Badge} s=${st.state} label=${(UPDATE_STATE[st.state] || [, st.state])[1]} />
          <span class="small muted"> ${st.from ? `v${st.from} → ` : ''}${st.to ? 'v' + st.to : ''} · ${fmtTime(st.at)}</span>${st.message && html`<div class="small">${st.message}</div>`}</div>`}
      </div>
      ${l.ok && l.notes && html`<div class="notice info" style="white-space:pre-wrap;margin-top:12px">${l.notes}</div>`}
      <div class="row" style="margin-top:12px">
        <${Btn} onClick=${async () => u.setData(await get('/system/update?refresh=true'))}>检查更新<//>
        <${Btn} kind="primary" disabled=${!d.update_available || busy || !d.updater_ok} onClick=${start}>
          ${busy ? '更新中…' : d.update_available ? `一键更新到 v${l.version}` : '已是最新版本'}<//>
      </div>
      <p class="muted small">更新源：${d.mirrors.join('、')}（第一个不可用时自动用下一个）。更新前会自动备份数据库，失败可在服务器执行 bash deploy/rollback.sh 回滚。</p>
    </div>
    ${d.log.length > 0 && html`<div class="card"><h2>更新日志</h2><pre class="mono small" style="max-height:360px;overflow:auto;white-space:pre-wrap">${d.log.join('\n')}</pre></div>`}`;
}

export function SystemPage({ tab }) {
  const t = tab || 'production';
  const body = { production: Production, storage: Storage, mail: Mail, diagnostics: Diagnostics, audit: Audit, account: Account, update: Update }[t] || Production;
  return html`<div class="topbar"><h1>系统设置</h1></div>
    <div class="tabs">${TABS.map(([k, l]) => html`<button class=${t === k ? 'on' : ''} onClick=${() => go('system/' + k)}>${l}</button>`)}</div>
    <${body} />`;
}
