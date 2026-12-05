// Renders every page of the SPA in Node with a tiny DOM shim and a fake API.
// Catches template mistakes and runtime errors without a browser.
// Run: node frontend/tests/ui_smoke.mjs
const errors = [];

class Node {
  constructor() { this.childNodes = []; this.parentNode = null; }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  get nextSibling() { const p = this.parentNode; if (!p) return null; const i = p.childNodes.indexOf(this); return p.childNodes[i + 1] || null; }
  get previousSibling() { const p = this.parentNode; if (!p) return null; const i = p.childNodes.indexOf(this); return p.childNodes[i - 1] || null; }
  appendChild(c) { return this.insertBefore(c, null); }
  insertBefore(c, ref) {
    if (c.nodeType === 11) { [...c.childNodes].forEach((x) => this.insertBefore(x, ref)); return c; }
    if (c.parentNode) c.parentNode.removeChild(c);
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i < 0) this.childNodes.push(c); else this.childNodes.splice(i, 0, c);
    c.parentNode = this; return c;
  }
  removeChild(c) { const i = this.childNodes.indexOf(c); if (i >= 0) this.childNodes.splice(i, 1); c.parentNode = null; return c; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  contains(n) { while (n) { if (n === this) return true; n = n.parentNode; } return false; }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(''); }
  set textContent(v) { this.childNodes = []; if (v) this.appendChild(new Text(String(v))); }
}
class Text extends Node {
  constructor(d) { super(); this.nodeType = 3; this.data = d; }
  get nodeValue() { return this.data; } set nodeValue(v) { this.data = v; }
  get textContent() { return this.data; }
}
class Element extends Node {
  constructor(tag, ns) {
    super(); this.nodeType = 1; this.localName = tag.toLowerCase(); this.tagName = tag.toUpperCase();
    this.namespaceURI = ns || 'http://www.w3.org/1999/xhtml'; this.attributes = {}; this._l = {};
    const st = {}; st.setProperty = (k, v) => { st[k] = v; }; st.removeProperty = (k) => { delete st[k]; };
    Object.defineProperty(st, 'cssText', { set(v) { st._css = v; }, get() { return st._css || ''; } });
    this.style = st; this.value = ''; this.checked = false;
  }
  get nodeName() { return this.tagName; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  hasAttribute(k) { return k in this.attributes; }
  addEventListener(t, f) { (this._l[t] ||= []).push(f); }
  removeEventListener(t, f) { this._l[t] = (this._l[t] || []).filter((x) => x !== f); }
  dispatchEvent() { return true; }
  focus() {} blur() {} click() {}
  get innerHTML() { return ''; } set innerHTML(v) { this.childNodes = []; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 960, height: 540 }; }
}
class Fragment extends Node { constructor() { super(); this.nodeType = 11; } }

const doc = new Element('#document');
doc.nodeType = 9;
doc.createElement = (t) => new Element(t);
doc.createElementNS = (ns, t) => new Element(t, ns);
doc.createTextNode = (d) => new Text(d);
doc.createDocumentFragment = () => new Fragment();
doc.createComment = () => new Text('');
const app = new Element('div'); app.id = 'app';
doc.getElementById = (id) => (id === 'app' ? app : null);
doc.body = new Element('body'); doc.body.appendChild(app);
doc.activeElement = null;

const listeners = {};
globalThis.document = doc;
globalThis.window = globalThis;
globalThis.addEventListener = (t, f) => { (listeners[t] ||= []).push(f); };
globalThis.removeEventListener = (t, f) => { listeners[t] = (listeners[t] || []).filter((x) => x !== f); };
globalThis.dispatchEvent = (e) => { (listeners[e.type] || []).forEach((f) => f(e)); return true; };
globalThis.CustomEvent = class { constructor(t, o) { this.type = t; this.detail = o?.detail; } };
globalThis.location = { hash: '' };
globalThis.ResizeObserver = class { constructor(f) { this.f = f; } observe() { this.f([{ contentRect: { width: 960 } }]); } disconnect() {} };
globalThis.EventSource = class { constructor() {} addEventListener() {} close() {} };
globalThis.confirm = () => true;
Object.defineProperty(globalThis, 'navigator', { value: { clipboard: { writeText() {} } }, configurable: true });
globalThis.URL.createObjectURL = () => 'blob:x';
globalThis.URL.revokeObjectURL = () => {};
globalThis.requestAnimationFrame = (f) => setTimeout(f, 0);
globalThis.cancelAnimationFrame = (t) => clearTimeout(t);
const origErr = console.error;
console.error = (...a) => { errors.push(a.map(String).join(' ')); origErr(...a); };
process.on('unhandledRejection', (e) => errors.push('unhandled: ' + (e?.stack || e)));

