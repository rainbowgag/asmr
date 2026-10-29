import { html, useState, useEffect, get, post, put, del, Btn, Badge, Field, Modal, Switch, TagInput, useApi, useInterval, toast, toastErr } from '../lib.js';

const OAUTH_MSG = {
  ok: ['ok', '授权成功，请核对下面的频道 ID 与名称后点击“确认绑定”。'],
  denied: ['warn', '你取消了授权。'],
  bad_state: ['err', '授权会话已过期或无效，请重新点击授权。'],
  no_channel: ['err', '该 Google 账号下没有 YouTube 频道。'],
  no_refresh: ['err', 'Google 没有返回长期令牌。请到 Google 账号“第三方访问”里移除本应用后重新授权。'],
  error: ['err', '授权失败'],
};

const CATEGORIES = [['22', '人物与博客'], ['24', '娱乐'], ['10', '音乐'], ['26', '方法与风格'], ['27', '教育']];

// Authorise inside the server's remote browser (already signed in to Google / YouTube):
// the panel makes a one-time link, copies it, and opens /browser/; the user pastes it into
// the remote browser's address bar.  The callback needs no panel login, so binding finishes
// there and this dialog notices it by polling the channel list.
function RemoteAuth({ channelPk, onClose, onDone }) {
  const [url, setUrl] = useState('');
  const [copied, setCopied] = useState(false);
  const [err, setErr] = useState('');
  const [doneMsg, setDoneMsg] = useState('');
  useEffect(() => {
    (async () => {
      try {
        const r = await post('/oauth/youtube/link' + (channelPk ? `?channel_pk=${channelPk}` : ''));
        setUrl(r.url);
        try { await navigator.clipboard.writeText(r.url); setCopied(true); } catch { setCopied(false); }
      } catch (e) { setErr(e.message); }
    })();
  }, []);
  useInterval(async () => {
    if (!url || doneMsg) return;
    try {
      const state = new URL(url).searchParams.get('state');
      if ((await get('/oauth/youtube/link-status?state=' + encodeURIComponent(state))).pending) return;
      const d = await get('/channels');
      const ok = d.items.filter((x) => x.auth_status === 'ok').map((x) => x.title).filter(Boolean);
      setDoneMsg(ok.length ? ok.join('、') : '（没有找到已授权的频道，请看频道卡片上的提示）');
      onDone();
    } catch {}
  }, 3000);
  const copy = async () => { try { await navigator.clipboard.writeText(url); setCopied(true); toast('已复制'); } catch { toastErr('复制失败，请手动选中下面的链接复制'); } };
  return html`<${Modal} title="在远程浏览器中授权 YouTube 频道" onClose=${onClose} wide>
    ${err ? html`<div class="notice err">${err}</div>` : doneMsg ? html`<div class="notice ok">授权流程已结束，Google 已跳回面板。当前已授权的频道：${doneMsg}。如果远程浏览器里显示“拒绝”或出错，关掉这个窗口重新点授权即可。</div>` : html`
      <ol style="padding-left:18px;margin-top:0">
        <li>远程浏览器已在新标签页打开（没打开就点 <a href="/browser/" target="_blank" rel="noopener">这里</a>）。</li>
        <li>在远程浏览器里点一下地址栏，按 <b>Ctrl+V</b> 粘贴授权链接${copied ? '（已复制）' : '（先点下面的“复制链接”）'}，回车。</li>
        <li>选择拥有频道的 Google 账号（如果账号下有多个频道，选要发布视频的那个），点“继续 / 允许”。</li>
        <li>远程浏览器跳回面板（显示登录页也没关系）即完成，这里会自动显示结果。</li>
      </ol>
      <div class="row"><code style="flex:1;max-height:64px;overflow:auto;word-break:break-all">${url || '生成中…'}</code><${Btn} sm disabled=${!url} onClick=${copy}>复制链接<//></div>
      <p class="small muted">链接 30 分钟内有效、只能用一次。粘贴不进去时，可以展开远程浏览器左侧的侧边栏，用“剪贴板”把链接粘过去。</p>`}
  <//>`;
}

