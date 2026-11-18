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

const DEVICE_END = {
  denied: ['warn', '你在 Google 页面上拒绝了授权。'],
  expired: ['err', '授权码已过期（有效约 30 分钟），请重新开始。'],
  no_channel: ['err', '这个 Google 账号下没有 YouTube 频道。登录时请选择拥有频道的账号（品牌账号也要在选择账号时选中它）。'],
  no_refresh: ['err', 'Google 没有返回长期令牌。请到 Google 账号“第三方访问”里移除本应用后重新授权。'],
};

// device-code authorisation: the panel shows a code, the user enters it on google.com/device
function DeviceAuth({ channelPk, onClose, onDone }) {
  const [flow, setFlow] = useState(null);
  const [end, setEnd] = useState(null);       // [kind, text] when finished
  const [err, setErr] = useState('');
  useEffect(() => {
    let alive = true, timer = null;
    const poll = async (f, interval) => {
      if (!alive) return;
      try {
        const r = await post('/oauth/youtube/device/poll', { flow_id: f.flow_id, interval });
        if (!alive) return;
        if (r.status === 'pending') { timer = setTimeout(() => poll(f, r.interval || interval), (r.interval || interval) * 1000); return; }
        if (r.status === 'ok') { toast('授权成功', 'ok'); onDone(r.ids); return; }
        if (r.status === 'error') { setEnd(['err', '授权失败：' + r.message]); return; }
        setEnd(DEVICE_END[r.status] || ['err', '授权失败']);
      } catch (e) { if (alive) timer = setTimeout(() => poll(f, interval), interval * 1000); }   // network blip: keep trying
    };
    (async () => {
      try {
        const f = await post('/oauth/youtube/device/start', { channel_pk: channelPk || null });
        if (!alive) return;
        setFlow(f);
        timer = setTimeout(() => poll(f, f.interval), f.interval * 1000);
      } catch (e) { if (alive) setErr(e.message); }
    })();
    return () => { alive = false; clearTimeout(timer); };
  }, []);
  const copy = (t) => { navigator.clipboard?.writeText(t); toast('已复制'); };
  return html`<${Modal} title="设备码授权 YouTube 频道" onClose=${onClose} footer=${html`<${Btn} onClick=${onClose}>${end || err ? '关闭' : '取消'}<//>`}>
    ${err ? html`<div class="notice err">${err}</div>` : !flow ? html`<div class="muted">正在向 Google 申请授权码…</div>` : end ? html`<div class=${'notice ' + end[0]}>${end[1]}</div>` : html`
      <ol style="padding-left:18px;line-height:1.9;margin-top:0">
        <li>在这台电脑的浏览器里打开 <a href=${flow.verification_url} target="_blank" rel="noopener"><b>${flow.verification_url}</b></a></li>
        <li>输入下面的授权码：
          <div class="row" style="gap:10px;margin:6px 0"><code style="font-size:28px;letter-spacing:4px;padding:6px 14px">${flow.user_code}</code>
            <${Btn} sm onClick=${() => copy(flow.user_code)}>复制<//></div></li>
        <li>登录<b>拥有 YouTube 频道的 Google 账号</b>（有品牌账号时选中那个频道）→ 看到“Google 尚未验证此应用”时点 <b>高级 → 继续</b> → <b>允许</b>。</li>
      </ol>
      <div class="notice info small">完成后这里会自动显示结果，不用刷新。授权码约 ${Math.round(flow.expires_in / 60)} 分钟内有效。</div>`}
  <//>`;
}

function DeviceClientCard({ o, reload, onAuth }) {
  const [cid, setCid] = useState('');
  const [secret, setSecret] = useState('');
  const ready = o.device_client_id_set && o.device_client_secret_set;
  return html`<div class="card"><h2>设备码授权（推荐） ${ready ? html`<span class="badge b-ok">已配置</span>` : html`<span class="badge b-warn">未配置</span>`}
      <a class="btn sm" style="float:right" href="/static/docs/youtube-oauth.html#device" target="_blank" rel="noopener">设备码授权教程 ↗</a></h2>
    <p class="small muted" style="margin-top:0">不需要重定向地址、域名验证、Search Console 或品牌验证。面板显示一个授权码，你在自己的浏览器里打开 google.com/device 输入即可。</p>
    <ol class="small" style="margin-top:0;padding-left:18px;color:var(--text-2)">
      <li>Google Cloud Console 新建项目 → 启用 <b>YouTube Data API v3</b>。</li>
      <li>OAuth 同意屏幕（Google Auth Platform → 品牌塑造）只填应用名称和邮箱；<b>受众群体</b>里点“发布应用”改为<b>正式版</b>（测试版的授权 7 天就失效）。</li>
      <li>客户端 → 创建客户端 → 应用类型选 <b>电视和受限输入设备</b> → 把客户端 ID 和密钥填到下面。</li>
      <li>点“用设备码授权频道”，按提示在 google.com/device 输入授权码。</li>
    </ol>
    <div class="fields-2">
      <${Field} label="客户端 ID（电视和受限输入设备）"><input name="google-device-client-id" value=${cid} onInput=${(e) => setCid(e.target.value)} placeholder=${o.device_client_id_set ? '已设置（输入可替换）' : 'xxxx.apps.googleusercontent.com'}
        autocomplete="off" data-lpignore="true" data-1p-ignore spellcheck="false" /><//>
      <${Field} label="客户端密钥"><input name="google-device-client-secret" type="text" class="secret-text" value=${secret} onInput=${(e) => setSecret(e.target.value)} placeholder=${o.device_client_secret_set ? '已设置（输入可替换）' : 'GOCSPX-...'}
        autocomplete="off" data-lpignore="true" data-1p-ignore spellcheck="false" /><//>
    </div>
    <div class="row" style="gap:10px">
      <${Btn} disabled=${!cid} onClick=${async () => { await put('/channels/device-client', { client_id: cid, client_secret: secret || null }); setCid(''); setSecret(''); reload(); toast('已保存', 'ok'); }}>保存客户端<//>
      <${Btn} kind="primary" disabled=${!ready} onClick=${() => onAuth(null)}>用设备码授权频道<//>
    </div>
  </div>`;
}

