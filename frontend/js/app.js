import { html, render, useState, useEffect, api, get, post, setCsrf, Toasts, Btn, Field, toastErr, useHashRoute, go } from './lib.js';
import { Dashboard } from './pages/dashboard.js';
import { Sources, SourceDetail } from './pages/sources.js';
import { Templates, TemplateEditor } from './pages/templates.js';
import { JobDetail } from './pages/jobs.js';
import { AISettings } from './pages/ai.js';
import { Channels } from './pages/channels.js';
import { SystemPage } from './pages/system.js';
import { Alerts } from './pages/alerts.js';
import { Uploads } from './pages/uploads.js';

const NAV = [
  ['dashboard', '仪表盘', '◎'],
  ['sources', '直播源', '●'],
  ['uploads', '本地上传', '⇪'],
  ['templates', '模板编辑器', '▣'],
  ['ai', 'AI 设置', '✦'],
  ['channels', '频道', '▲'],
  ['alerts', '异常中心', '!'],
  ['system', '系统设置', '⚙'],
];

function Auth({ mode, onDone }) {
  const [u, setU] = useState('admin');
  const [p, setP] = useState('');
  const [p2, setP2] = useState('');
  const [err, setErr] = useState('');
  const submit = async (e) => {
    e && e.preventDefault();
    setErr('');
    if (mode === 'setup' && p !== p2) { setErr('两次输入的密码不一致'); return; }
    try {
      const r = await post(mode === 'setup' ? '/setup/admin' : '/auth/login', { username: u, password: p });
      setCsrf(r.csrf_token); onDone(r.username);
    } catch (e2) { setErr(e2.message); }
  };
  return html`<div class="auth"><form class="card" onSubmit=${submit}>
    <h1>${mode === 'setup' ? '创建管理员' : '登录'}</h1>
    <p class="muted small">${mode === 'setup' ? '首次启动：设置管理员账号。密码至少 12 位，并包含大写、小写、数字、符号中的三类。' : 'ASMR 直播视频自动生产与发布系统'}</p>
    ${err && html`<div class="notice err">${err}</div>`}
    <${Field} label="用户名"><input value=${u} onInput=${(e) => setU(e.target.value)} autocomplete="username" /><//>
    <${Field} label="密码"><input type="password" value=${p} onInput=${(e) => setP(e.target.value)} autocomplete=${mode === 'setup' ? 'new-password' : 'current-password'} /><//>
    ${mode === 'setup' && html`<${Field} label="确认密码"><input type="password" value=${p2} onInput=${(e) => setP2(e.target.value)} autocomplete="new-password" /><//>`}
    <button class="btn primary" type="submit" style="width:100%;justify-content:center;margin-top:6px">${mode === 'setup' ? '创建并进入' : '登录'}</button>
    <p class="small muted" style="text-align:center;margin:14px 0 0"><a href="/home">About</a> · <a href="/privacy">Privacy Policy</a> · <a href="/terms">Terms of Service</a></p>
  </form></div>`;
}

function Shell({ user, onLogout }) {
  const route = useHashRoute();
  const [alertCount, setAlertCount] = useState(0);
  const page = route.parts[0] || 'dashboard';
  useEffect(() => {
    const f = () => get('/alerts').then((r) => setAlertCount(r.items.filter((a) => !a.acknowledged).length)).catch(() => {});
    f(); const t = setInterval(f, 30000); return () => clearInterval(t);
  }, []);
  let body;
  const id = route.parts[1];
  switch (page) {
    case 'sources': body = id ? html`<${SourceDetail} id=${+id} />` : html`<${Sources} />`; break;
    case 'templates': body = id ? html`<${TemplateEditor} id=${+id} query=${route.query} />` : html`<${Templates} />`; break;
    case 'jobs': body = id ? html`<${JobDetail} id=${+id} />` : html`<${Dashboard} />`; break;
    case 'uploads': body = html`<${Uploads} />`; break;
    case 'ai': body = html`<${AISettings} />`; break;
    case 'channels': body = html`<${Channels} query=${route.query} />`; break;
    case 'alerts': body = html`<${Alerts} />`; break;
    case 'system': body = html`<${SystemPage} tab=${id} />`; break;
    default: body = html`<${Dashboard} />`;
  }
  return html`<div class="shell">
    <aside class="side">
      <div class="brand"><div class="brand-dot">♪</div>ASMR 自动生产</div>
      <nav class="nav">${NAV.map(([k, label, ico]) => html`<a href=${'#/' + k} class=${page === k ? 'on' : ''}>
        <span class="ico">${ico}</span>${label}${k === 'alerts' && alertCount > 0 && html`<span class="count">${alertCount}</span>`}</a>`)}</nav>
      <div class="side-foot"><a href="/static/docs/guide.html" target="_blank" rel="noopener">使用说明</a> ·
        ${user} · <a href="#" onClick=${(e) => { e.preventDefault(); onLogout(); }}>退出</a></div>
    </aside>
    <main class="main">${body}</main>
  </div>`;
}

function App() {
  const [state, setState] = useState({ phase: 'loading' });
  const boot = async () => {
    try {
      const st = await get('/setup/status');
      if (st.needs_admin) { setState({ phase: 'setup' }); return; }
      try { const me = await get('/auth/me'); setCsrf(me.csrf_token); setState({ phase: 'app', user: me.username }); }
      catch { setState({ phase: 'login' }); }
    } catch (e) { setState({ phase: 'error', error: e.message }); }
  };
  useEffect(() => {
    boot();
    const lost = () => setState((s) => (s.phase === 'app' ? { phase: 'login' } : s));
    window.addEventListener('auth-lost', lost); return () => window.removeEventListener('auth-lost', lost);
  }, []);
  const logout = async () => { try { await post('/auth/logout'); } catch {} setState({ phase: 'login' }); };
  let body;
  if (state.phase === 'loading') body = html`<div class="boot">加载中…</div>`;
  else if (state.phase === 'error') body = html`<div class="boot">无法连接服务器：${state.error}</div>`;
  else if (state.phase === 'setup' || state.phase === 'login') body = html`<${Auth} mode=${state.phase} onDone=${(u) => { setState({ phase: 'app', user: u }); go('dashboard'); }} />`;
  else body = html`<${Shell} user=${state.user} onLogout=${logout} />`;
  return html`${body}<${Toasts} />`;
}

render(html`<${App} />`, document.getElementById('app'));