function ChannelCard({ c, onChange, onRemoteAuth }) {
  const [v, setV] = useState({ ...c });
  const [test, setTest] = useState(null);
  const set = (k, x) => setV({ ...v, [k]: x });
  const save = async () => { onChange(await put(`/channels/${c.id}`, {
    publish_mode: v.publish_mode, publish_slots: v.publish_slots, daily_limit: v.daily_limit, timezone: v.timezone,
    category_id: v.category_id, description_template: v.description_template, default_tags: v.default_tags,
    notify_emails: v.notify_emails, enabled: v.enabled })); toast('已保存', 'ok'); };
  return html`<div class="card">
    <h2>${c.title || '（未命名频道）'} <span class="mono muted small">${c.yt_channel_id}</span>
      <${Badge} s=${c.auth_status === 'ok' ? 'ok' : c.auth_status === 'AUTH_REQUIRED' ? 'invalid' : 'unauthorized'} label=${c.auth_status === 'ok' ? '已授权' : c.auth_status === 'AUTH_REQUIRED' ? '需重新授权' : '未授权'} />
      ${!c.confirmed && c.authorized && html`<span class="badge b-warn">待确认</span>`}<span class="spacer"></span>
      ${!c.confirmed && c.authorized && html`<${Btn} kind="primary" sm onClick=${async () => onChange(await post(`/channels/${c.id}/confirm`))}>确认绑定<//>`}
      <${Btn} sm onClick=${async () => { setTest(null); try { setTest({ ok: true, ...(await post(`/channels/${c.id}/test`)) }); } catch (e) { setTest({ ok: false, error: e.message }); } }}>测试连接<//>
      <${Btn} sm onClick=${() => onRemoteAuth(c.id)}>重新授权（远程浏览器）<//>
      <a class="btn sm ghost" href=${`/api/v1/oauth/youtube/start?channel_pk=${c.id}`}>本机浏览器授权</a>
    </h2>
    ${c.last_error && html`<div class="notice err">${c.last_error}</div>`}
    ${test && html`<div class=${'notice ' + (test.ok ? 'ok' : 'err')}>${test.ok ? `令牌有效 · 长视频上传资格：${test.long_uploads || '未知'}${test.long_uploads && test.long_uploads !== 'allowed' ? '（超过 15 分钟的视频需要先在 YouTube 完成手机验证）' : ''}` : test.error}</div>`}
    <div class="fields-3">
      <${Field} label="发布方式"><select value=${v.publish_mode} onChange=${(e) => set('publish_mode', e.target.value)}>
        <option value="private">保持私享（人工发布）</option><option value="scheduled">定时公开</option><option value="public">处理完成后立即公开</option></select><//>
      <${Field} label="每天合成长视频条数" hint="每天最多做这么多条长视频，做好后立即发布（Shorts 另算）"><input type="number" min="1" value=${v.daily_limit} onInput=${(e) => set('daily_limit', +e.target.value)} /><//>
      <${Field} label="频道时区"><input value=${v.timezone} onInput=${(e) => set('timezone', e.target.value)} /><//>
    </div>
    <${Field} label="定时公开时间点" hint="HH:MM，可多个；冲突时顺延到下一个可用时段"><${TagInput} value=${v.publish_slots} onChange=${(x) => set('publish_slots', x)} placeholder="20:00" /><//>
    <div class="fields-2">
      <${Field} label="视频分类"><select value=${v.category_id} onChange=${(e) => set('category_id', e.target.value)}>${CATEGORIES.map(([k, l]) => html`<option value=${k}>${l}</option>`)}</select><//>
      <${Field} label="频道通知邮箱（留空用全局）"><${TagInput} value=${v.notify_emails} onChange=${(x) => set('notify_emails', x)} placeholder="name@example.com" /><//>
    </div>
    <${Field} label="默认标签"><${TagInput} value=${v.default_tags} onChange=${(x) => set('default_tags', x)} /><//>
    <${Field} label="描述模板（留空使用系统默认）" hint="可用 {title} {duration_minutes} {hashtags} {tags}"><textarea value=${v.description_template} onInput=${(e) => set('description_template', e.target.value)} /><//>
    <div class="row"><${Switch} checked=${v.enabled} onChange=${(x) => set('enabled', x)} label="启用该频道" /><span class="spacer" style="flex:1"></span>
      <${Btn} kind="danger" onClick=${async () => { if (confirm('解除绑定会删除该频道的授权令牌。确定？')) { await del(`/channels/${c.id}`); onChange(null); } }}>解除绑定<//>
      <${Btn} kind="primary" onClick=${save}>保存<//></div>
  </div>`;
}

function BrandCard({ b, onSaved, copy }) {
  const [v, setV] = useState(b.settings);
  const [open, setOpen] = useState(false);
  const set = (k, x) => setV({ ...v, [k]: x });
  const save = async () => { await put('/settings/brand', v); toast('已保存，公开页面已更新', 'ok'); onSaved(); };
  const row = (label, val) => html`<div>${label}</div><div class="row"><code>${val}</code><${Btn} sm onClick=${() => copy(val)}>复制<//>
    ${val.startsWith('http') && html`<a class="btn sm ghost" href=${val} target="_blank" rel="noopener">打开 ↗</a>`}</div>`;
  return html`<div class="card"><h2>Google 品牌塑造（应用网域）
      <a class="btn sm" style="float:right" href="/static/docs/youtube-oauth.html#brand" target="_blank" rel="noopener">品牌与验证教程 ↗</a></h2>
    <p class="small muted" style="margin-top:0">Google Cloud → Google Auth Platform → <b>品牌塑造</b> 里需要填写下面这些地址。面板已经自动提供这三个公开页面（不用登录就能打开），把它们复制过去即可。</p>
    <div class="kv" style="margin-bottom:12px">
      ${row('应用首页', b.urls.home)}${row('应用隐私权政策链接', b.urls.privacy)}${row('应用服务条款链接', b.urls.terms)}
      ${row('已获授权的网域', b.authorized_domain)}
      <div>用户支持 / 开发者联系邮箱</div><div>${b.contact_email ? html`<code>${b.contact_email}</code>` : html`<span class="badge b-warn">未设置</span> <span class="small muted">请在下面填写，隐私政策页面会显示</span>`}</div>
    </div>
    ${!open ? html`<${Btn} sm onClick=${() => setOpen(true)}>修改页面上的应用名称 / 运营者 / 联系邮箱<//>` : html`
      <div class="fields-2">
        <${Field} label="应用名称" hint="和品牌塑造里填写的“应用名称”保持一致"><input value=${v.app_name} placeholder=${b.app_name} onInput=${(e) => set('app_name', e.target.value)} /><//>
        <${Field} label="运营者（个人或工作室名）"><input value=${v.operator} placeholder=${b.operator} onInput=${(e) => set('operator', e.target.value)} /><//>
        <${Field} label="联系邮箱"><input value=${v.contact_email} placeholder=${b.contact_email || 'name@example.com'} onInput=${(e) => set('contact_email', e.target.value)} /><//>
        <${Field} label="首页补充介绍（可选）"><input value=${v.intro} onInput=${(e) => set('intro', e.target.value)} /><//>
      </div>
      <${Btn} kind="primary" onClick=${save}>保存<//>`}
  </div>`;
}

export function Channels({ query }) {
  const { data, reload } = useApi('/channels');
  const [cid, setCid] = useState('');
  const [secret, setSecret] = useState('');
  const [remote, setRemote] = useState(null);
  // open the remote browser tab inside the click, before any await (popup blockers)
  const openRemote = (pk) => { window.open('/browser/', '_blank', 'noopener'); setRemote({ pk }); };
  if (!data) return html`<div class="muted">加载中…</div>`;
  const o = data.oauth;
  const msg = query.oauth && OAUTH_MSG[query.oauth];
  const copy = (t) => { navigator.clipboard?.writeText(t); toast('已复制'); };
  return html`
    <div class="topbar"><h1>频道</h1><span class="spacer"></span>
      ${o.client_id_set && o.client_secret_set && html`
        <a class="btn ghost" href="/api/v1/oauth/youtube/start" title="在你现在用的浏览器里登录 Google 并授权">本机浏览器授权</a>
        <${Btn} kind="primary" onClick=${() => openRemote(null)}>+ 授权 YouTube 频道（远程浏览器）<//>`}</div>
    ${msg && html`<div class=${'notice ' + msg[0]}>${msg[1]}${query.msg ? '：' + query.msg : ''}</div>`}
    ${data.brand && html`<${BrandCard} b=${data.brand} onSaved=${reload} copy=${copy} />`}
    <div class="card"><h2>Google OAuth 客户端 ${o.client_id_set && o.client_secret_set ? html`<span class="badge b-ok">已配置</span>` : html`<span class="badge b-warn">未配置</span>`}
        <a class="btn sm" style="float:right" href=${'/static/docs/youtube-oauth.html?redirect=' + encodeURIComponent(o.redirect_uri) + '&origin=' + encodeURIComponent(o.javascript_origin)}
          target="_blank" rel="noopener">详细图文教程：创建客户端 ID 和密钥 ↗</a></h2>
      <ol class="small" style="margin-top:0;padding-left:18px;color:var(--text-2)">
        <li>在 Google Cloud Console 创建项目并启用 <b>YouTube Data API v3</b>。</li>
        <li>配置 OAuth 同意屏幕，添加作用域 youtube.upload 与 youtube；测试阶段把你的 Google 账号加入测试用户。</li>
        <li>创建“Web 应用”类型的 OAuth 客户端，填写下面两个地址（必须完全一致）。</li>
        <li>把客户端 ID 和密钥填到这里，然后点击右上角授权。</li>
      </ol>
      <div class="kv" style="margin-bottom:12px">
        <div>已获授权的重定向 URI</div><div class="row"><code>${o.redirect_uri}</code><${Btn} sm onClick=${() => copy(o.redirect_uri)}>复制<//></div>
        <div>已获授权的 JavaScript 来源</div><div class="row"><code>${o.javascript_origin}</code><${Btn} sm onClick=${() => copy(o.javascript_origin)}>复制<//></div>
      </div>
      <div class="notice warn">注意：Google 规定 2020 年 7 月 28 日之后创建、且未通过 YouTube API 审核的项目，上传的视频会被锁定为私享。要自动公开，需要在 Google Cloud 提交 YouTube API 合规审核。未过审前，系统会把视频正常上传为私享并提示。</div>
      <div class="fields-2">
        <${Field} label="客户端 ID"><input name="google-oauth-client-id" value=${cid} onInput=${(e) => setCid(e.target.value)} placeholder=${o.client_id_set ? '已设置（输入可替换）' : 'xxxx.apps.googleusercontent.com'}
          autocomplete="off" data-lpignore="true" data-1p-ignore spellcheck="false" /><//>
        <${Field} label="客户端密钥"><input name="google-oauth-client-secret" type="text" class="secret-text" value=${secret} onInput=${(e) => setSecret(e.target.value)} placeholder=${o.client_secret_set ? '已设置（输入可替换）' : 'GOCSPX-...'}
          autocomplete="off" data-lpignore="true" data-1p-ignore spellcheck="false" /><//>
      </div>
      <${Btn} kind="primary" disabled=${!cid} onClick=${async () => { await put('/channels/oauth-client', { client_id: cid, client_secret: secret || null }); setCid(''); setSecret(''); reload(); toast('已保存', 'ok'); }}>保存客户端<//>
    </div>
    ${data.items.length === 0 ? html`<div class="card"><div class="empty">还没有绑定频道</div></div>` :
      data.items.map((c) => html`<${ChannelCard} key=${c.id + c.auth_status + c.confirmed} c=${c} onChange=${() => reload()} onRemoteAuth=${openRemote} />`)}
    ${remote && html`<${RemoteAuth} channelPk=${remote.pk} onClose=${() => setRemote(null)} onDone=${reload} />`}`;
}
