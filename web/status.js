// 只读运维状态页。只调用两个已有接口，不写任何数据：
//   GET /v1/status       模型 / 检索 / 能力 / 租户
//   GET /v1/ops/summary  试运行指标（app/ops_report.py，与 scripts/trial_report.py 同口径）
const telemetry = window.YingjiTelemetry;
const $ = (id) => document.getElementById(id);
const esc = (value) => String(value ?? '').replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
const KEY_STORE = 'ai-yingji-api-key';
const pct = (value) => value === null || value === undefined ? '—' : `${(Number(value) * 100).toFixed(1)}%`;
const num = (value) => value === null || value === undefined ? '—' : String(value);

function apiKey() { return localStorage.getItem(KEY_STORE) || ''; }
function apiFetch(url, parent) { const key = apiKey(); return telemetry.fetch(url, {headers: key ? {Authorization: `Bearer ${key}`} : {}}, parent); }

const CARDS = [
  ['total_runs', '运行数', num],
  ['effective_rate', '有效回答率', pct],
  ['clarify_rate', '澄清率', pct],
  ['regulation_refusal_rate', '法规拒答率', pct],
  ['rule_fallback_rate', '规则兜底率', pct],
  ['feedback_useful_rate', '反馈好评率', pct],
  ['latency_p95_ms', '耗时 P95', v => v === null || v === undefined ? '—' : `${Math.round(Number(v))} ms`],
  ['avg_tokens', '平均 token', num],
  ['unsupported_rate', '无法回答率（只观察）', pct],
  ['cross_tenant_events', '跨租户访问事件', num],
];

function renderCards(counts, metrics, check) {
  $('cards').innerHTML = CARDS.map(([key, label, fmt]) => {
    const value = key in metrics ? metrics[key] : counts[key];
    const verdict = check[key];
    return `<div class="status-card-lg"><small>${esc(label)}</small><b>${esc(fmt(value))}</b>${
      verdict ? `<span class="verdict ${verdict === '达标' ? 'ok' : 'bad'}">${esc(verdict)}</span>` : ''}</div>`;
  }).join('');
}

function renderBreakdown(data) {
  const rows = Object.entries(data.by_status || {}).map(([k, v]) => `${k} ${v}`).join(' · ') || '—';
  const intents = Object.entries(data.by_intent || {}).map(([k, v]) => `${k} ${v}`).join(' · ') || '—';
  $('breakdown').innerHTML = `<div><b>状态</b> ${esc(rows)}</div><div><b>意图</b> ${esc(intents)}</div>
    <div><b>时间窗</b> ${esc(data.window?.since_iso)} → ${esc(data.window?.until_iso)}（${esc(data.window?.days)} 天${data.window?.tenant_id ? '，租户 ' + esc(data.window.tenant_id) : '，全部租户'}）</div>
    <div><b>法规任务</b> ${esc(data.counts?.regulation_tasks)} 个 · 拒答 ${esc(data.counts?.insufficient_runs)} 次 · 反馈 ${esc(data.counts?.feedback_total)} 条</div>`;
}

function renderHealth(status, summary) {
  const routes = status?.models?.routes || {};
  const ready = Object.values(routes).filter(r => r.available).length;
  const rag = status?.rag || {};
  const sink = summary?.trace_sink || {};
  const fb = summary?.feedback_store || {};
  $('health').innerHTML = `<div><b>模型网关</b> ${ready}/${Object.keys(routes).length} 个环节已配置</div>
    <div><b>法规检索</b> ${rag.index_status === 'unavailable' ? '索引不可用' : rag.vector_enabled === false ? 'BM25 模式' : rag.vector_status === 'connected' ? '向量已连接' : '向量连接未验证'} · ${esc(rag.chunks ?? 0)} 条条款</div>
    <div><b>Trace 落库</b> ${sink.enabled ? '正常' : '未启用'} · 已写 ${esc(sink.written ?? 0)} 条 · 丢弃 ${esc(sink.skipped ?? 0)} 条${sink.repository?.degraded ? ' · ⚠ 降级' : ''}</div>
    <div><b>反馈落库</b> ${fb.available ? '正常' : '不可用'} · 已写 ${esc(fb.writes_ok ?? 0)} 条 · 失败 ${esc(fb.writes_failed ?? 0)} 条</div>`;
}

function renderTop(top) {
  const groups = [['拒答（证据不足）', top?.refusal], ['澄清', top?.clarify], ['差评', top?.not_useful], ['无法回答', top?.unsupported]];
  $('top').innerHTML = groups.map(([label, items]) => `<div class="status-group"><b>${esc(label)}（${(items || []).length}）</b>${
    (items || []).map(i => `<div class="status-row"><span>${esc(i.ts_iso || '')}</span><span class="q">${esc(i.question || '')}</span><span class="muted">${esc(i.comment || i.note || i.status || '')}</span></div>`).join('') || '<div class="status-row muted">无</div>'
  }</div>`).join('');
}

async function load(parent = null) {
  $('error').classList.add('hidden');
  const days = $('days').value;
  const span = telemetry.start('运维状态刷新', {}, parent);
  try {
    const [statusRes, summaryRes] = await Promise.all([apiFetch('/v1/status', span), apiFetch(`/v1/ops/summary?days=${days}&top=10`, span)]);
    if (!statusRes.ok) span.fail();
    if (summaryRes.status === 401 || summaryRes.status === 403) throw new Error('该 Key 没有 monitor:read 权限（或未设置 Key）');
    if (!summaryRes.ok) throw new Error(`统计接口返回 ${summaryRes.status}`);
    const summary = await summaryRes.json();
    const status = statusRes.ok ? await statusRes.json() : null;
    telemetry.sync('运维状态渲染', () => {
      renderCards(summary.counts || {}, summary.metrics || {}, summary.target_check || {});
      renderBreakdown(summary);
      renderHealth(status, summary);
      renderTop(summary.top);
    }, span);
  } catch (error) {
    span.fail();
    $('error').textContent = `状态加载失败：${error.message}`;
    $('error').classList.remove('hidden');
  } finally { span.end(); }
}

telemetry.listen($('key-btn'), 'click', '保存登录凭证', (event, span) => {
  const value = $('api-key').value.trim();
  value ? localStorage.setItem(KEY_STORE, value) : localStorage.removeItem(KEY_STORE);
  $('api-key').value = '';
  $('api-key').placeholder = value ? 'API Key 已保存（覆盖请重新输入）' : 'API Key（key_id:key_secret）';
  return load(span);
});
telemetry.listen($('refresh-btn'), 'click', '手动刷新运维状态', (event, span) => load(span));
telemetry.listen($('days'), 'change', '切换统计天数', (event, span) => load(span));
telemetry.listen($('api-key'), 'keydown', '凭证输入按键', event => { if (event.key === 'Enter') { event.preventDefault(); $('key-btn').click(); } });
if (apiKey()) $('api-key').placeholder = 'API Key 已保存（覆盖请重新输入）';
telemetry.span('运维页初始化', load).catch(error => console.error(error));
