const eventLabels = {"agent.action.selected": "选择执行任务", "agent.decision": "决策下一步", "agent.loop.cancelled": "运行取消", "agent.loop.started": "开始问答运行", "agent.observation.received": "接收任务结果", "agent.stage.failed": "执行阶段失败", "agent.tasks.skipped": "跳过未执行任务", "answer.completed": "完成回答", "answer.text": "保存最终回答", "compose.rejected": "拒绝整合回答", "compose.template": "保存已生成的模板草稿", "compose.validation": "核验润色结果", "diagnostic.schema.checked": "核验诊断存储结构", "evaluation.case.started": "开始模型评测用例", "frontdoor.completed": "完成前置路由判定", "intent.completed": "完成问题理解", "intent.follow_up": "识别追问并改写问题", "llm.attempt.started": "开始模型调用", "llm.budget.exhausted": "模型调用预算耗尽", "llm.called": "模型调用实际结束", "llm.output.validated": "校验模型结构化输出", "rag.answer.failed": "法规回答生成失败", "rag.candidates": "记录召回候选顺序", "rag.citations.validated": "核验法规引用集合", "rag.domain.called": "开始法规问答", "rag.domain.completed": "完成法规问答", "rag.evidence.selected": "记录采用法规证据", "rag.recall.completed": "记录实际分路召回与融合", "rag.rerank": "重排法规证据", "rag.rerank.completed": "记录重排后的候选", "rag.selection.completed": "记录最终证据取舍", "reference.missing": "参考资料缺失", "routing.completed": "完成任务规划", "routing.follow_up": "沿用上一轮规划追问", "session.response.snapshot": "保存原始返回快照", "session.transaction.committed": "确认会话事务提交", "session.transaction.failed": "记录会话保存失败", "session.transaction.started": "开始保存会话事务", "skill.failed": "记录能力失败", "skill.fallback": "记录能力降级", "skill.model.validated": "核验模型业务输出", "skill.slots.validated": "记录槽位规范化与修正", "skill.term_filter": "应用业务口径过滤", "skill.time_range_corrected": "校正业务时间范围", "sql.executed": "执行只读查询", "sql.execution.failed": "最终查询执行失败", "sql.execution.started": "开始执行最终查询", "sql.validation.failed": "查询条件校验未通过", "task.actual.finished": "任务底层实际结束", "task.attempt.started": "开始任务尝试", "task.wait.stopped": "停止等待任务", "trace.collection.error": "观测采集不完整"};
const capabilityLabels = {sql_query_business_metrics_skill:"业务指标查询",qa_rag_mcp:"法规证据问答"};
const telemetry = window.YingjiTelemetry;
const $ = (id) => document.getElementById(id);
const esc = (value) => String(value ?? '').replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
const stateLabel = {succeeded:'完成', partial:'部分完成', failed:'失败', interrupted:'运行中断，请重新发送', clarify:'需要澄清', cancelled:'已取消', skipped:'已跳过', cancel_requested:'取消中', running:'执行中', ready:'待执行', pending:'等待依赖'};
let currentRunId = null;
let sessionId = null;
let identityGeneration = 0;
let cancelRequested = false;

