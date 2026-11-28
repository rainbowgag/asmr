import { html, useState, useEffect, api, get, post, put, Btn, Field, Switch, TagInput, useApi, fmtTime, toast, toastErr } from '../lib.js';

// Cover reference image: sent to the image AI together with the video screenshot
function RefImage({ cfg, setCfg, onSave }) {
  const assets = useApi('/assets');
  const ref = (assets.data?.items || []).find((a) => a.id === cfg.reference_asset_id);
  const upload = async (e) => {
    const f = e.target.files[0]; e.target.value = '';
    if (!f) return;
    const fd = new FormData(); fd.append('file', f); fd.append('kind', 'cover_ref');
    try {
      const a = await api('/assets', { method: 'POST', form: fd });
      const next = { ...cfg, reference_asset_id: a.id };
      setCfg(next); await onSave(next); assets.reload(); toast('参考图已保存', 'ok');
    } catch (err) { toastErr(err); }
  };
  const clear = async () => { const next = { ...cfg, reference_asset_id: null }; setCfg(next); await onSave(next); toast('已移除参考图', 'ok'); };
  return html`<${Field} label="封面参考图（可选）" hint="生成封面时，图1 = 视频截图，图2 = 这张参考图，两张一起和下面的提示词发给 AI；提示词里可以用“图1”“图2”来指代。需要接口类型为“OpenAI 图片编辑”或“异步任务接口”。">
    <div class="row" style="gap:12px;align-items:center">
      ${ref ? html`<img src=${ref.url} style="height:72px;max-width:160px;object-fit:contain;border-radius:6px;background:var(--panel-2)" />`
        : html`<span class="muted small">${cfg.reference_asset_id ? '参考图文件不存在' : '未设置'}</span>`}
      <label class="btn sm">${ref ? '更换' : '上传参考图'}<input type="file" accept="image/png,image/jpeg,image/webp" hidden onChange=${upload} /></label>
      ${cfg.reference_asset_id && html`<${Btn} sm kind="ghost" onClick=${clear}>移除<//>`}
    </div><//>`;
}

function KeyInput({ name, isSet }) {
  const [v, setV] = useState('');
  const save = async () => { await put('/secrets', { name, value: v }); setV(''); toast('密钥已加密保存', 'ok'); };
  return html`<div class="row"><input type="password" style="flex:1" placeholder=${isSet ? '已设置（输入新值可替换）' : 'sk-...'} value=${v}
    onInput=${(e) => setV(e.target.value)} autocomplete="off" /><${Btn} disabled=${!v} onClick=${save}>保存密钥<//></div>`;
}

// Self-hosted Qwen-Image (ComfyUI wrapper): Base URL is the site root, e.g. https://api.yuan-mo.com
function QwenFields({ c, set }) {
  const q = { steps: 25, cfg: 1.0, resolution: 1024, seed: 0, negative_prompt: '', ...(c.qwen || {}) };
  const setQ = (k, v) => set('qwen', { ...q, [k]: v });
  return html`<div class="notice info small" style="margin-bottom:8px">Qwen-Image：Base URL 填网站根地址（例如 https://api.yuan-mo.com，不要加 /v1），
      模型填 .gguf 文件名或留默认；不需要 API 密钥。生图在你自己的电脑上跑，电脑关机或 frpc 没运行时会自动改用本地截图封面。
      输出图的比例跟随视频截图（图1），最后统一裁成封面尺寸。8 GB 显卡实测：只有视频截图时每张约 5 分钟，再加封面参考图约 23 分钟（系统最多等 45 分钟）；“单次估算费用”可以填 0。</div>
    <div class="fields-3">
      <${Field} label="步数 steps" hint="默认 25，越大越慢"><input type="number" min="1" max="100" value=${q.steps} onInput=${(e) => setQ('steps', +e.target.value)} /><//>
      <${Field} label="分辨率 resolution" hint="默认 1024；8 GB 显存不建议超过 1328"><input type="number" min="256" max="2048" step="16" value=${q.resolution} onInput=${(e) => setQ('resolution', +e.target.value)} /><//>
      <${Field} label="CFG"><input type="number" step="0.1" min="0" max="20" value=${q.cfg} onInput=${(e) => setQ('cfg', +e.target.value)} /><//>
      <${Field} label="种子 seed" hint="0 = 每次随机"><input type="number" min="0" value=${q.seed} onInput=${(e) => setQ('seed', +e.target.value)} /><//>
    </div>
    <${Field} label="反向提示词（可选）"><input value=${q.negative_prompt} onInput=${(e) => setQ('negative_prompt', e.target.value)} /><//>`;
}