// ---------------------------------------------------------- fake API --
const now = new Date().toISOString();
const spec = {
  schema_version: 1, canvas: { width: 1920, height: 1080 }, background: { asset_id: 1, fit: 'cover', color: '#000000' },
  video: { source_width: 1080, source_height: 1920, crop_source_px: { x: 0, y: 0, w: 1080, h: 1920 }, x: 656, y: 0, width: 608, height: 1080, keep_aspect: true },
  stickers: [{ id: 's1', asset_id: 2, binding: 'video', rect: { x: 0.1, y: 0.8, w: 0.5, h: 0.1 }, opacity: 0.8, z_index: 21, visible: true, locked: false },
             { id: 's2', asset_id: 2, binding: 'canvas', rect: { x: 10, y: 10, w: 300, h: 200 }, opacity: 1, z_index: 22, visible: true, locked: false }],
  audio_policy: { boundary_fade_ms: 20, keep_stereo: true },
  thumbnail: { prompt: '', frame_source: 'video_crop', text_style: { position: 'left', font_size: 96, color: '#ffffff', stroke: '#000000', stroke_width: 6 } },
};
const source = { id: 1, platform: 'douyin', room_id: '123', url: 'https://live.douyin.com/123', display_name: '配信', note: '', tags: [],
  content_tags_ja: ['タッピング'], content_tags_en: ['tapping'], description: '', adapter: 'douyin_web', adapter_config: {}, cookie_set: true,
  cookie_status: 'ok', use_account: true, cookie_mode: 'anonymous', template_id: 1, channel_id: 1, enabled: true, state: 'RECORDING', check_interval_s: 60, last_check_at: now,
  next_check_at: now, last_live_at: now, last_error: null, live_info: { title: 'ASMR' }, vad_threshold: 0.5, qc_speech_ratio: 0.02, created_at: now };
const job = { id: 7, source_id: 1, source_name: '配信', channel_id: 1, channel_name: 'ch', stage: 'UPLOADING', hold: 'RETRY_WAIT', status: 'RETRY_WAIT',
  status_label: '等待重试', attempt: 1, replan_count: 1, next_run_at: now, progress: 0.4, running: true, error_code: 'network', error_message: 'drop',
  title: '【ASMR】タイトル', template_version_id: 2, manual_redo: false, planned_us: 3600e6, video_id: null, publish_at: null, created_at: now, updated_at: now };
