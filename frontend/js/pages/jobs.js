import { html, useState, useEffect, get, post, Btn, Badge, jobState, Field, Modal, useApi, useInterval, fmtTime, fmtAgo, fmtDur, fmtMin, fmtBytes, toast, go } from '../lib.js';

const FILTERS = [['active', '进行中'], ['problem', '需要处理'], ['done', '已完成'], ['', '全部']];
const PIPE = ['WAITING_MATERIAL', 'PLANNED', 'RENDERING', 'QC', 'GENERATING', 'UPLOADING', 'PROCESSING', 'SCHEDULED', 'PUBLISHED'];
const LABEL = { WAITING_MATERIAL: '等待素材', PLANNED: '规划', RENDERING: '合成', QC: '质检', GENERATING: '标题封面', UPLOADING: '上传', PROCESSING: '平台处理', SCHEDULED: '定时', PUBLISHED: '公开' };

export function Jobs({ query }) {
  const [f, setF] = useState(query.status ?? 'active');
  const [page, setPage] = useState(1);
  const { data, reload } = useApi(`/jobs?status=${f}&page=${page}&size=20`, [f, page]);
  useInterval(reload, 8000);
  return html`
    <div class="topbar"><h1>任务与成片</h1><span class="spacer"></span></div>
    <div class="tabs">${FILTERS.map(([k, l]) => html`<button class=${f === k ? 'on' : ''} onClick=${() => { setF(k); setPage(1); }}>${l}</button>`)}</div>
    <div class="card">${!data ? '加载中…' : data.items.length === 0 ? html`<div class="empty">没有任务</div>` : html`
      <div class="table-wrap"><table class="table"><thead><tr><th>#</th><th>直播源 → 频道</th><th>状态</th><th>时长</th><th>标题</th><th>更新</th></tr></thead><tbody>
      ${data.items.map((j) => html`<tr class="click" onClick=${() => go('jobs/' + j.id)}>
        <td>${j.id}</td><td>${j.source_name}<div class="muted small">→ ${j.channel_name || '—'}</div></td>
        <td><${Badge} s=${jobState(j)} />${j.running && html` <span class="badge b-accent">${Math.round(j.progress * 100)}%</span>`}
          ${j.error_message && html`<div class="small" style="color:var(--err);max-width:280px">${j.error_message.slice(0, 90)}</div>`}</td>
        <td>${j.planned_us ? fmtDur(j.planned_us) : '—'}</td><td style="max-width:360px">${j.title || html`<span class="muted">—</span>`}</td>
        <td class="muted small">${fmtAgo(j.updated_at)}</td></tr>`)}
      </tbody></table></div>
      <div class="row" style="margin-top:10px"><span class="muted small">共 ${data.total} 个</span><span class="spacer" style="flex:1"></span>
        <${Btn} sm disabled=${page <= 1} onClick=${() => setPage(page - 1)}>上一页<//><${Btn} sm disabled=${page * 20 >= data.total} onClick=${() => setPage(page + 1)}>下一页<//></div>`}
    </div>`;
}

function Pipeline({ j }) {
  const stage = j.stage === 'READY_PRIVATE' ? 'SCHEDULED' : j.stage;
  const idx = PIPE.indexOf(stage);
  const bad = ['BLOCKED', 'FAILED', 'UNKNOWN_REMOTE_RESULT'].includes(j.hold);
  return html`<div class="pipeline">${PIPE.map((p, i) => html`<div class=${'st ' + (i < idx || j.stage === 'PUBLISHED' ? 'done' : i === idx ? (bad ? 'cur bad' : 'cur') : '')}>
    ${p === 'SCHEDULED' && j.stage === 'READY_PRIVATE' ? '私享完成' : LABEL[p]}</div>`)}</div>`;
}

export function JobDetail({ id }) {
  const { data: j, reload } = useApi(`/jobs/${id}`);
  const [unknown, setUnknown] = useState(false);
  const [vid, setVid] = useState('');
  const [titleEdit, setTitleEdit] = useState(null);
  useInterval(() => j && !['PUBLISHED', 'READY_PRIVATE'].includes(j.stage) && reload(), 5000);
  if (!j) return html`<div class="muted">加载中…</div>`;
  const pub = j.publication;
  const retry = async (from_stage) => {
    await post(`/jobs/${id}/retry`, from_stage ? { from_stage } : {});
    toast('已加入队列', 'ok'); reload();
  };
  const qc = j.qc_report;
  const meta = j.metadata;
  const terminal = ['PUBLISHED', 'READY_PRIVATE'].includes(j.stage);
  // the uploaded video is gone from YouTube: send the same final file again
  const canReupload = j.stage === 'PROCESSING' && ['BLOCKED', 'FAILED', 'RETRY_WAIT'].includes(j.hold)
    && ['video_deleted', 'video_not_found'].includes(j.error_code) && pub?.video_id;
  const reupload = async () => {
    if (!confirm(`YouTube 上已经没有视频 ${pub.video_id} 了吗？\n系统会先向 YouTube 核对，确认查不到后用原成片重新上传。`)) return;
    try { await post(`/jobs/${id}/reupload`); toast('已开始重新上传', 'ok'); reload(); } catch (e) { toast(e.message, 'err'); }
  };
  return html`
    <div class="topbar"><a class="btn ghost sm" href="#/jobs">← 任务</a><h1>任务 #${j.id}${j.kind === 'short' ? ' · Shorts' : ''}</h1><${Badge} s=${jobState(j)} />
      ${j.running && html`<span class="badge b-accent">运行中 ${Math.round(j.progress * 100)}%</span>`}
      <span class="spacer"></span>
      ${['BLOCKED', 'FAILED', 'RETRY_WAIT'].includes(j.hold) && !(canReupload && j.error_code === 'video_deleted')
        && html`<${Btn} kind=${canReupload ? 'ghost' : 'primary'} onClick=${() => retry()}>${canReupload ? '再核对一次' : '立即重试'}<//>`}
      ${j.hold === 'UNKNOWN_REMOTE_RESULT' && html`<${Btn} kind="primary" onClick=${() => setUnknown(true)}>核对远端结果<//>`}
      ${canReupload && html`<${Btn} kind="primary" onClick=${reupload}>重新上传<//>`}
      ${!terminal && j.hold !== 'CANCELED' && html`<${Btn} kind="danger" onClick=${async () => { if (confirm('确定取消该任务？')) { await post(`/jobs/${id}/cancel`); reload(); } }}>取消任务<//>`}
    </div>
    <div class="card"><${Pipeline} j=${j} />
      ${j.error_message && html`<div class="notice err" style="margin-top:10px"><b>${j.error_code}</b>：${j.error_message}</div>`}
      ${canReupload && j.error_code === 'video_deleted' && html`<div class="notice warn">点右上角“重新上传”，用原成片再传一次（会先向 YouTube 核对视频确实已不在）。如果频道还没完成手机验证（超过 15 分钟的视频会被 YouTube 移除），先用频道的 Google 账号打开 https://www.youtube.com/verify 验证。</div>`}
      ${j.hold === 'RETRY_WAIT' && html`<div class="notice warn">第 ${j.attempt} 次失败，将于 ${fmtTime(j.next_run_at)} 自动重试</div>`}
      ${!j.hold && j.next_run_at && !j.running && html`<div class="notice info">下次检查：${fmtTime(j.next_run_at)}${j.steps[0]?.note ? ' · ' + j.steps[0].note : ''}</div>`}
    </div>
    <div class="grid g2">
      <div class="card"><h2>成片</h2>
        ${j.has_video ? html`<video class="player" controls preload="metadata" src=${`/api/v1/jobs/${id}/video`}></video>` : html`<div class="empty">${terminal ? '成片已按保留策略清理' : '尚未生成'}</div>`}
        ${meta && html`<h3>标题 <span class="badge plain">${meta.title_source === 'ai' ? 'AI 生成' : meta.title_source === 'manual' ? '人工' : '备用模板'}</span></h3>
          <div style="font-size:15px;font-weight:600">${meta.title}</div>
          <div class="muted small">${meta.title.length} 字符</div>
          ${!pub && html`<${Btn} sm onClick=${() => setTitleEdit(meta.title)}>修改标题<//>`}
          <h3>描述</h3><div class="pre">${meta.description}</div>
          <h3>标签</h3><div class="row">${meta.tags.map((t) => html`<span class="badge plain">${t}</span>`)}</div>`}
      </div>
      <div class="card"><h2>封面</h2>
        ${j.has_thumbnail ? html`<img class="thumb" src=${`/api/v1/jobs/${id}/thumbnail?t=${j.updated_at}`} />
          <div class="muted small" style="margin-top:6px">${({ ai: 'AI 参考截图生成', ai_fallback_prompt: 'AI 备用提示词生成' })[meta?.thumbnail?.method] || '本地备用封面'}${(meta?.thumbnail?.ai_tries || []).length > 1 ? `（共尝试 ${meta.thumbnail.ai_tries.length} 次）` : ''} · ${meta?.thumbnail?.width}×${meta?.thumbnail?.height} · ${fmtBytes(meta?.thumbnail?.bytes)}
          ${meta?.thumbnail?.ai_error && html`<div style="color:var(--warn)">AI 失败原因：${meta.thumbnail.ai_error}</div>`}
          ${meta?.thumbnail?.frame && html`<div>截图位置：成片 ${fmtDur(meta.thumbnail.frame.output_time_us)} · 原录像会话 #${meta.thumbnail.frame.session_id} ${fmtDur(meta.thumbnail.frame.session_time_us)}</div>`}</div>
          ${!pub?.video_id && html`<div class="row" style="margin-top:8px"><${Btn} sm onClick=${() => retry('GENERATING')}>重新生成标题和封面<//></div>`}` : html`<div class="empty">尚未生成</div>`}
        ${pub && html`<h3>YouTube</h3><div class="kv">
          <div>状态</div><div>${pub.status}</div>
          <div>视频</div><div>${pub.video_id ? html`<a href=${pub.url} target="_blank" rel="noopener">${pub.video_id}</a>` : '—'}</div>
          <div>上传进度</div><div>${fmtBytes(pub.confirmed_offset)} / ${fmtBytes(pub.file_size)}</div>
          <div>封面</div><div>${pub.thumbnail_set ? '已设置' : '未设置'}${pub.remote_status?.thumbnail_error ? '（' + pub.remote_status.thumbnail_error.slice(0, 60) + '）' : ''}</div>
          <div>隐私</div><div>${pub.privacy || '—'}</div>
          <div>定时公开</div><div>${fmtTime(pub.publish_at)}</div>
          <div>公开于</div><div>${fmtTime(pub.published_at)}</div></div>
          ${pub.video_id && j.stage !== 'PUBLISHED' && html`<div class="row" style="margin-top:8px"><${Btn} sm onClick=${() => retry('PROCESSING')}>重新检查平台状态 / 重新应用发布策略<//></div>`}
          ${pub.video_id && j.has_thumbnail && html`<div class="row" style="margin-top:8px"><${Btn} sm kind=${pub.remote_status?.thumbnail_error ? 'primary' : ''}
            onClick=${async () => { try { await post(`/jobs/${id}/thumbnail/resend`); toast('封面已重新设置到 YouTube', 'ok'); reload(); } catch (e) { toast(e.message, 'err'); } }}>重新设置封面<//>
            <span class="muted small">把上面这张封面再发到 YouTube（例如频道完成手机验证后）</span></div>`}`}
      </div>
    </div>
    <div class="grid g2">
      <div class="card"><h2>选段清单 <span class="badge plain">${j.reservations.length} 段 · ${fmtDur(j.planned_us)}</span></h2>
        ${j.reservations.length === 0 ? html`<div class="empty">${j.material ? `素材：可用 ${fmtMin(j.material.usable_ge_min_us / 1e6)}` : '尚未规划'}</div>` : html`
        <table class="table small"><thead><tr><th>顺序</th><th>会话</th><th>起点</th><th>长度</th><th>状态</th></tr></thead><tbody>
        ${j.reservations.map((r) => html`<tr><td>${r.order + 1}</td><td>#${r.session_id}</td><td>${fmtDur(r.start_s * 1e6)}</td><td>${fmtDur(r.length_s * 1e6)}</td><td>${r.state}</td></tr>`)}
        </tbody></table>`}
      </div>
      <div class="card"><h2>质检报告</h2>
        ${!qc ? html`<div class="empty">尚未质检</div>` : html`<div class="kv">
          <div>技术检查</div><div>${qc.technical.ok ? '通过' : '未通过：' + qc.technical.problems.join('；')}</div>
          <div>分辨率</div><div>${qc.technical.width}×${qc.technical.height} @ ${qc.technical.fps?.toFixed(2)}fps</div>
          <div>时长</div><div>${fmtDur(qc.technical.duration_us)}（目标 ${fmtDur(qc.technical.expected_us)}）</div>
          <div>音画差</div><div>${qc.technical.av_diff_ms?.toFixed(0) ?? '—'} ms</div>
          <div>音频</div><div>${qc.technical.acodec} ${qc.technical.sample_rate}Hz ${qc.technical.channels} 声道</div>
          <div>文件大小</div><div>${fmtBytes(qc.technical.size)}</div>
          <div>残余讲话</div><div>${(qc.speech.speech_ratio * 100).toFixed(2)}%（上限 ${(qc.speech.max_ratio * 100).toFixed(1)}%）· 抽检 ${qc.speech.windows.length} 个窗口</div>
        </div>`}
        ${j.replan_count > 0 && html`<div class="notice warn" style="margin-top:8px">因抽检发现讲话已重新选段 ${j.replan_count} 次</div>`}
      </div>
    </div>
    <div class="card"><h2>执行日志</h2><div class="timeline">
      ${j.steps.map((s) => html`<div class=${'ev ' + (s.status === 'ok' ? 'ok' : ['error', 'blocked'].includes(s.status) ? 'err' : s.status === 'retry' ? 'retry' : '')}>
        <b>${LABEL[s.stage] || s.stage}</b> <span class="muted">${s.status} · 第 ${s.attempt + 1} 次 · ${fmtTime(s.started_at)}${s.duration_s != null ? ` · ${s.duration_s}s` : ''}</span>
        ${s.note && html`<div>${s.note}</div>`}${s.error && html`<div style="color:var(--err)">${s.error}</div>`}</div>`)}
    </div>
      <details><summary class="muted small" style="cursor:pointer">局部重做</summary><div class="row" style="margin-top:8px">
        ${!pub?.video_id && html`<${Btn} sm onClick=${() => confirm('释放已预留素材并重新选段？') && retry('WAITING_MATERIAL')}>重新选段<//>
          <${Btn} sm onClick=${() => retry('RENDERING')}>重新合成<//><${Btn} sm onClick=${() => retry('QC')}>重新质检<//>`}
        ${pub?.video_id && html`<span class="muted small">视频已上传，只能重做平台处理阶段</span>`}
      </div></details>
    </div>
    ${unknown && html`<${Modal} title="核对远端上传结果" onClose=${() => setUnknown(false)} footer=${html`
      <${Btn} onClick=${async () => { if (!confirm('确定 YouTube 上没有这个视频，并重新上传？')) return; await post(`/jobs/${id}/resolve-unknown`, { action: 'reupload' }); setUnknown(false); reload(); }}>YouTube 上没有，重新上传<//>
      <${Btn} kind="primary" disabled=${!vid} onClick=${async () => { await post(`/jobs/${id}/resolve-unknown`, { action: 'exists', video_id: vid }); setUnknown(false); reload(); }}>已存在，使用此视频<//>`}>
      <p>上传的最后一步没有收到 YouTube 的确认。为避免重复上传，系统已停止自动重试。</p>
      <p>请到 YouTube Studio 的“内容”页面查看是否已有标题为“${meta?.title}”的视频：</p>
      <${Field} label="如果已存在，填写视频 ID（链接 youtu.be/ 后面的部分）"><input value=${vid} onInput=${(e) => setVid(e.target.value.trim())} /><//>
    <//>`}
    ${titleEdit != null && html`<${Modal} title="修改标题" onClose=${() => setTitleEdit(null)} footer=${html`
      <${Btn} onClick=${() => setTitleEdit(null)}>取消<//><${Btn} kind="primary" onClick=${async () => { await post(`/jobs/${id}/override-title`, { title: titleEdit }); setTitleEdit(null); reload(); }}>保存<//>`}>
      <${Field} label=${`标题（${titleEdit.length}/100）`}><input value=${titleEdit} maxlength="100" onInput=${(e) => setTitleEdit(e.target.value)} /><//>
    <//>`}`;
}
