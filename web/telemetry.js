/* Local-only browser spans. Explicit parents keep concurrent requests isolated. */
(function (w) {
  'use strict';
  const STORE = 'yingji-telemetry-enabled';
  const MAX_EVENTS = 2000;
  const events = [];
  let dropped = 0;
  let enabled = true;
  try { enabled = w.localStorage.getItem(STORE) !== 'false'; } catch (_) { /* storage may be blocked */ }
  const flag = new URLSearchParams(w.location.search).get('telemetry');
  if (flag === 'off' || flag === '0') enabled = false;
  if (flag === 'on' || flag === '1') enabled = true;
  const clock = () => w.performance.now();
  const id = (bytes) => {
    const values = new Uint8Array(bytes);
    w.crypto.getRandomValues(values);
    return Array.from(values, n => n.toString(16).padStart(2, '0')).join('');
  };
  // Only counts/statuses: never serialize URLs, request bodies, headers or error messages.
  const safeKeys = new Set(['question_length', 'answer_length', 'comment_length', 'row_count', 'event_count', 'http_status']);
  function safe(meta) {
    return Object.fromEntries(Object.entries(meta || {}).filter(([key, value]) => safeKeys.has(key) && typeof value === 'number' && Number.isFinite(value)));
  }
  function record(item) {
    if (events.length >= MAX_EVENTS) { events.shift(); dropped += 1; }
    events.push(item);
  }
  const noop = () => ({trace_id:null, span_id:null, end() {}, fail() {}});
  function start(name, meta = {}, parent = null) {
    if (!enabled) return noop();
    const trace_id = parent?.trace_id || id(16);
    const span_id = id(8);
    const base = {trace_id, span_id, parent_span_id:parent?.span_id || null, name, source:'web'};
    const began = clock();
    let finished = false;
    let failed = false;
    record({...base, event:'span.start', ts:new Date().toISOString(), status:'running', attributes:safe(meta)});
    return {
      trace_id, span_id,
      fail() {
        if (!failed && !finished) record({...base, event:'span.error', ts:new Date().toISOString(), status:'error'});
        failed = true;
      },
      end(extra = {}) {
        if (finished) return;
        finished = true;
        record({...base, event:'span.end', ts:new Date().toISOString(), status:failed ? 'error' : 'ok',
          duration_ms:Math.max(0, Math.round((clock() - began) * 1000) / 1000), attributes:safe(extra)});
      },
    };
  }
  async function span(name, fn, parent = null, meta = {}) {
    const ctx = start(name, meta, parent);
    try { return await fn(ctx); }
    catch (error) { ctx.fail(); throw error; }
    finally { ctx.end(); }
  }
  function sync(name, fn, parent = null, meta = {}) {
    const ctx = start(name, meta, parent);
    try { return fn(ctx); }
    catch (error) { ctx.fail(); throw error; }
    finally { ctx.end(); }
  }
  // Every page entry point (DOM, window and timer callbacks) runs inside its own span.
  // The handler runs synchronously up to its first await, so preventDefault still works.
  // A failure is recorded on that span; the error itself only goes to the local console.
  function listen(target, type, name, handler, options, meta) {
    target.addEventListener(type, (event) =>
      span(name, ctx => handler(event, ctx), null, meta ? meta(event) : {}).catch(error => w.console?.error?.(error)), options);
  }
  function every(ms, name, handler) {
    return w.setInterval(() => span(name, handler).catch(error => w.console?.error?.(error)), ms);
  }
  // Errors that escape every span: record that one happened, never the message, file or stack.
  function orphan(name) {
    if (!enabled) return;
    record({trace_id:id(16), span_id:id(8), parent_span_id:null, name, source:'web', event:'span.error',
      ts:new Date().toISOString(), status:'error', attributes:{}});
  }
  w.addEventListener?.('error', event => orphan(event?.target && event.target !== w ? '页面资源加载失败' : '页面未捕获错误'), true);
  w.addEventListener?.('unhandledrejection', () => orphan('未处理的异步异常'));
  const nativeFetch = w.fetch.bind(w);
  async function tracedFetch(input, options = {}, parent = null) {
    // Do not attach internal trace identifiers to third-party requests.
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url, w.location.href);
    if (!enabled || url.origin !== w.location.origin) return nativeFetch(input, options);
    const names = {'/v1/agent/run':'问答请求', '/v1/status':'状态请求', '/v1/ops/summary':'运维统计请求', '/v1/trace/latest':'追踪请求'};
    const path = url.pathname;
    const name = names[path] || (path.endsWith('/cancel') ? '取消请求' : path.endsWith('/feedback') ? '反馈请求'
      : path.startsWith('/v1/sessions/') ? '会话读取请求'
      : path.startsWith('/v1/traces/') ? (url.searchParams.get('export') ? '追踪导出请求' : '追踪请求') : '接口请求');
    const ctx = start(name, {}, parent);
    let status;
    try {
      const headers = new Headers(typeof Request !== 'undefined' && input instanceof Request ? input.headers : undefined);
      new Headers(options.headers || {}).forEach((value, key) => headers.set(key, value));
      headers.set('X-Trace-Id', ctx.trace_id);
      headers.set('X-Parent-Span-Id', ctx.span_id);
      const response = await nativeFetch(input, {...options, headers});
      status = response.status;
      if (!response.ok) ctx.fail();
      return response;
    } catch (error) { ctx.fail(); throw error; }
    finally { ctx.end({http_status:status}); }
  }
  function saveBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = w.document.createElement('a');
    link.href = url; link.download = filename;
    link.click();
    w.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function download() {
    saveBlob(new Blob([JSON.stringify(api.export(), null, 2)], {type:'application/json'}), `yingji-web-trace-${Date.now()}.json`);
  }
  const api = {
    start, span, sync, listen, every, saveBlob, fetch:tracedFetch, download,
    export:() => ({schema_version:1, source:'web', enabled, dropped_events:dropped, events:JSON.parse(JSON.stringify(events))}),
    clear() { events.length = 0; dropped = 0; },
    setEnabled(value) {
      enabled = Boolean(value);
      try { w.localStorage.setItem(STORE, String(enabled)); } catch (_) { /* no persistence */ }
      const toggle = w.document.getElementById?.('telemetry-toggle');
      if (toggle) toggle.textContent = enabled ? '关闭前端追踪' : '开启前端追踪';
    },
  };
  w.YingjiTelemetry = w.yingjiTelemetry = api;
  function controls() {
    const bar = w.document.createElement('div');
    bar.className = 'telemetry-controls';
    const downloadButton = w.document.createElement('button');
    downloadButton.type = 'button'; downloadButton.textContent = '下载前端追踪';
    downloadButton.addEventListener('click', download);
    const toggle = w.document.createElement('button');
    toggle.type = 'button'; toggle.id = 'telemetry-toggle';
    toggle.textContent = enabled ? '关闭前端追踪' : '开启前端追踪';
    toggle.addEventListener('click', () => api.setEnabled(!enabled));
    bar.append(downloadButton, toggle);
    w.document.body.appendChild(bar);
  }
  if (w.document.readyState === 'loading') w.document.addEventListener('DOMContentLoaded', controls, {once:true});
  else controls();
})(window);
