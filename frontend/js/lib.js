// Shared runtime: Preact + htm, API client, small UI kit.
import { h, render, Fragment } from '../vendor/preact/index.js';
import { useState, useEffect, useRef, useCallback, useMemo } from '../vendor/preact/hooks.js';
import htm from '../vendor/htm/index.js';

export const html = htm.bind(h);
export { h, render, Fragment, useState, useEffect, useRef, useCallback, useMemo };

// ------------------------------------------------------------ API client --
let csrf = '';
export const setCsrf = (t) => { csrf = t || ''; };

// one piece of a resumable upload (raw bytes); abortable through `signal`
export async function putChunk(path, blob, signal) {
  const r = await fetch('/api/v1' + path, { method: 'PUT', body: blob, signal, credentials: 'same-origin',
    headers: { 'X-CSRF-Token': csrf, 'Content-Type': 'application/octet-stream' } });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401) window.dispatchEvent(new CustomEvent('auth-lost'));
  if (!r.ok) throw new ApiError(r.status, data);
  return data;
}

// multipart upload with progress (fetch cannot report upload progress);
// onXhr receives the request so the caller can abort() it
export function uploadWithProgress(path, form, onProgress, onXhr) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    if (onXhr) onXhr(x);
    x.onabort = () => { const e = new Error('已取消'); e.cancelled = true; reject(e); };
    x.open('POST', '/api/v1' + path);
    x.setRequestHeader('X-CSRF-Token', csrf);
    x.upload.onprogress = (e) => e.lengthComputable && onProgress && onProgress(e.loaded / e.total);
    x.onload = () => {
      let data = {};
      try { data = JSON.parse(x.responseText); } catch {}
      if (x.status === 401) window.dispatchEvent(new CustomEvent('auth-lost'));
      if (x.status >= 200 && x.status < 300) resolve(data); else reject(new ApiError(x.status, data));
    };
    x.onerror = () => reject(new Error('网络中断，上传失败'));
    x.send(form);
  });
}

export class ApiError extends Error {
  constructor(status, body) {
    super(body?.message || `HTTP ${status}`);
    this.status = status; this.code = body?.code; this.body = body;
  }
}

export async function api(path, { method = 'GET', body, form, headers = {}, raw = false } = {}) {
  const opt = { method, headers: { ...headers }, credentials: 'same-origin' };
  if (method !== 'GET') opt.headers['X-CSRF-Token'] = csrf;
  if (form) opt.body = form;
  else if (body !== undefined) { opt.body = JSON.stringify(body); opt.headers['Content-Type'] = 'application/json'; }
  const r = await fetch('/api/v1' + path, opt);
  if (raw) { if (!r.ok) throw new ApiError(r.status, await r.json().catch(() => ({}))); return r; }
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && !path.startsWith('/auth/') && !path.startsWith('/setup/')) {
    window.dispatchEvent(new CustomEvent('auth-lost'));
  }
  if (!r.ok) throw new ApiError(r.status, data);
  return data;
}
export const get = (p) => api(p);
export const post = (p, body) => api(p, { method: 'POST', body: body ?? {} });
export const put = (p, body) => api(p, { method: 'PUT', body });
export const del = (p) => api(p, { method: 'DELETE' });

export function uid() { return Math.random().toString(36).slice(2, 10); }

// ---------------------------------------------------------------- toasts --
const toastSubs = new Set();
export function toast(msg, kind = '') {
  const t = { id: uid(), msg, kind };
  toastSubs.forEach((f) => f(t));
}
export function toastErr(e) { toast(e?.message || String(e), 'err'); }

export function Toasts() {
  const [items, setItems] = useState([]);
  useEffect(() => {
    const f = (t) => {
      setItems((x) => [...x, t]);
      setTimeout(() => setItems((x) => x.filter((y) => y.id !== t.id)), t.kind === 'err' ? 7000 : 3500);
    };
    toastSubs.add(f); return () => toastSubs.delete(f);
  }, []);
  return html`<div class="toasts">${items.map((t) => html`<div class=${'toast ' + t.kind} key=${t.id}>${t.msg}</div>`)}</div>`;
}

// ---------------------------------------------------------------- hooks --
export function useApi(path, deps = []) {
  const [state, setState] = useState({ data: null, error: null, loading: true });
  const load = useCallback(async () => {
    if (!path) { setState({ data: null, error: null, loading: false }); return; }
    try { const d = await get(path); setState({ data: d, error: null, loading: false }); }
    catch (e) { setState((s) => ({ ...s, error: e, loading: false })); }
  }, [path]);
  useEffect(() => { load(); }, [load, ...deps]);
  return { ...state, reload: load, setData: (d) => setState((s) => ({ ...s, data: d })) };
}

export function useInterval(fn, ms) {
  const ref = useRef(fn); ref.current = fn;
  useEffect(() => { const t = setInterval(() => ref.current(), ms); return () => clearInterval(t); }, [ms]);
}

// ------------------------------------------------------------ components --
export function Btn({ onClick, kind = '', sm, disabled, children, title, type = 'button' }) {
  const [busy, setBusy] = useState(false);
  const click = async (e) => {
    if (!onClick || busy) return;
    const r = onClick(e);
    if (r && typeof r.then === 'function') {
      setBusy(true);
      try { await r; } catch (err) { toastErr(err); } finally { setBusy(false); }
    }
  };
  return html`<button type=${type} title=${title} class=${`btn ${kind} ${sm ? 'sm' : ''}`} disabled=${disabled || busy} onClick=${click}>
    ${busy && html`<span class="spin"></span>`}${children}</button>`;
}

export function Field({ label, hint, children, inline }) {
  return html`<div class=${'field' + (inline ? ' inline' : '')}>${label && html`<label>${label}</label>`}${children}${hint && html`<div class="hint">${hint}</div>`}</div>`;
}