function ChannelCard({ c, onChange, o, onDeviceAuth }) {
  const deviceReady = o.device_client_id_set && o.device_client_secret_set;
  const webReady = o.client_id_set && o.client_secret_set;
  // re-authorise with the client the channel already uses (a token only refreshes with its own client)
  const useDevice = deviceReady && (c.auth_client === 'device' || !webReady || !c.authorized);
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
      ${useDevice ? html`<${Btn} sm onClick=${() => onDeviceAuth(c.id)} title="显示授权码，在 google.com/device 输入">重新授权（设备码）<//>`
        : html`<a class="btn sm" href=${`/api/v1/oauth/youtube/start?channel_pk=${c.id}`} title="在你现在用的浏览器里登录 Google 并授权">重新授权</a>`}
      ${useDevice && webReady && c.auth_client !== 'device' && html`<a class="btn sm ghost" href=${`/api/v1/oauth/youtube/start?channel_pk=${c.id}`}>网页方式重新授权</a>`}
    </h2>
    ${c.authorized && html`<div class="small muted" style="margin:-6px 0 8px">授权方式：${c.auth_client === 'device' ? '设备码' : '网页（Web 客户端）'}</div>`}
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
      ${row('域名所属验证（Search Console，选“网域”填上面的主域名）', 'https://search.google.com/search-console/welcome')}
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
  const [device, setDevice] = useState(null);     // {pk} while the device-code dialog is open
  const [showWeb, setShowWeb] = useState(false);
  if (!data) return html`<div class="muted">加载中…</div>`;
  const o = data.oauth;
  const webReady = o.client_id_set && o.client_secret_set;
  const deviceReady = o.device_client_id_set && o.device_client_secret_set;
  const msg = query.oauth && OAUTH_MSG[query.oauth];
  const copy = (t) => { navigator.clipboard?.writeText(t); toast('已复制'); };
  const webOpen = showWeb || (webReady && !deviceReady);
  return html`
    <div class="topbar"><h1>频道</h1><span class="spacer"></span>
      ${deviceReady ? html`<${Btn} kind="primary" onClick=${() => setDevice({ pk: null })} title="显示授权码，在 google.com/device 输入">+ 授权 YouTube 频道<//>`
        : webReady && html`<a class="btn primary" href="/api/v1/oauth/youtube/start" title="在你现在用的浏览器里登录 Google 并授权">+ 授权 YouTube 频道</a>`}</div>
    ${msg && html`<div class=${'notice ' + msg[0]}>${msg[1]}${query.msg ? '：' + query.msg : ''}</div>`}
    ${device && html`<${DeviceAuth} channelPk=${device.pk} onClose=${() => setDevice(null)} onDone=${() => { setDevice(null); reload(); }} />`}
    ${!msg && data.items.some((c) => c.authorized && !c.confirmed) && html`<div class="notice ok">授权成功，请核对下面的频道 ID 与名称后点击“确认绑定”。</div>`}
    <${DeviceClientCard} o=${o} reload=${reload} onAuth=${(pk) => setDevice({ pk })} />
    <div class="card" style="padding:10px 16px"><label class="row" style="gap:8px;cursor:pointer">
      <input type="checkbox" checked=${webOpen} onChange=${(e) => setShowWeb(e.target.checked)} />
      <b>网页授权（Web 应用客户端，旧方式）</b><span class="small muted">需要重定向地址、域名验证和 Google 品牌验证；已经用这种方式绑定的频道继续有效</span></label></div>
    ${webOpen && data.brand && html`<${BrandCard} b=${data.brand} onSaved=${reload} copy=${copy} />`}
    ${webOpen && html`<div class="card"><h2>Google OAuth 客户端（Web 应用） ${webReady ? html`<span class="badge b-ok">已配置</span>` : html`<span class="badge b-warn">未配置</span>`}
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
    </div>`}
    ${data.items.length === 0 ? html`<div class="card"><div class="empty">还没有绑定频道</div></div>` :
      data.items.map((c) => html`<${ChannelCard} key=${c.id + c.auth_status + c.confirmed + (c.auth_client || '')} c=${c} o=${o}
        onDeviceAuth=${(pk) => setDevice({ pk })} onChange=${() => reload()} />`)}`;
}