// 火山方舟 Seedream: picking it fills in the Ark address, a Seedream model and a 16:9 size
const ARK_BASE = 'https://ark.cn-beijing.volces.com/api/v3';
const ARK_MODEL = 'doubao-seedream-5-0-flash-260915';
const ARK_TEXT_MODEL = 'doubao-seed-2-0-mini-260428';     // titles: fast; doubao-seed-2-1-pro-… writes better, a bit slower
const arkDefaults = (c) => ({ base_url: ARK_BASE, size: '2560x1440',
  model: /^(doubao-seedream|ep-)/.test(c.model || '') ? c.model : ARK_MODEL });

function ArkNotice() {
  return html`<div class="notice info small" style="margin-bottom:8px">火山方舟 Seedream：API 密钥在火山方舟控制台“API Key 管理”里点“查看”复制（列表里的 apikey-2026… 只是名字，不是密钥）。
      模型要先在控制台“开通管理”里开通，模型名以控制台显示的 Model ID 为准（例如 ${ARK_MODEL}），也可以填推理接入点 ep-…。
      视频截图（图1）和封面参考图（图2）会一起发过去；尺寸建议 16:9，例如 2560x1440（总像素不能低于 1280x720）。每张约 10–30 秒，默认不加“AI 生成”水印。</div>`;
}

// Try the cover prompt in the box on a real recording screenshot before saving it for good
function CoverPreview({ prompt, onSave }) {
  const sources = useApi('/sources');
  const [from, setFrom] = useState('');
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState(null);
  const go = async () => {
    setBusy(true); setRes(null);
    try {
      await onSave();
      const body = { prompt };
      if (from === 'library') body.library = true; else if (from) body.source_id = +from;
      setRes({ ok: true, ...(await post('/ai/cover-preview', body)) });
    } catch (e) { setRes({ ok: false, error: e.message }); }
    setBusy(false);
  };
  const img = (src, label) => html`<div style="flex:1;min-width:220px"><div class="muted small" style="margin-bottom:4px">${label}</div>
    <a href=${src} target="_blank"><img src=${src} style="width:100%;border-radius:6px;background:var(--panel-2)" /></a></div>`;
  return html`<div class="card" style="background:var(--panel-2);margin:8px 0 12px">
    <div class="row" style="gap:10px;align-items:center;flex-wrap:wrap">
      <b>验证提示词</b><span class="muted small">用下面选的录像截一张图，按当前框里的提示词实际生成一次封面（会消耗一次生图调用）</span>
      <span class="spacer"></span>
      <select value=${from} onChange=${(e) => setFrom(e.target.value)} style="width:auto">
        <option value="">截图来源：最新的视频</option>
        ${(sources.data?.items || []).map((s) => html`<option value=${s.id}>${s.display_name || s.room_id}</option>`)}
        <option value="library">本地素材库</option></select>
      <${Btn} kind="primary" disabled=${busy || !prompt} onClick=${go}>${busy ? '正在生成…（官方接口约 10–90 秒，自建 Qwen 约 5–25 分钟，请停留在本页）' : '保存并预览封面'}<//>
    </div>
    ${res && !res.ok && html`<div class="notice err" style="margin-top:10px">${res.error}</div>`}
    ${res && res.ok && html`<div style="margin-top:10px">
      <div class="row" style="gap:12px;flex-wrap:wrap;align-items:flex-start">
        ${img(res.screenshot, '图1：视频截图')}${img(res.ai_image, 'AI 生成的画面' + (res.used_reference ? '（用了参考图）' : ''))}${img(res.cover, '最终封面')}</div>
      <div class="muted small" style="margin-top:6px">耗时 ${(res.latency_ms / 1000).toFixed(1)} 秒 · 实际发给 AI 的提示词：${res.prompt_sent}</div></div>`}
  </div>`;
}