export function Switch({ checked, onChange, label, disabled }) {
  return html`<label class="switch"><input type="checkbox" checked=${!!checked} disabled=${disabled}
    onChange=${(e) => onChange(e.target.checked)} /><span class="track"></span>${label && html`<span>${label}</span>`}</label>`;
}

export function TagInput({ value = [], onChange, placeholder = '输入后回车' }) {
  const [t, setT] = useState('');
  const add = () => {
    const parts = t.split(/[,，、\n]/).map((x) => x.trim()).filter(Boolean);
    if (parts.length) onChange([...new Set([...value, ...parts])]);
    setT('');
  };
  return html`<div class="tags">
    ${value.map((v) => html`<span class="tag">${v}<button onClick=${() => onChange(value.filter((x) => x !== v))}>×</button></span>`)}
    <input value=${t} placeholder=${placeholder} onInput=${(e) => setT(e.target.value)}
      onKeyDown=${(e) => { if (e.key === 'Enter') { e.preventDefault(); add(); } }} onBlur=${add} />
  </div>`;
}

export function Modal({ title, onClose, children, footer, wide }) {
  useEffect(() => {
    const k = (e) => e.key === 'Escape' && onClose && onClose();
    window.addEventListener('keydown', k); return () => window.removeEventListener('keydown', k);
  }, []);
  return html`<div class="modal-bg" onMouseDown=${(e) => e.target === e.currentTarget && onClose && onClose()}>
    <div class=${'modal' + (wide ? ' wide' : '')}>
      <header>${title}<button class="btn ghost sm x" onClick=${onClose}>✕</button></header>
      <div class="body">${children}</div>
      ${footer && html`<footer>${footer}</footer>`}
    </div></div>`;
}

export function confirmBox(message) { return window.confirm(message); }

const STATE_STYLE = {
  OFFLINE: ['b-plain', '未开播'], LIVE: ['b-ok b-live', '直播中'], RECORDING: ['b-err b-live', '录制中'],
  AUTH_REQUIRED: ['b-err', '需更新 Cookie'], PAUSED: ['', '已暂停'],
  WAITING_MATERIAL: ['b-info', '等待素材'], PLANNED: ['b-info', '已规划'], RENDERING: ['b-accent', '合成中'],
  QC: ['b-accent', '质检中'], GENERATING: ['b-accent', '生成标题封面'], UPLOADING: ['b-accent', '上传中'],
  PROCESSING: ['b-accent', '平台处理中'], QUEUED_UPLOAD: ['b-info', '排队等待上传'], SCHEDULED: ['b-ok', '已定时'], PUBLISHED: ['b-ok', '已公开'],
  READY_PRIVATE: ['b-ok', '已上传(私享)'], RETRY_WAIT: ['b-warn', '等待重试'], BLOCKED: ['b-err', '已阻断'],
  FAILED: ['b-err', '失败'], CANCELED: ['', '已取消'], UNKNOWN_REMOTE_RESULT: ['b-err', '远端结果待核对'],
  ok: ['b-ok', '正常'], unset: ['', '未设置'], invalid: ['b-err', '已失效'], unknown: ['b-warn', '待验证'],
  unauthorized: ['', '未授权'],
  critical: ['b-err', '严重'], error: ['b-err', '错误'], warning: ['b-warn', '警告'], info: ['b-info', '提示'],
  sent: ['b-ok', '已发送'], pending: ['b-info', '待发送'], failed: ['b-err', '发送失败'], skipped: ['', '已跳过'],
};
// A job in UPLOADING that has not sent a byte and sleeps until a later time is
// queued behind the per-day upload limit (or a disabled channel), not uploading.
export function jobState(j) {
  if (j.stage === 'UPLOADING' && !j.hold && !j.running && !j.video_id && j.next_run_at &&
      new Date(j.next_run_at).getTime() > Date.now() + 60000) return 'QUEUED_UPLOAD';
  return j.status;
}

export function Badge({ s, label }) {
  const [cls, txt] = STATE_STYLE[s] || ['', s];
  return html`<span class=${'badge ' + cls}>${label || txt}</span>`;
}

// ------------------------------------------------------------ formatting --
export const fmtTime = (iso) => {
  if (!iso) return '—';
  const d = new Date(iso);
  return d.toLocaleString('zh-CN', { hour12: false, timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
};
export const fmtAgo = (iso) => {
  if (!iso) return '—';
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return `${Math.max(0, Math.round(s))} 秒前`;
  if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.round(s / 3600)} 小时前`;
  return `${Math.round(s / 86400)} 天前`;
};
export const fmtDur = (us) => {
  if (us == null) return '—';
  const s = Math.round(us / 1e6);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = s % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(ss).padStart(2, '0')}` : `${m}:${String(ss).padStart(2, '0')}`;
};
export const fmtMin = (s) => (s == null ? '—' : `${(s / 60).toFixed(1)} 分钟`);
export const fmtBytes = (b) => {
  if (b == null) return '—';
  const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${b.toFixed(i ? 1 : 0)} ${u[i]}`;
};

// --------------------------------------------------------------- routing --
export function useHashRoute() {
  const parse = () => {
    const raw = location.hash.replace(/^#\/?/, '');
    const [path, qs] = raw.split('?');
    const parts = path.split('/').filter(Boolean);
    return { parts, query: Object.fromEntries(new URLSearchParams(qs || '')) };
  };
  const [r, setR] = useState(parse());
  useEffect(() => {
    const f = () => setR(parse());
    window.addEventListener('hashchange', f); return () => window.removeEventListener('hashchange', f);
  }, []);
  return r;
}
export const go = (path) => { location.hash = '#/' + path.replace(/^\//, ''); };