const settings = {
  settings: {
    setup_completed: false, auto_run: true, auto_publication: false, global_pause: false,
    pipeline: { target_seconds: 3600, material_buffer_seconds: 3900, selection_tiers: [300, 120, 60], max_segments: 30, speech_pad_s: 0.7,
      decision_mode: 'rolling', shortfall_policy: 'wait', short_min_seconds: 1800, single_session: true, record_segment_seconds: 900, record_max_minutes: 0, record_daily_max_minutes: 180, max_pending_jobs: 2 },
    vad: { threshold: 0.5, neg_threshold_delta: 0.15, min_speech_ms: 90, min_silence_ms: 120 },
    shorts: { enabled: false, per_day: 2, clip_seconds: 18, lookback_days: 3, publish_slots: ['12:00', '18:00'] },
    encode: { preset: 'veryfast', crf: 21, fps: 30, gop: 60, audio_bitrate: '192k', threads: 0 },
    qc: { decode_check: 'full', duration_tolerance_s: 1, speech_windows: 20, window_s: 30, max_replans: 2 },
    retention: { unconsumed_days: 3, consumed_hours: 48, published_source_days: 3, intermediate_hours: 24, final_days: 3 },
    disk: { min_free_gb: 10, reserve_factor: 1.5, recording_mbps_estimate: 4 },
    retry: { max_attempts: 5, base_s: 30, max_backoff_s: 1800 },
    ai_text: { enabled: true, base_url: 'https://m.yaml.uk/v1', model: 'gpt-4o-mini', timeout_s: 60, daily_budget_usd: 2, daily_max_calls: 50, cost_per_call_usd: 0.01, prompt: 'p', prompt_version: 'v1' },
    ai_image: { enabled: true, adapter: 'openai_edit', base_url: 'https://m.yaml.uk/v1', model: 'gpt-image-1', size: '1536x1024', quality: 'medium', timeout_s: 180, daily_budget_usd: 3, daily_max_calls: 20, cost_per_call_usd: 0.07, prompt: 'p', prompt_version: 'v1' },
    title: { target_min: 70, target_max: 95, hard_limit: 100, similarity: 0.85, max_regenerations: 3, global_check: false, allow_no_talking_claim_when_qc_passes: true, fallback_templates: [] },
    mail: { enabled: false, recipients: [] },
    notify: { cooldown_min: 30, reminder_hours: 6, webhook_url: '', record_fail_threshold: 3 },
  },
  secrets: { ai_text_key: true, ai_image_key: false }, env: {},
};
const routes = {
  '/setup/status': { needs_admin: false, setup_completed: false },
  '/douyin/account': { status: 'ok', nickname: '小号', source: 'qr', expires_at: now, days_left: 2.5, logged_in_at: now, last_check_at: now, last_ok_at: now, last_error: null, cookie_keys: ['sessionid'], has_cookie: true },
  '/douyin/login': { state: 'none' },
  '/auth/me': { username: 'admin', csrf_token: 'x' },
  '/alerts': { items: [{ key: 'job_failed:job:7', kind: 'job_failed', kind_label: '任务失败', object_type: 'job', object_id: '7', object_name: '任务 #7',
    severity: 'error', summary: '失败', count: 2, active: true, acknowledged: false, first_at: now, last_at: now, resolved_at: null, suggestion: '重试', detail: { action: 'x' } }] },
  '/dashboard': { counts: { RENDERING: 1, BLOCKED: 1 }, published_today: 1, uploaded_today: 1, sources: [{ id: 1, name: '配信', state: 'RECORDING', enabled: true, cookie_status: 'ok', last_check_at: now, last_error: null, title: 't' }],
    running: [job], queue: [job], alerts: [{ key: 'k', kind: 'x', severity: 'warning', summary: 's', object_name: 'o', count: 1, last_at: now }],
    services: { scheduler: now }, flags: { auto_run: true, auto_publication: false, global_pause: false, setup_completed: false },
    resources: { cpu: 50, load: [1, 1, 1], cpus: 4, memory: { percent: 40, available_mb: 3000 }, disk: { percent: 50, free_gb: 100 } }, time: now },
  '/sources': { items: [source] },
  '/sources/1': source,
  '/sources/1/material': { stats: { coverage_us: 7200e6, usable_ge_min_us: 3000e6, sessions: 1, active_sessions: 1, usable_us: 3100e6 }, target_s: 3600, buffer_s: 3900, longest: [{ session_id: 1, start_s: 10, length_s: 600 }] },
  '/sources/1/sessions': { items: [{ id: 1, live_key: 'k', title: 't', status: 'active', started_at: now, ended_at: null, is_upload: false, speech_s: 100,
    files: [{ id: 1, run_no: 0, seq: 0, status: 'ok', vad_status: 'done', offset_s: 0, duration_s: 900, gap_before: false, width: 1080, height: 1920, error: null, url: '/x' }] }] },
  '/templates': { items: [{ id: 1, name: 'T', current_version_id: 2, archived: false, current_version: 2, spec, created_at: now }] },
  '/templates/1': { id: 1, name: 'T', current_version_id: 2, archived: false, current_version: 2, spec, created_at: now, versions: [{ id: 2, version: 2, note: '', created_at: now }, { id: 1, version: 1, note: '', created_at: now }] },
  '/assets': { items: [{ id: 1, kind: 'background', filename: 'bg', mime: 'image/png', width: 1920, height: 1080, size: 1, has_alpha: false, created_at: now, url: '/a/1' },
    { id: 2, kind: 'sticker', filename: 'st', mime: 'image/png', width: 300, height: 200, size: 1, has_alpha: true, created_at: now, url: '/a/2' }] },
  '/channels': { items: [{ id: 1, yt_channel_id: 'UC1', title: 'ch', auth_status: 'ok', authorized: true, confirmed: false, timezone: 'Asia/Shanghai',
    publish_mode: 'scheduled', publish_slots: ['20:00'], daily_limit: 1, category_id: '22', description_template: '', default_tags: [], notify_emails: [], enabled: true, last_error: null, created_at: now }],
    oauth: { client_id_set: true, client_secret_set: true, redirect_uri: 'https://2.yaml.uk/api/v1/oauth/youtube/callback', javascript_origin: 'https://2.yaml.uk' },
    brand: { app_name: 'ASMR Auto Publisher', operator: 'ASMR Auto Publisher', contact_email: '', intro: '', origin: 'https://2.yaml.uk', authorized_domain: 'yaml.uk', urls: { home: 'https://2.yaml.uk/home', privacy: 'https://2.yaml.uk/privacy', terms: 'https://2.yaml.uk/terms' }, settings: { app_name: '', operator: '', contact_email: '', intro: '' } } },
  '/settings': settings,
  '/ai/requests': { items: [{ id: 1, job_id: 7, kind: 'text', provider: 'p', model: 'm', prompt_version: 'v', request_id: 'r', status: 'ok', cost_usd: 0.01, latency_ms: 5, error: null, created_at: now }], spend_24h: { text: 0.01 } },
  '/settings/mail': { enabled: false, host: '', port: 465, security: 'ssl', username: '', from_addr: '', from_name: 'x', recipients: [], timeout_s: 20, password_set: false, password_masked: '' },
  '/notifications': { items: [{ id: 1, kind: 'alert', severity: 'error', subject: 's', status: 'failed', attempts: 2, recipients: [], last_error: 'e', sent_at: null, created_at: now, body: 'b' }] },
  '/system/health': { database: true, ffmpeg: true, vad_model: true, services: { scheduler: { at: now, age_s: 5 } }, oauth_configured: true, mail_configured: false, public_base_url: 'https://2.yaml.uk', oauth_redirect_uri: 'x' },
  '/system/diagnostics': { time: now, cpu: { count: 4, model: 'x', load: [1] }, memory: { total_mb: 8000, available_mb: 4000 }, disk: { total_gb: 100, free_gb: 50 },
    data_dir_write: { write_mb_s: 300 }, ffmpeg: 'ffmpeg 6', encoders: { libx264: true }, network: { 'live.douyin.com': { ok: true, ms: 20 } },
    benchmark: { seconds: 120, elapsed_s: 60, speed_x: 2, peak_rss_mb: 300, output_mbps: 4, vad_speed_x: 60 } },
  '/audit': { items: [{ actor: 'admin', object_type: 'job', object_id: '7', action: 'retry', diff: {}, at: now }] },
  '/jobs/7': { ...job, steps: [{ stage: 'UPLOADING', status: 'retry', attempt: 0, started_at: now, finished_at: now, duration_s: 3, error: 'drop', note: null }],
    reservations: [{ session_id: 1, start_s: 1, end_s: 2, length_s: 1, order: 0, state: 'consumed' }],
    qc_report: { technical: { ok: true, problems: [], width: 1920, height: 1080, fps: 30, duration_us: 3600e6, expected_us: 3600e6, av_diff_ms: 10, acodec: 'aac', sample_rate: 48000, channels: 2, size: 1e9 },
      speech: { speech_ratio: 0.001, max_ratio: 0.02, windows: [{}, {}] } },
    metadata: { title: '【ASMR】タイトル', title_source: 'ai', description: 'd', tags: ['a'], thumbnail: { method: 'ai', width: 1280, height: 720, bytes: 100000, ai_error: '', frame: { output_time_us: 1e6, session_id: 1, session_time_us: 2e6 } } },
    material: null, publication: { status: 'uploading', video_id: null, confirmed_offset: 100, file_size: 1000, thumbnail_set: false, privacy: null, publish_at: null, published_at: null, remote_status: {}, url: null },
    has_video: true, has_thumbnail: true, config_snapshot: {} },
  '/uploads': { settings: { channel_id: 1, template_id: 1, use_template: true, remove_speech: false, title_mode: 'ai', content_tags_ja: ['耳かき'],
      content_tags_en: [], description: '', per_day: 2, publish_slots: ['12:00', '20:00'], privacy: 'scheduled', delete_after_publish: true,
      min_piece_seconds: 3, min_total_seconds: 30 },
    channels: [{ id: 1, title: 'ch', enabled: true, auth_status: 'ok', publish_mode: 'public' }], templates: [{ id: 1, name: 'T', width: 1920, height: 1080 }],
    items: [
      { id: 5, filename: '夜.mp4', created_at: now, duration_s: 600, width: 1080, height: 1920, size: 1e8, file_ok: true, file_deleted: false, state: 'idle', job: null, publish: null, attempts: 0, template_id: null, template_name: 'T', template_source: 'default' },
      { id: 6, filename: '朝.mp4', created_at: now, duration_s: 60, width: 1920, height: 1080, size: 1e7, file_ok: true, file_deleted: false, state: 'publishing',
        job: { ...job, kind: 'upload' }, publish: { use_template: true, remove_speech: true, privacy: 'scheduled', per_day: 1, publish_slots: ['20:00'] }, attempts: 1 },
      { id: 7, filename: '昼.mp4', created_at: now, duration_s: 300, width: 1920, height: 1080, size: 1e7, file_ok: true, file_deleted: false, state: 'merging', job: null, publish: null, attempts: 0, template_name: null, template_source: '' }],
    merges: [{ id: 1, title: '昼（合并2个）.mp4', names: ['昼.mp4', '夕.mp4'], count: 2, status: 'merging', progress: 0.3, error: null, item_id: null, created_at: now },
      { id: 2, title: 'x.mp4', names: ['a', 'b'], count: 2, status: 'failed', progress: 0, error: 'ffmpeg exited 1', item_id: null, created_at: now }],
    effective_channel_id: 1, channel_auto: false, channel_mode: 'public', auto_publication: false, ai_ready: false, default_template: { id: 1, name: 'T' }, auto_run: false,
    library_shorts: { enabled: true, per_day: 2, clip_seconds: 18, template_id: null, channel_id: null, publish_slots: ['12:00'], remove_speech: true },
    library_shorts_jobs: [{ ...job, kind: 'short' }],
    downloads: [{ id: 1, url: 'https://example.com/a.mp4', status: 'downloading', progress: 0.4, title: '', downloaded_bytes: 4e7, total_bytes: 1e8, error: null, item_id: null, created_at: now }] },
  '/system/update': { current: '2.3.0', latest: { ok: true, version: '2.4.0', date: '2026-11-01', notes: '新功能', mirror: 'https://m.example' },
    update_available: true, requested: false, status: { state: 'done', from: '2.2', to: '2.3.0', at: now, message: 'ok' }, log: ['line'],
    updater_ok: true, mirrors: ['https://m.example', 'https://b.example'] },
};
globalThis.fetch = async (url, opt = {}) => {
  const path = url.replace('/api/v1', '').split('?')[0];
  let body = routes[path];
  if (path.startsWith('/jobs') && !path.startsWith('/jobs/7')) body = { items: [job], total: 1, page: 1, size: 20 };
  if (path.endsWith('/latest-frame')) {
    return { ok: true, status: 200, headers: { get: (k) => ({ 'X-Source-Width': '1080', 'X-Source-Height': '1920' }[k]) }, blob: async () => ({}), json: async () => ({}) };
  }
  if (body === undefined) { errors.push('unmocked API ' + (opt.method || 'GET') + ' ' + path); body = {}; }
  return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(body)), headers: { get: () => null } };
};