// 所有 /v1 接口都要 API Key（Authorization: Bearer key_id:key_secret）。
const KEY_STORE = 'ai-yingji-api-key';
function apiKey() { return localStorage.getItem(KEY_STORE) || ''; }
function saveApiKey(value) { value ? localStorage.setItem(KEY_STORE, value) : localStorage.removeItem(KEY_STORE); }
// 本机调试便利：支持用 ?key=key_id:key_secret 打开页面时自动保存登录 Key，
// 保存后从地址栏移除参数（避免 secret 留在历史记录里）。不传参数时行为不变。
telemetry.sync('读取地址栏登录凭证', function seedApiKeyFromUrl() {
  const value = (new URLSearchParams(location.search).get('key') || '').trim();
  if (!value.includes(':')) return;
  saveApiKey(value);
  history.replaceState(null, '', location.pathname);
});
function apiFetch(url, options = {}, parent = null) {
  const headers = new Headers(options.headers || {});
  const key = apiKey();
  if (key) headers.set('Authorization', `Bearer ${key}`);
  return telemetry.fetch(url, {...options, headers}, parent);
}
function selectSession(fresh = false) {
  const owner = apiKey().split(':')[0] || 'anonymous';
  const slot = `ai-yingji-session:${owner}`;
  sessionId = (!fresh && localStorage.getItem(slot)) || `sess_${globalThis.crypto?.randomUUID?.() || Date.now() + '_' + Math.random()}`;
  localStorage.setItem(slot, sessionId);
}
async function restoreSession(parent = null) {
  const generation = ++identityGeneration;
  $('trace-btn').hidden = true;
  $('trace-list').textContent = '';
  selectSession();
  $('conversation').innerHTML = '';
  $('inspector-empty').classList.remove('hidden'); $('inspector-content').classList.add('hidden');
  const span = telemetry.start('会话恢复', {}, parent);
  try {
    const response = await apiFetch(`/v1/sessions/${encodeURIComponent(sessionId)}`, {}, span);
    const data = await response.json();
    if (generation !== identityGeneration) return;
    if (!response.ok) throw new Error(data.error?.message || '会话读取失败');
    telemetry.sync('会话历史渲染', () => {
      for (const interrupted of data.interrupted_runs || []) {
        addMessage('agent', `上次运行中断，未自动续跑。请重新发送：${interrupted.question || ''}`, interrupted.run_id);
      }
      for (const turn of data.turns || []) {
        addMessage('user', turn.question);
        addMessage('agent', turn.result.answer || '未完成，请重新发送', stateLabel[turn.result.status] || turn.result.status);
      }
    }, span);
  } catch (error) {
    span.fail();
    if (generation === identityGeneration) addMessage('agent', `历史恢复失败：${error.message}，请稍后刷新重试。`);
  } finally { span.end(); }
}
function keyHint() { return apiKey() ? '' : '（未设置 API Key：在右上角填入 key_id:key_secret）'; }

function setDot(id, ok) { $(id).classList.toggle('ok', ok); $(id).classList.toggle('warn', !ok); }
function setRunStatus(status) { const el = $('run-status'); el.textContent = status === 'succeeded' ? '已完成' : status === 'cancelled' ? '已取消' : status === 'budget_exceeded' ? '超出预算' : status === 'clarify' ? '需要澄清' : status === 'partial' ? '部分完成' : status === 'running' ? '执行中' : status === 'idle' ? '待运行' : (stateLabel[status] || status); el.className = `status-pill ${status}`; }

async function loadStatus(parent = null) {
  const generation = identityGeneration;
  $('trace-btn').hidden = true;
  const span = telemetry.start('首页状态刷新', {}, parent);
  try {
    const response = await apiFetch('/v1/status', {}, span);
    if (!response.ok) {
      span.fail(); setDot('model-dot', false); setDot('vector-dot', false);
      const message = response.status === 401 ? '请配置访问凭证后检查' : '状态读取失败，配置未知';
      $('model-status').textContent = message; $('vector-status').textContent = message; return;
    }
    const data = await response.json();
    if (generation !== identityGeneration) return;
    $('trace-btn').hidden = !['admin', 'developer'].includes(data.tenant?.role);
    telemetry.sync('首页状态渲染', () => {
      const routes = data.models?.routes || {};
      const ready = Object.values(routes).filter(r => r.available).length;
      setDot('model-dot', ready > 0);
      $('model-status').textContent = ready ? `模型网关 · ${ready}/${Object.keys(routes).length} 个环节已配置` : '模型未配置，生产问答将明确失败';
      const vectorOk = data.rag?.vector_status === 'connected' && data.rag?.index_versions?.vector_matches;
      setDot('vector-dot', vectorOk);
      $('vector-status').textContent = data.rag?.index_status === 'unavailable' ? '法规索引不可用' : vectorOk ? `向量已连接 · ${data.rag?.chunks ?? 0} 条` : data.rag?.vector_enabled === false ? `BM25 模式 · ${data.rag?.chunks ?? 0} 条条款` : '向量连接尚未验证 · 检索时按实际可用后端执行';
    }, span);
  } catch (error) { span.fail(); $('model-status').textContent = `状态接口不可用 ${keyHint()}`; $('vector-status').textContent = '状态接口不可用'; }
  finally { span.end(); }
}

