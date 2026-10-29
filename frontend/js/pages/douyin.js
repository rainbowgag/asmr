import { html, useState, useEffect, useRef, api, get, post, put, del, Btn, Badge, Field, Modal, useApi, useInterval, fmtTime, fmtAgo, toast, toastErr } from '../lib.js';

const VW = 1280, VH = 800;

function RemoteBrowser({ onClose, onDone }) {
  const [info, setInfo] = useState({ state: 'starting', message: '正在服务器上启动浏览器…' });
  const [src, setSrc] = useState(null);
  const [text, setText] = useState('');
  const imgRef = useRef(null);
  const down = useRef(null);
  const alive = useRef(true);

  useEffect(() => {
    alive.current = true;
    (async () => {
      try { setInfo(await post('/douyin/login/start')); } catch (e) { setInfo({ state: 'error', message: e.message }); }
    })();
    return () => { alive.current = false; };
  }, []);

  // screenshot loop
  useEffect(() => {
    if (info.state !== 'running') return;
    let stop = false; let prev;
    const loop = async () => {
      while (!stop && alive.current) {
        try {
          const r = await api('/douyin/login/screen', { raw: true });
          const url = URL.createObjectURL(await r.blob());
          setSrc(url); if (prev) URL.revokeObjectURL(prev); prev = url;
        } catch (e) {
          const i = await get('/douyin/login').catch(() => null);
          if (i) setInfo(i);
          break;
        }
        await new Promise((res) => setTimeout(res, 700));
      }
    };
    loop();
    return () => { stop = true; };
  }, [info.state]);

  // state polling (detects successful login)
  useInterval(async () => {
    if (!['running', 'starting'].includes(info.state)) return;
    const i = await get('/douyin/login').catch(() => null);
    if (i && i.state !== info.state) {
      setInfo(i);
      if (i.state !== 'running') onDone();
      if (i.state === 'logged_in') toast(i.message, 'ok');
    }
  }, 1500);

  const toView = (e) => {
    const r = imgRef.current.getBoundingClientRect();
    return { x: (e.clientX - r.left) * VW / r.width, y: (e.clientY - r.top) * VH / r.height };
  };
  const send = async (body) => { try { await post('/douyin/login/input', body); } catch (e) { toastErr(e); } };
  const onDown = (e) => { e.preventDefault(); down.current = toView(e); };
  const onUp = (e) => {
    if (!down.current) return;
    const a = down.current; const b = toView(e); down.current = null;
    if (Math.hypot(b.x - a.x, b.y - a.y) > 8) send({ kind: 'drag', x: a.x, y: a.y, x2: b.x, y2: b.y });
    else send({ kind: 'click', x: a.x, y: a.y });
  };
  const onWheel = (e) => { e.preventDefault(); send({ kind: 'scroll', dy: e.deltaY }); };
  const close = async () => { alive.current = false; try { await post('/douyin/login/stop'); } catch {} onClose(); };

  return html`<${Modal} wide title="扫码登录抖音" onClose=${close} footer=${html`
      <span class="muted small" style="margin-right:auto">${info.message || ''}</span>
      <${Btn} onClick=${() => send({ kind: 'reload' })} disabled=${info.state !== 'running'}>重新打开登录页<//>
      <${Btn} onClick=${close}>${info.state === 'logged_in' ? '完成' : '关闭'}<//>`}>
    ${info.state === 'logged_in' ? html`<div class="notice ok" style="font-size:15px">✓ ${info.message}</div>` :
      info.state === 'error' || info.state === 'closed' ? html`<div class="notice err">${info.message || '浏览器已关闭'}</div>` : html`
      <div class="notice info">用抖音 App 扫描下方二维码并在手机上确认。如果没有出现二维码，点击页面上的“登录”；
        出现滑块验证时直接在画面上拖动；需要输入手机号或验证码时，先点输入框，再用下方输入栏发送文字。</div>
      <div style="position:relative;background:#111;border-radius:8px;overflow:hidden;aspect-ratio:${VW}/${VH}">
        ${src ? html`<img ref=${imgRef} src=${src} draggable="false" onMouseDown=${onDown} onMouseUp=${onUp} onWheel=${onWheel}
            style="width:100%;height:100%;display:block;cursor:pointer;user-select:none" />`
          : html`<div style="color:#aaa;display:grid;place-items:center;height:100%">${info.message || '正在打开抖音…'}</div>`}
      </div>
      <div class="row" style="margin-top:10px">
        <input style="flex:1" placeholder="要输入到页面的文字（手机号、验证码等）" value=${text} onInput=${(e) => setText(e.target.value)}
          onKeyDown=${(e) => { if (e.key === 'Enter') { send({ kind: 'type', text }); setText(''); } }} />
        <${Btn} onClick=${() => { send({ kind: 'type', text }); setText(''); }} disabled=${!text}>发送文字<//>
        <${Btn} sm onClick=${() => send({ kind: 'key', key: 'Backspace' })}>退格<//>
        <${Btn} sm onClick=${() => send({ kind: 'key', key: 'Enter' })}>回车<//>
      </div>`}
  <//>`;
}

