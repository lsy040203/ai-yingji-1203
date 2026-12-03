const eventLabels = {"agent.action.selected": "选择执行任务", "agent.decision": "决策下一步", "agent.loop.cancelled": "运行取消", "agent.loop.started": "开始问答运行", "agent.observation.received": "接收任务结果", "agent.stage.failed": "执行阶段失败", "agent.tasks.skipped": "跳过未执行任务", "answer.completed": "完成回答", "answer.text": "保存最终回答", "compose.rejected": "拒绝整合回答", "compose.template": "保存已生成的模板草稿", "compose.validation": "核验润色结果", "diagnostic.schema.checked": "核验诊断存储结构", "evaluation.case.started": "开始模型评测用例", "frontdoor.completed": "完成前置路由判定", "intent.completed": "完成问题理解", "intent.follow_up": "识别追问并改写问题", "llm.attempt.started": "开始模型调用", "llm.budget.exhausted": "模型调用预算耗尽", "llm.called": "模型调用实际结束", "llm.output.validated": "校验模型结构化输出", "rag.answer.failed": "法规回答生成失败", "rag.candidates": "记录召回候选顺序", "rag.citations.validated": "核验法规引用集合", "rag.domain.called": "开始法规问答", "rag.domain.completed": "完成法规问答", "rag.evidence.selected": "记录采用法规证据", "rag.recall.completed": "记录实际分路召回与融合", "rag.rerank": "重排法规证据", "rag.rerank.completed": "记录重排后的候选", "rag.selection.completed": "记录最终证据取舍", "reference.missing": "参考资料缺失", "routing.completed": "完成任务规划", "routing.follow_up": "沿用上一轮规划追问", "session.response.snapshot": "保存原始返回快照", "session.transaction.committed": "确认会话事务提交", "session.transaction.failed": "记录会话保存失败", "session.transaction.started": "开始保存会话事务", "skill.failed": "记录能力失败", "skill.fallback": "记录能力降级", "skill.model.validated": "核验模型业务输出", "skill.slots.validated": "记录槽位规范化与修正", "skill.term_filter": "应用业务口径过滤", "skill.time_range_corrected": "校正业务时间范围", "sql.executed": "执行只读查询", "sql.execution.failed": "最终查询执行失败", "sql.execution.started": "开始执行最终查询", "sql.validation.failed": "查询条件校验未通过", "task.actual.finished": "任务底层实际结束", "task.attempt.started": "开始任务尝试", "task.wait.stopped": "停止等待任务", "trace.collection.error": "观测采集不完整"};
const capabilityLabels = {sql_query_business_metrics_skill:"业务指标查询",qa_rag_mcp:"法规证据问答"};
const telemetry = window.YingjiTelemetry;
const el = (id) => document.getElementById(id);
const escapeHtml = (value) => String(value ?? '').replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
const label = {succeeded:'完成', partial:'部分完成', budget_exceeded:'预算耗尽', failed:'失败', cancelled:'已取消', running:'执行中', ready:'待执行', pending:'等待依赖'};

let currentData = null;
let diagnosticLimit = 100;
const collectionLabels = {complete:'完整',complete_with_warnings:'完整但有告警',incomplete:'不完整',closing:'收尾中',unknown:'完整性未知',disabled:'未启用',unavailable:'当前不可读取',expired:'记录已过期'};
function draw(data) {
  currentData = data;
  if (!data || data.status === 'empty') return;
  el('trace-empty').classList.add('hidden'); el('trace-content').classList.remove('hidden');
  el('trace-status').textContent = (label[data.status] || data.status || '—') + ((data.trace || []).some(e => e.incomplete) ? ' · 观测不完整' : ''); el('trace-status').className = `trace-${data.status || 'unknown'}`;
  el('trace-entry').textContent = data.entry_reason || '—'; el('trace-loops').textContent = data.loop_count ?? '—'; el('trace-id').textContent = data.trace_id || '—';
  el('trace-question').textContent = data.question || '当前请求';
  const intent = data.intent || {}; el('trace-intent').textContent = intent.intent ? `Intent：${intent.intent} · 置信度 ${Math.round((intent.confidence || 0) * 100)}%` : '未生成意图结果';
  el('trace-tasks').innerHTML = (data.results || []).map((item, i) => `<div class="trace-task"><div><b>T${i + 1}</b> <span>${escapeHtml(item.task_id)}</span></div><strong class="task-status ${escapeHtml(item.status)}">${label[item.status] || escapeHtml(item.status)}</strong><small>${escapeHtml(capabilityLabels[item.capability] || "任务能力")} · ${escapeHtml(item.capability)}</small>${item.observation ? `<pre>${escapeHtml(JSON.stringify(item.observation, null, 2))}</pre>` : ''}</div>`).join('') || '<p class="muted">没有候选任务</p>';
  el('trace-timeline').innerHTML = (data.trace || []).map((item, i) => `<div class="timeline-item"><span class="timeline-index">${String(i + 1).padStart(2, '0')}</span><div><b>${escapeHtml(item.node_zh || eventLabels[item.event] || "执行记录")}</b><small>${escapeHtml(item.event)} · ${escapeHtml(item.phase || item.task_id || '')}</small>${item.error ? `<p class="trace-error">${escapeHtml(item.error)}</p>` : ''}</div></div>`).join('') || '<p class="muted">暂无事件</p>';
  el('trace-json').textContent = JSON.stringify(data, null, 2);
  drawDiagnostic();
}