function renderInspector(data) {
  $('inspector-empty').classList.add('hidden'); $('inspector-content').classList.remove('hidden');
  $('loop-count').textContent = data.loop_count ?? '—'; $('entry-reason').textContent = data.entry_reason ?? '—';
  const intent = data.intent || {}; $('intent-detail').textContent = intent.intent ? `${intent.intent} · 置信度 ${(Number(intent.confidence || 0) * 100).toFixed(0)}%` : '—';
  $('task-list').innerHTML = (data.results || []).map((item, i) => `<div class="task"><div class="task-head"><b>T${i + 1} · ${esc(item.task_id)}</b><span class="task-status ${esc(item.status)}">${stateLabel[item.status] || esc(item.status)}</span></div><div class="task-cap">${esc(capabilityLabels[item.capability] || "任务能力")}<small>${esc(item.capability)}</small></div>${item.observation?.evidence ? `<div class="evidence">证据 ${item.observation.evidence.length} 条</div>` : ''}</div>`).join('') || '<span class="answer-meta">没有生成任务</span>';
  $('trace-list').innerHTML = (data.trace || []).slice(-12).map(item => `<div class="trace-item"><b>${esc(item.node_zh || eventLabels[item.event] || "执行记录")}</b><span>${esc(item.event)} · ${esc(item.task_id || item.phase || '')}</span></div>`).join('');
}

function addMessage(kind, text, meta = '') { const box = document.createElement('div'); box.className = `message ${kind}`; box.innerHTML = `<div class="bubble">${esc(text)}</div>${meta ? `<div class="answer-meta">${esc(meta)}</div>` : ''}`; $('conversation').appendChild(box); $('conversation').scrollTop = $('conversation').scrollHeight; return box; }

// 每条回答下面的“有用 / 没用”。反馈属于服务端按 run_id 记录的运行，
// 同一个 run 重复点击以最后一次为准（运维库 uniq_feedback_run），所以这里允许改主意。
function addFeedback(runId) {
  if (!runId) return;
  const box = document.createElement('div');
  box.className = 'feedback';
  box.innerHTML = `<span class="feedback-label">这条回答有用吗？</span>
    <button class="feedback-btn" data-rating="useful">👍 有用</button>
    <button class="feedback-btn" data-rating="not_useful">👎 没用</button>
    <input class="feedback-comment" type="text" maxlength="200" placeholder="补充说明（可选）" />
    <span class="feedback-state"></span>`;
  $('conversation').appendChild(box);
  const state = box.querySelector('.feedback-state');
  const comment = box.querySelector('.feedback-comment');
  box.querySelectorAll('.feedback-btn').forEach(button => telemetry.listen(button, 'click', '回答反馈', async (event, span) => {
    state.textContent = '提交中…'; state.className = 'feedback-state';
    try {
      const response = await apiFetch(`/v1/agent/${encodeURIComponent(runId)}/feedback`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({rating: button.dataset.rating, comment: comment.value.trim() || null}),
      }, span);
      const data = await response.json();
      if (!response.ok) throw new Error(data.error?.message || '提交失败');
      state.textContent = button.dataset.rating === 'useful' ? '已记录：有用' : '已记录：没用';
      state.className = 'feedback-state ok';
      box.querySelectorAll('.feedback-btn').forEach(b => b.classList.toggle('picked', b === button));
    } catch (error) { span.fail(); state.textContent = `反馈失败：${error.message}`; state.className = 'feedback-state bad'; }
  }, undefined, () => ({comment_length:comment.value.trim().length})));
  $('conversation').scrollTop = $('conversation').scrollHeight;
}