export function DouyinLogin() {
  const { data: a, reload } = useApi('/douyin/account');
  const [browser, setBrowser] = useState(false);
  const [manual, setManual] = useState('');
  const [check, setCheck] = useState(null);
  if (!a) return html`<div class="muted">加载中…</div>`;
  const st = { ok: ['b-ok', '有效'], unknown: ['b-warn', '已保存（未确认）'], invalid: ['b-err', '已失效'], unset: ['', '未登录'] }[a.status] || ['', a.status];
  const daysCls = a.days_left == null ? '' : a.days_left <= 3 ? 'b-err' : a.days_left <= 10 ? 'b-warn' : 'b-ok';
  return html`
    <div class="topbar"><h1>抖音登录</h1><span class="spacer"></span>
      <${Btn} kind="primary" onClick=${() => setBrowser(true)}>${a.has_cookie ? '重新扫码登录' : '扫码登录'}<//></div>
    <div class="notice info">所有直播源共用这个登录。登录有效时用登录身份录制（可拿到原画）；失效或未登录时，公开直播间会自动用匿名身份继续录制，
      画质可能降一档，不会中断。建议使用专门的小号：从香港服务器登录可能触发抖音的异地登录提醒。</div>
    <div class="grid g2">
      <div class="card"><h2>登录状态 <span class=${'badge ' + st[0]}>${st[1]}</span><span class="spacer"></span>
        ${a.has_cookie && html`<${Btn} sm onClick=${async () => { setCheck(null); try { await post('/douyin/account/check'); reload(); setCheck('ok'); } catch (e) { toastErr(e); } }}>立即检测<//>`}</h2>
        <div class="kv">
          <div>账号</div><div>${a.nickname || html`<span class="muted">—</span>`}</div>
          <div>登录方式</div><div>${a.source === 'qr' ? '扫码' : a.source === 'manual' ? '手动粘贴' : '—'}</div>
          <div>登录时间</div><div>${fmtTime(a.logged_in_at)}</div>
          <div>到期时间</div><div>${a.expires_at ? html`${fmtTime(a.expires_at)} <span class=${'badge ' + daysCls}>${a.days_left < 0 ? '已过期' : `剩 ${a.days_left} 天`}</span>` : html`<span class="muted">未知</span>`}</div>
          <div>最近检测</div><div>${a.last_check_at ? fmtAgo(a.last_check_at) : '—'}（每天自动检测一次，到期前 3 天邮件提醒）</div>
          <div>最近成功使用</div><div>${a.last_ok_at ? fmtAgo(a.last_ok_at) : '—'}</div>
          ${a.last_error && html`<div>提示</div><div style="color:var(--warn)">${a.last_error}</div>`}
        </div>
        ${a.has_cookie && html`<hr/><${Btn} kind="danger" sm onClick=${async () => { if (confirm('清除后所有直播源改用匿名身份录制。确定？')) { await del('/douyin/account'); reload(); } }}>退出登录（清除 Cookie）<//>`}
      </div>
      <div class="card"><h2>备用：手动粘贴 Cookie</h2>
        <p class="muted small" style="margin-top:0">如果扫码登录被抖音风控拦截，可以在你自己电脑的浏览器登录 www.douyin.com，按 F12 → 网络 → 任意请求 → 复制请求头中的 Cookie，粘贴到这里。也支持 Cookie 导出插件的 JSON 格式。</p>
        <${Field}><textarea class="code" value=${manual} onInput=${(e) => setManual(e.target.value)} placeholder="sessionid=...; sid_guard=...; ttwid=..." /><//>
        <${Btn} kind="primary" disabled=${manual.length < 10} onClick=${async () => { await put('/douyin/account/cookie', { cookie: manual }); setManual(''); reload(); toast('已加密保存', 'ok'); }}>保存<//>
      </div>
    </div>
    ${browser && html`<${RemoteBrowser} onClose=${() => { setBrowser(false); reload(); }} onDone=${reload} />`}`;
}