const tick = (ms = 30) => new Promise((r) => setTimeout(r, ms));
await import('../js/app.js');
await tick(100);
const pages = ['dashboard', 'sources', 'sources/1', 'templates', 'templates/1', 'jobs/7', 'ai', 'channels?oauth=ok', 'alerts',
  'system/production', 'system/storage', 'system/mail', 'system/diagnostics', 'system/audit', 'system/account', 'uploads', 'system/update'];
const expect = { uploads: '合并任务', 'system/update': '一键更新到 v2.4.0', dashboard: 'YouTube Shorts', sources: '添加直播源', 'sources/1': '录制连接', templates: '新建模板', 'templates/1': '贴纸库',
  'jobs/7': '选段清单', ai: '标题规则', 'channels?oauth=ok': '应用隐私权政策链接', alerts: '异常中心', 'system/production': '语音检测', 'system/storage': '磁盘保护',
  'system/mail': 'SMTP 设置', 'system/diagnostics': '基准', 'system/audit': '操作记录', 'system/account': '修改管理员密码' };
let failed = 0;
for (const p of pages) {
  const before = errors.length;
  location.hash = '#/' + p;
  dispatchEvent(new CustomEvent('hashchange'));
  await tick(120);
  const text = app.textContent;
  const ok = text.includes(expect[p]) && errors.length === before;
  if (!ok) { failed++; console.log(`FAIL ${p}: expected "${expect[p]}"`, errors.slice(before)); }
  else console.log(`ok   ${p} (${text.length} chars)`);
}
if (errors.length) console.log('errors:', errors);
process.exit(failed || errors.length ? 1 : 0);