async function runQuestion(question, parent = null) {
  if (!question.trim() || currentRunId) return;
  currentRunId = `run_ui_${(globalThis.crypto?.randomUUID?.() || `${Date.now()}_${Math.random().toString(16).slice(2)}`).replaceAll('-', '').slice(0, 16)}`;
  if (!sessionId) selectSession();
  const runGeneration = ++identityGeneration;
  cancelRequested = false;
  $('question').value = question; addMessage('user', question); $('send-btn').disabled = true; $('cancel-btn').disabled = false; $('send-btn').querySelector('span').textContent = '运行中…'; setRunStatus('running');
  const loading = document.createElement('div'); loading.className = 'loading'; loading.textContent = 'Agent 正在理解、规划并逐轮调用能力…'; $('conversation').appendChild(loading);
  const span = telemetry.start('问答提交', {question_length:question.length}, parent);
  try {
    const response = await apiFetch('/v1/agent/run', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({question, run_id: currentRunId, trace_id: span.trace_id || currentRunId, session_id: sessionId})}, span);
    const data = await response.json(); loading.remove();
    if (runGeneration !== identityGeneration) return;
    if (!response.ok) throw new Error(`${data.error?.message || '请求失败'}${response.status === 401 ? ' ' + keyHint() : ''}`);
    telemetry.sync('问答响应渲染', () => {
      addMessage('agent', data.answer || (data.status === 'cancelled' ? '运行已取消。' : '未生成回答'), `${stateLabel[data.status] || data.status} · ${data.loop_count || 0} 轮 · 整合 ${data.compose_backend || '-'} · ${data.trace_id || ''}`); renderInspector(data); setRunStatus(data.status);
      if (data.run_id) addFeedback(data.run_id);
    }, span, {answer_length:(data.answer || '').length});
  } catch (error) { span.fail(); loading.remove(); if (runGeneration === identityGeneration) addMessage('agent', `请求失败：${error.message}`); setRunStatus('failed'); }
  finally { span.end(); currentRunId = null; cancelRequested = false; $('send-btn').disabled = false; $('cancel-btn').disabled = true; $('send-btn').querySelector('span').textContent = '运行 Agent'; }
}

async function cancelCurrentRun(parent = null) {
  if (!currentRunId || cancelRequested) return;
  cancelRequested = true;
  $('cancel-btn').disabled = true;
  setRunStatus('cancel_requested');
  const span = telemetry.start('取消问答', {}, parent);
  try {
    const response = await apiFetch(`/v1/agent/${encodeURIComponent(currentRunId)}/cancel`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({reason:'user_requested'})}, span);
    if (!response.ok) throw new Error('取消请求失败');
  } catch (error) {
    span.fail();
    cancelRequested = false; $('cancel-btn').disabled = false; addMessage('agent', `取消失败：${error.message}`); setRunStatus('running');
  } finally { span.end(); }
}

telemetry.listen($('query-form'), 'submit', '提交问题', (event, span) => { event.preventDefault(); return runQuestion($('question').value, span); });
telemetry.listen($('cancel-btn'), 'click', '点击取消', (event, span) => cancelCurrentRun(span));
telemetry.listen($('question'), 'keydown', '问题输入按键', event => { if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); $('query-form').requestSubmit(); } });
document.querySelectorAll('.sample').forEach(button => telemetry.listen(button, 'click', '点击示例问题', (event, span) => runQuestion(button.dataset.question, span)));
telemetry.listen($('trace-btn'), 'click', '打开追踪窗口', () => { const win = window.open('/trace', 'ai-yingji-trace', 'width=1080,height=820,resizable=yes,scrollbars=yes'); if (win) win.focus(); });
telemetry.listen($('clear-btn'), 'click', '新建会话', () => { identityGeneration++; selectSession(true); $('conversation').innerHTML = '<div class="welcome-card"><div class="welcome-icon">✦</div><div><h2>开始问答</h2><p>输入业务指标或法规问题。新建会话后，原会话历史仍保留。</p></div></div>'; $('inspector-empty').classList.remove('hidden'); $('inspector-content').classList.add('hidden'); setRunStatus('idle'); });
// restoreSession bumps identityGeneration synchronously, so it must start before loadStatus
// captures its generation; otherwise the status response is discarded as stale.
telemetry.listen($('key-btn'), 'click', '保存登录凭证', (event, span) => { saveApiKey($('api-key').value.trim()); $('api-key').value = ''; return Promise.all([restoreSession(span), loadStatus(span)]); });
telemetry.listen($('api-key'), 'keydown', '凭证输入按键', event => { if (event.key === 'Enter') { event.preventDefault(); $('key-btn').click(); } });
if (apiKey()) $('api-key').placeholder = 'API Key 已保存（覆盖请重新输入）';
telemetry.span('首页初始化', span => Promise.all([restoreSession(span), loadStatus(span)])).catch(error => console.error(error));