const KEY_STORE = 'ai-yingji-api-key';
let identityKey = localStorage.getItem(KEY_STORE);
let refreshVersion = 0;
function clearTrace() {
  currentData = null;
  el('diagnostic-list').textContent = '';
  el('diagnostic-state').textContent = '';
  el('trace-export').hidden = true;
  el('trace-content').classList.add('hidden');
  for (const id of ['trace-json','trace-question','trace-intent','trace-tasks','trace-timeline']) el(id).textContent = '';
}
telemetry.listen(window, 'storage', '登录凭证变更', event => { if (event.key === KEY_STORE) { identityKey = event.newValue; refreshVersion++; clearTrace(); } });
async function refresh(parent = null) {
  const version = ++refreshVersion;
  const span = telemetry.start('追踪刷新', {}, parent);
  try {
    const key = localStorage.getItem(KEY_STORE);
    if (key !== identityKey) { identityKey = key; clearTrace(); }
    const runId = new URLSearchParams(location.search).get('run_id');
    const response = await telemetry.fetch(runId ? `/v1/traces/${encodeURIComponent(runId)}` : '/v1/trace/latest', {cache:'no-store', headers: key ? {Authorization: `Bearer ${key}`} : {}}, span);
    if (version !== refreshVersion || key !== localStorage.getItem(KEY_STORE)) return;
    if (!response.ok) { clearTrace(); span.fail(); el('trace-content').classList.add('hidden'); el('trace-empty').classList.remove('hidden'); el('refresh-label').textContent='追踪读取失败或当前权限不足'; return; }
    const data = await response.json();
    if (version !== refreshVersion || key !== localStorage.getItem(KEY_STORE)) return;
    telemetry.sync('追踪渲染', () => draw(data), span, {event_count:(data.trace || []).length});
  } catch (error) { span.fail(); el('refresh-label').textContent = '连接失败，继续重试'; }
  finally { span.end(); }
}
telemetry.span('追踪页初始化', refresh).catch(error => console.error(error));
telemetry.every(1000, '定时刷新追踪', refresh);

function drawDiagnostic() {
  const diagnostic = currentData?.diagnostics || {};
  el('trace-export').hidden = !currentData?.run_id && !currentData?.run?.run_id;
  el('diagnostic-state').textContent = `采集：${collectionLabels[diagnostic.collection_status] || '历史版本未采集'} （仅已注册来源窗口；目录门禁未通过） · 当前待写 ${diagnostic.current_pending ?? '未知'} · 历史等待超时 ${diagnostic.wait_timeout_total ?? '未知'} · 质量：${currentData?.evaluation?.quality_status || '待评测'}`;
  const filter = el('diagnostic-filter').value;
  const rows = (diagnostic.records || []).filter(row => row.kind === 'event').filter(row =>
    filter === 'all' || filter === 'failed' && (row.status === 'failed' || /failed|rejected/.test(row.event || '')) ||
    filter === 'retry' && row.retry > 0 || filter === 'unadopted' && row.adopted === false ||
    filter === 'body_gap' && row.body && ['unavailable','truncated'].includes(row.body.status));
  el('diagnostic-counter').textContent = `共 ${rows.length} 条，当前显示 1–${Math.min(diagnosticLimit, rows.length)} 条。目录覆盖门禁单独验收。`;
  el('diagnostic-more').hidden = rows.length <= diagnosticLimit;
  el('diagnostic-list').innerHTML = rows.slice(0, diagnosticLimit).map(row => `<details><summary>${escapeHtml(eventLabels[row.event] || row.name_zh || '执行事件')} <small>${escapeHtml(row.event || '')}</small></summary><pre>${escapeHtml(JSON.stringify(row, null, 2))}</pre></details>`).join('');
}
telemetry.listen(el('diagnostic-filter'), 'change', '筛选诊断事件', () => { diagnosticLimit=100; drawDiagnostic(); });
telemetry.listen(el('diagnostic-more'), 'click', '加载更多诊断事件', () => { diagnosticLimit+=100; drawDiagnostic(); });
telemetry.listen(el('trace-export'), 'click', '导出运行诊断', async (event, span) => {
  const key = localStorage.getItem(KEY_STORE);
  const runId = currentData?.run_id || currentData?.run?.run_id;
  if (!runId) return;
  try {
    const response = await telemetry.fetch(`/v1/traces/${encodeURIComponent(runId)}?export=1&format=html`, {headers:{Authorization:`Bearer ${key || ''}`},cache:'no-store'}, span);
    if (!response.ok) throw new Error('导出失败或权限不足');
    const body = await response.text();
    if (key !== localStorage.getItem(KEY_STORE)) return;
    telemetry.saveBlob(new Blob([body], {type:'text/html'}), '运行诊断.html');
  } catch (error) { span.fail(); el('diagnostic-state').textContent=error.message; }
});