function ProviderCard({ kind, cfg, setCfg, secrets, onSave }) {
  const isImg = kind === 'image';
  const [test, setTest] = useState(null);
  const c = cfg; const set = (k, v) => setCfg({ ...c, [k]: v });
  const doTest = async () => {
    setTest(null);
    try { await onSave(); setTest({ ok: true, ...(await post('/ai/test', { kind })) }); }
    catch (e) { setTest({ ok: false, error: e.message }); }
  };
  return html`<div class="card"><h2>${isImg ? '图片接口（封面）' : '文字接口（标题）'}<span class="spacer"></span><${Switch} checked=${c.enabled} onChange=${(v) => set('enabled', v)} label="启用" /></h2>
    <div class="fields-2">
      <${Field} label="Base URL" hint=${'可填中转面板生成的链接，或官方 / 第三方 API 地址' + (isImg ? '' : `；火山方舟（豆包）填 ${ARK_BASE}，模型如 ${ARK_TEXT_MODEL}`)}><input value=${c.base_url} onInput=${(e) => set('base_url', e.target.value)} /><//>
      <${Field} label="模型"><input value=${c.model} onInput=${(e) => set('model', e.target.value)} placeholder=${isImg ? 'gpt-image-2' : 'gpt-4o-mini'} /><//>
    </div>
    ${isImg && html`<div class="fields-3">
      <${Field} label="接口类型" hint="必须支持用截图作为参考图"><select value=${c.adapter} onChange=${(e) => (e.target.value === 'ark_seedream'
          ? setCfg({ ...c, adapter: 'ark_seedream', ...arkDefaults(c) }) : set('adapter', e.target.value))}>
        <option value="openai_edit">OpenAI 图片编辑（参考图）</option><option value="ark_seedream">火山方舟 Seedream（豆包生图）</option>
        <option value="async_json">异步任务接口</option>
        <option value="qwen_comfy">Qwen-Image（自建 ComfyUI 接口）</option><option value="openai_generate">纯文生图（不推荐）</option></select><//>
      ${c.adapter !== 'qwen_comfy' && html`<${Field} label="尺寸"><input value=${c.size} onInput=${(e) => set('size', e.target.value)} /><//>
      ${c.adapter !== 'ark_seedream' && html`<${Field} label="质量"><input value=${c.quality} onInput=${(e) => set('quality', e.target.value)} /><//>`}`}
    </div>`}
    ${isImg && c.adapter === 'ark_seedream' && html`<${ArkNotice} />`}
    ${isImg && c.adapter === 'qwen_comfy' && html`<${QwenFields} c=${c} set=${set} />`}
    <${Field} label="API 密钥" hint="加密保存，不会出现在页面、日志或邮件中"><${KeyInput} name=${isImg ? 'ai_image_key' : 'ai_text_key'} isSet=${secrets[isImg ? 'ai_image_key' : 'ai_text_key']} /><//>
    <div class="fields-3">
      <${Field} label="每日预算（美元）"><input type="number" step="0.1" value=${c.daily_budget_usd} onInput=${(e) => set('daily_budget_usd', +e.target.value)} /><//>
      <${Field} label="每日最多调用次数"><input type="number" value=${c.daily_max_calls} onInput=${(e) => set('daily_max_calls', +e.target.value)} /><//>
      <${Field} label="单次估算费用（美元）" hint="用于预算控制"><input type="number" step="0.001" value=${c.cost_per_call_usd} onInput=${(e) => set('cost_per_call_usd', +e.target.value)} /><//>
    </div>
    ${isImg && html`<${RefImage} cfg=${c} setCfg=${setCfg} onSave=${onSave} />`}
    <${Field} label=${isImg ? '封面提示词' : '标题提示词'} hint=${isImg ? '封面画面和封面上的文字完全由这里的提示词决定（想要什么文字、写在哪、什么风格都写进提示词；不要文字就写“不要任何文字”），系统不附加任何内部提示词，也不再另外叠加文字。可用变量：{content_tags} {duration_minutes} {title_ja}；模板里可单独覆盖' : '可用变量：{content_tags} {duration_minutes} {source_description} {target_min} {target_max} {hard_limit} {no_talking_note}'}>
      <textarea style="min-height:140px" value=${c.prompt} onInput=${(e) => set('prompt', e.target.value)} /><//>
    ${isImg && html`<${CoverPreview} prompt=${c.prompt} onSave=${onSave} />`}
    ${isImg && html`<div class="fields-2" style="align-items:start">
      <${Field} label="封面备用提示词" hint="上面的封面提示词连续在不同截图上失败后才用它（比如截图一直被接口拒绝）：同样附带最清晰的截图和参考图，只换成这段提示词。留空则直接用本地备用封面。可用变量同上">
        <textarea style="min-height:110px" value=${c.fallback_prompt ?? ''} onInput=${(e) => set('fallback_prompt', e.target.value)} /><//>
      <${Field} label="换帧重试次数" hint="封面生成失败时，每次换视频里另一帧截图重新生成，最多这么多次（1–10），之后改用备用提示词">
        <input type="number" min="1" max="10" value=${c.frame_attempts ?? 5} onInput=${(e) => set('frame_attempts', Math.max(1, Math.min(10, +e.target.value || 5)))} /><//>
    </div>`}
    <div class="fields-2">
      <${Field} label="提示词版本号" hint="修改提示词后建议更新，便于在调用记录里区分"><input value=${c.prompt_version} onInput=${(e) => set('prompt_version', e.target.value)} /><//>
      <${Field} label="超时（秒）"><input type="number" value=${c.timeout_s} onInput=${(e) => set('timeout_s', +e.target.value)} /><//>
    </div>
    <div class="row"><${Btn} kind="primary" onClick=${async () => { await onSave(); toast('已保存', 'ok'); }}>保存<//><${Btn} onClick=${doTest}>保存并测试能力<//></div>
    ${test && html`<div class=${'notice ' + (test.ok ? 'ok' : 'err')} style="margin-top:10px">${test.ok ? `测试通过 · ${test.latency_ms} ms${test.size ? ' · 输出 ' + test.size : ''}${test.sample ? ' · ' + JSON.stringify(test.sample) : ''}` : test.error}</div>`}
  </div>`;
}

const PRESETS = [
  { id: 'relay', label: '中转面板生成的链接', base_url: '', keyHint: '中转链接已保存密钥时随便填（例如 relay）；没保存就填真实密钥',
    hint: '在美国中转面板 https://m.yaml.uk:18443/panel/ 生成后复制过来，形如 https://m.yaml.uk:18443/r/xxxx' },
  { id: 'direct', label: '普通 API（官方或第三方，填地址和密钥）', base_url: '', keyHint: '填服务商给的 API 密钥（sk-...）',
    hint: '填服务商给的接口地址，一般以 /v1 结尾，例如 https://api.xxx.com/v1。注意：香港服务器不能直连 OpenAI 官方' },
  { id: 'ark', label: '火山方舟（豆包，文字和生图都可以）', base_url: ARK_BASE,
    keyHint: '填火山方舟控制台“API Key 管理”里点“查看”复制的密钥（ark-…）',
    hint: `会自动填好地址和模型。文字推荐 ${ARK_TEXT_MODEL}（约 5 秒）或 doubao-seed-2-1-pro-260915（更好，约 8 秒）；生图推荐 ${ARK_MODEL}。模型需先在控制台“开通管理”里开通` },
  { id: 'openai', label: 'OpenAI 官方（经美国中转，旧地址）', base_url: 'https://m.yaml.uk:18443/v1', keyHint: '填 OpenAI 自己的密钥（sk-...）',
    hint: '直通 OpenAI 官方，只认香港服务器的 IP' },
];

function SwitchApi({ text, img, onDone }) {
  const [kind, setKind] = useState('image');
  const cur = kind === 'image' ? img : text;
  const blank = (k) => ({ preset: 'relay', base_url: '', model: k === 'image' ? 'gpt-image-2' : 'gpt-4o-mini', api_key: '',
    adapter: 'openai_edit', size: (k === 'image' ? img.size : null) || '1536x1024' });
  const [f, setF] = useState(blank('image'));
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState(null);
  const switchKind = (k) => { setKind(k); setF(blank(k)); setRes(null); };
  const pick = (id) => {
    const p = PRESETS.find((x) => x.id === id);
    if (id !== 'ark') { setF({ ...f, preset: id, base_url: p.base_url }); return; }
    setF(kind === 'image' ? { ...f, preset: 'ark', adapter: 'ark_seedream', ...arkDefaults(f) }
      : { ...f, preset: 'ark', base_url: ARK_BASE, model: /^(doubao-seed-|ep-)/.test(f.model) ? f.model : ARK_TEXT_MODEL });
  };
  const go = async () => {
    setBusy(true); setRes(null);
    try {
      const body = { base_url: f.base_url.trim(), model: f.model.trim(), api_key: f.api_key || null };
      if (kind === 'image') Object.assign(body, { adapter: f.adapter, size: f.size });
      const r = await post(`/ai/${kind}/switch`, body);
      setRes({ ok: true, msg: `测试通过（${(r.latency_ms / 1000).toFixed(1)} 秒${r.size ? '，输出 ' + r.size : ''}），已切换到新接口。` });
      setF({ ...f, api_key: '' }); onDone();
    } catch (e) { setRes({ ok: false, msg: e.message }); }
    setBusy(false);
  };
  const p = PRESETS.find((x) => x.id === f.preset);
  return html`<div class="card"><h2>更换 AI 接口<span class="spacer"></span>
      <${Btn} sm kind=${kind === 'image' ? 'primary' : ''} onClick=${() => switchKind('image')}>生图（封面）<//>
      <${Btn} sm kind=${kind === 'text' ? 'primary' : ''} onClick=${() => switchKind('text')}>文字（标题）<//></h2>
    <div class="muted small" style="margin-bottom:10px">当前${kind === 'image' ? '生图' : '文字'}接口：<b>${cur.base_url}</b> · 模型 <b>${cur.model}</b>。
      新接口会先实际调用一次${kind === 'image' ? '（生成一张测试图，约 20–60 秒）' : ''}，成功了才切换；失败的话原来的接口照常使用。</div>
    <div class="fields-2">
      <${Field} label="接口来源" hint=${p.hint}><select value=${f.preset} onChange=${(e) => pick(e.target.value)}>
        ${PRESETS.map((x) => html`<option value=${x.id}>${x.label}</option>`)}</select><//>
      <${Field} label=${f.preset === 'relay' ? '中转链接' : '接口地址'}><input value=${f.base_url}
        placeholder=${f.preset === 'relay' ? 'https://m.yaml.uk:18443/r/xxxx' : 'https://api.xxx.com/v1'} onInput=${(e) => setF({ ...f, base_url: e.target.value })} /><//>
      <${Field} label="模型名"><input value=${f.model} onInput=${(e) => setF({ ...f, model: e.target.value })} /><//>
      <${Field} label="API 密钥" hint=${p.keyHint + '；留空则沿用当前密钥'}><input type="password" autocomplete="new-password" value=${f.api_key}
        placeholder=${f.preset === 'ark' ? 'ark-...' : 'sk-...'} onInput=${(e) => setF({ ...f, api_key: e.target.value })} /><//>
      ${kind === 'image' && html`
        <${Field} label="参考图" hint="封面要参考视频截图；服务商不支持图片编辑时选“只用文字生成”"><select value=${f.adapter} onChange=${(e) => setF(e.target.value === 'ark_seedream'
          ? { ...f, adapter: 'ark_seedream', preset: 'ark', ...arkDefaults(f) } : { ...f, adapter: e.target.value })}>
          <option value="openai_edit">支持参考图（推荐）</option><option value="ark_seedream">火山方舟 Seedream（豆包生图）</option><option value="qwen_comfy">Qwen-Image（自建 ComfyUI 接口，无需密钥）</option>
          <option value="openai_generate">只用文字生成</option></select><//>
        <${Field} label="尺寸"><input value=${f.size} onInput=${(e) => setF({ ...f, size: e.target.value })} /><//>`}
    </div>
    <${Btn} kind="primary" disabled=${busy || !f.base_url || !f.model} onClick=${go}>${busy ? '正在测试…' : '测试并切换'}<//>
    ${res && html`<div class=${'notice ' + (res.ok ? 'ok' : 'err')} style="margin-top:10px">${res.msg}</div>`}
  </div>`;
}

export function AISettings() {
  const st = useApi('/settings');
  const reqs = useApi('/ai/requests');
  const [text, setText] = useState(null);
  const [img, setImg] = useState(null);
  const [title, setTitle] = useState(null);
  const [shorts, setShorts] = useState(null);
  useEffect(() => { if (st.data) { setText(st.data.settings.ai_text); setImg(st.data.settings.ai_image); setTitle(st.data.settings.title); setShorts(st.data.settings.shorts); } }, [st.data]);
  if (!text) return html`<div class="muted">加载中…</div>`;
  const secrets = st.data.secrets;
  return html`
    <div class="topbar"><h1>AI 设置</h1></div>
    <div class="notice info">AI 失败、超预算或未配置时，系统会自动使用本地标题模板和本地截图封面，任务不会卡住。</div>
    <${SwitchApi} text=${text} img=${img} onDone=${() => st.reload()} />
    <div class="grid g2">
      <${ProviderCard} kind="text" cfg=${text} setCfg=${setText} secrets=${secrets} onSave=${() => put('/settings/ai_text', text)} />
      <${ProviderCard} kind="image" cfg=${img} setCfg=${setImg} secrets=${secrets} onSave=${(next) => put('/settings/ai_image', next && next.base_url !== undefined ? next : img)} />
    </div>
    <div class="card"><h2>标题规则</h2>
      <div class="notice info small" style="margin-bottom:10px">标题写成什么语言、用什么文字，全部由上面的“标题提示词”（Shorts 由下面的“Shorts 标题提示词”）决定。
        告诉 YouTube 的视频语言按生成的标题自动判断；AI 失败时的内置备用标题跟随这个频道最近一条标题的语言（日文或中文）。
        中文标题比日文短，写中文标题时建议把下面的字数调小（例如最短 15、目标 30–60）。</div>
      <div class="fields-3">
        <${Field} label="最短（字符）" hint="短于这个的 AI 标题会被拒绝"><input type="number" value=${title.min_len} onInput=${(e) => setTitle({ ...title, min_len: +e.target.value })} /><//>
        <${Field} label="目标最短（字符）"><input type="number" value=${title.target_min} onInput=${(e) => setTitle({ ...title, target_min: +e.target.value })} /><//>
        <${Field} label="目标最长（字符）"><input type="number" value=${title.target_max} onInput=${(e) => setTitle({ ...title, target_max: +e.target.value })} /><//>
        <${Field} label="硬上限"><input type="number" value=${title.hard_limit} onInput=${(e) => setTitle({ ...title, hard_limit: +e.target.value })} /><//>
        <${Field} label="相似度阈值" hint="字符 n-gram 相似度，超过即视为重复"><input type="number" step="0.01" value=${title.similarity} onInput=${(e) => setTitle({ ...title, similarity: +e.target.value })} /><//>
        <${Field} label="最多重新生成次数"><input type="number" value=${title.max_regenerations} onInput=${(e) => setTitle({ ...title, max_regenerations: +e.target.value })} /><//>      </div>
      <div class="row" style="gap:24px;margin-bottom:12px">
        <${Switch} checked=${title.global_check} onChange=${(v) => setTitle({ ...title, global_check: v })} label="跨频道全局查重" />
        <${Switch} checked=${title.allow_no_talking_claim_when_qc_passes} onChange=${(v) => setTitle({ ...title, allow_no_talking_claim_when_qc_passes: v })} label="质检确认无讲话时允许使用「囁きなし / No Talking」" />
      </div>
      <${Field} label="备用标题模板（每行一个）" hint="AI 不可用或标题都不合格时使用。可用 {tags_ja} {tags_en} {minutes} {n}；留空使用内置模板（语言跟随标题提示词，例如写了“标题为英文”就用英文模板；没写时跟随最近的标题）">
        <textarea value=${(title.fallback_templates || []).join('\n')} onInput=${(e) => setTitle({ ...title, fallback_templates: e.target.value.split('\n').map((x) => x.trim()).filter(Boolean) })} /><//>
      ${shorts && html`<h3 style="margin:16px 0 8px">Shorts 标题</h3>
      <div class="fields-3">
        <${Field} label="Shorts 目标最短（字符）"><input type="number" value=${shorts.title_target_min} onInput=${(e) => setShorts({ ...shorts, title_target_min: +e.target.value })} /><//>
        <${Field} label="Shorts 目标最长（字符）"><input type="number" value=${shorts.title_target_max} onInput=${(e) => setShorts({ ...shorts, title_target_max: +e.target.value })} /><//>
      </div>
      <${Field} label="Shorts 标题提示词（可留空）" hint="留空（推荐）：Shorts 沿用上面文字接口里的标题提示词，语言和风格一致，只自动改成 Shorts 的长度。只有想让 Shorts 用完全不同的写法时才填写。可用变量：{clip_seconds} {content_tags} {source_description} {target_min} {target_max} {hard_limit} {no_talking_note}">
        <textarea style="min-height:110px" value=${shorts.title_prompt} placeholder="留空：沿用上面的标题提示词" onInput=${(e) => setShorts({ ...shorts, title_prompt: e.target.value })} /><//>`}
      <${Btn} kind="primary" onClick=${async () => { await put('/settings/title', title); if (shorts) await put('/settings/shorts', shorts); toast('已保存', 'ok'); }}>保存标题规则<//>
    </div>
    <div class="card"><h2>调用记录<span class="spacer"></span>${reqs.data && html`<span class="muted small">近 24 小时：文字 $${(reqs.data.spend_24h.text || 0).toFixed(2)} · 图片 $${(reqs.data.spend_24h.image || 0).toFixed(2)}</span>`}</h2>
      ${!reqs.data ? '加载中…' : reqs.data.items.length === 0 ? html`<div class="empty">暂无调用</div>` : html`<div class="table-wrap"><table class="table small">
        <thead><tr><th>时间</th><th>类型</th><th>任务</th><th>模型</th><th>提示词版本</th><th>状态</th><th>耗时</th><th>费用</th><th>请求 ID / 错误</th></tr></thead><tbody>
        ${reqs.data.items.map((r) => html`<tr><td>${fmtTime(r.created_at)}</td><td>${r.kind}</td><td>${r.job_id ? html`<a href=${'#/jobs/' + r.job_id}>#${r.job_id}</a>` : '—'}</td>
          <td>${r.model}</td><td>${r.prompt_version}</td><td>${r.status}</td><td>${r.latency_ms ?? '—'} ms</td><td>$${r.cost_usd.toFixed(3)}</td>
          <td class="mono" style="max-width:300px;word-break:break-all">${r.error || r.request_id || ''}</td></tr>`)}
      </tbody></table></div>`}
    </div>`;
}
