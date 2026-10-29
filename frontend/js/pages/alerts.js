import { html, useState, post, Btn, Badge, useApi, useInterval, fmtTime, fmtAgo, toast } from '../lib.js';

export function Alerts() {
  const [all, setAll] = useState(false);
  const { data, reload } = useApi(`/alerts?active_only=${!all}`, [all]);
  useInterval(reload, 15000);
  const link = (a) => a.object_type === 'job' ? '#/jobs/' + a.object_id : a.object_type === 'source' ? '#/sources/' + a.object_id
    : a.object_type === 'channel' ? '#/channels' : a.object_type === 'ai' ? '#/ai' : null;
  return html`
    <div class="topbar"><h1>异常中心</h1><span class="spacer"></span>
      <label class="row small"><input type="checkbox" checked=${all} onChange=${(e) => setAll(e.target.checked)} />显示已解决</label></div>
    <div class="card">${!data ? '加载中…' : data.items.length === 0 ? html`<div class="empty">没有异常 🎉</div>` : html`
      <div class="table-wrap"><table class="table"><thead><tr><th>级别</th><th>类型 / 对象</th><th>摘要与建议</th><th>次数</th><th>时间</th><th></th></tr></thead><tbody>
      ${data.items.map((a) => html`<tr style=${a.active ? '' : 'opacity:.6'}>
        <td><${Badge} s=${a.severity} /></td>
        <td><b>${a.kind_label}</b><div class="small">${link(a) ? html`<a href=${link(a)}>${a.object_name || a.object_id}</a>` : a.object_name || a.object_id}</div></td>
        <td style="max-width:520px">${a.summary}<div class="muted small" style="margin-top:4px">${a.suggestion}</div>
          ${a.detail?.action && html`<div class="small" style="margin-top:2px">自动处理：${a.detail.action}</div>`}</td>
        <td>${a.count}</td>
        <td class="small">首次 ${fmtTime(a.first_at)}<br/><span class="muted">最近 ${fmtAgo(a.last_at)}</span>${a.resolved_at ? html`<br/><span class="muted">解决于 ${fmtTime(a.resolved_at)}</span>` : ''}</td>
        <td>${a.active && html`<div class="row">${!a.acknowledged && html`<${Btn} sm title="不再发送提醒邮件" onClick=${async () => { await post('/alerts/ack', { key: a.key }); reload(); }}>静默提醒<//>`}
          <${Btn} sm onClick=${async () => { await post('/alerts/resolve', { key: a.key }); toast('已标记为解决'); reload(); }}>标记解决<//></div>`}</td>
      </tr>`)}</tbody></table></div>`}
    </div>`;
}
