"""评测看板：根据评分结果生成可离线打开的单文件 HTML。

  write_batch_dashboard   evals/runs/<批次>/dashboard.html   单批次看板（指标、分类型、图表、逐题明细与中文运行轨迹）
  write_index             evals/runs/index.html               全部批次汇总与指标对比

页面不加载任何外部资源；数据以 JSON 内嵌，页面脚本只用 textContent 写入数据，不拼接 HTML。
"""
from __future__ import annotations

import json
from pathlib import Path

from . import common

CATEGORY_ORDER = ['SQL单轮', 'RAG单轮', '组合单轮', '多轮对话', '路由边界']
TRACE_FIELDS = (('route', '环节'), ('model', '模型'), ('mode', '模式'), ('status', '状态'),
                ('row_count', '行数'), ('evidence_count', '证据数'))


def _order(names):
    return sorted(names, key=lambda c: (CATEGORY_ORDER.index(c) if c in CATEGORY_ORDER else len(CATEGORY_ORDER), c))


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _event_info(event):
    parts = [f'{label} {event[key]}' for key, label in TRACE_FIELDS if event.get(key) not in (None, '')]
    usage = event.get('usage') if isinstance(event.get('usage'), dict) else {}
    prompt, completion, total = usage.get('prompt_tokens'), usage.get('completion_tokens'), usage.get('total_tokens')
    if prompt is not None and completion is not None:
        parts.append(f'tokens 输入 {prompt} / 输出 {completion}')
    elif total is not None:
        parts.append(f'tokens 合计 {total}')
    elif prompt is not None or completion is not None:
        parts.append(f"tokens 输入 {prompt if prompt is not None else '缺失'} / 输出 {completion if completion is not None else '缺失'}")
    if event.get('event') == 'trace.collection.error' and event.get('reason'):
        parts.append(str(event['reason']))
    if event.get('error'):
        parts.append('错误 ' + str(event['error'])[:120])
    return '；'.join(parts)[:240]


def _trace(response):
    return [{'seq': event.get('seq'), 't': _num(event.get('t_ms')), 'dur': _num(event.get('latency_ms')),
             'name': event.get('node_zh') or event.get('event'), 'event': event.get('event'),
             'info': _event_info(event), 'collect': event.get('event') == 'trace.collection.error'}
            for event in (response or {}).get('trace') or []]


def _evidence(response):
    out = []
    for result in (response or {}).get('results') or []:
        if result.get('capability') != common.RAG_CAPABILITY:
            continue
        for item in (result.get('observation') or {}).get('evidence') or []:
            out.append({'n': item.get('n'), 'title': item.get('title'), 'citation': item.get('citation'),
                        'chunk': item.get('chunk_id'), 'text': (item.get('snippet') or '')[:300]})
    return out


def _gold_text(gold):
    compare = gold.get('compare')

    def row(cells):
        return ' | '.join('／'.join(options) for options in cells)

    columns = ' | '.join(gold.get('columns') or [])
    if compare == 'scalar':
        return f"标准值：{gold.get('value')}"
    if compare in ('rows', 'keyset'):
        head = f"列：{columns}（{'不要求顺序' if compare == 'rows' else '按条目集合比较，不要求顺序'}）"
        return '\n'.join([head] + [row(r) for r in gold.get('rows', [])[:20]])
    if compare == 'ordered':
        lines = [f"列：{columns}；取前 {gold.get('limit')} 行"
                 + ('（可多返回其余行，前几行须正确）' if gold.get('allow_extra_rows') else '')]
        lines += ['必须出现：' + row(r) for r in gold.get('must_rows', [])]
        pool = gold.get('tie_pool', [])
        lines += ['并列可选：' + row(r) for r in pool[:50]]
        if len(pool) > 50:
            lines.append(f'……其余 {len(pool) - 50} 行并列可选行未列出')
        if gold.get('tie_note'):
            lines.append(gold['tie_note'])
        return '\n'.join(lines)
    return ''


def _batch_data(out_dir, manifest, cases):
    report = json.loads((out_dir / 'report.json').read_text(encoding='utf-8'))
    batch = json.loads((out_dir / 'batch.json').read_text(encoding='utf-8'))
    scores = common.read_jsonl(out_dir / 'scores.jsonl')
    runs = {(r['case_id'], r['repeat'], r['turn']): r for r in common.read_jsonl(out_dir / 'runs.jsonl')}
    gold = {t['id']: t['gold'] for case in cases for turn in case['turns'] for t in turn['targets']}
    by_kind = {kind: [row for row in scores if row['kind'] == kind] for kind in ('route', 'sql', 'rag', 'run')}

    def key(row):
        return (row['case_id'], row['repeat'], row['turn'])

    index = {kind: {} for kind in by_kind}
    for kind, rows in by_kind.items():
        for row in rows:
            index[kind].setdefault(key(row), []).append(row)

    def turn_order(k):
        category = index['route'][k][0]['category']
        return (CATEGORY_ORDER.index(category) if category in CATEGORY_ORDER else len(CATEGORY_ORDER), k)

    turns = []
    for k in sorted(index['route'], key=turn_order):
        route = index['route'][k][0]
        run_row = (index['run'].get(k) or [{}])[0]
        record = runs.get(k) or {}
        response = record.get('response') or {}
        sql = [{'target': r['target'], 'correct': r['correct'], 'reason': r.get('reason'), 'node': r.get('node_zh'),
                'requirement': r.get('requirement'), 'reference_sql': gold.get(r['target'], {}).get('reference_sql'),
                'gold': _gold_text(gold.get(r['target'], {})),
                'actual': [{'sql': (q or {}).get('sql'), 'params': (q or {}).get('params'), 'rows': rows or []}
                           for q, rows in zip(r.get('actual_sql') or [], r.get('actual_rows') or [])]}
               for r in index['sql'].get(k, [])]
        rag = [{'target': r['target'], 'recall': r.get('recall_at_5'), 'groups': r.get('groups') or [],
                'top5': r.get('top5_chunks') or [], 'score': r.get('final_score'), 'model_score': r.get('model_score'),
                'manual': r.get('manual_review'), 'judge': r.get('judge_reason') or r.get('judge_error'),
                'node': r.get('node_zh'), 'points': gold.get(r['target'], {}).get('answer_points') or [],
                'forbidden': gold.get(r['target'], {}).get('forbidden') or []}
               for r in index['rag'].get(k, [])]
        recalls = [x['recall'] for x in rag if x['recall'] is not None]
        sat = [x['score'] for x in rag if x['score'] is not None]
        turns.append({
            'key': f'{k[0]}|{k[1]}|{k[2]}', 'case': k[0], 'repeat': k[1], 'turn': k[2],
            'category': route['category'], 'subcategory': route.get('subcategory'), 'question': route['question'],
            'status': record.get('status') or '未执行', 'outcome': record.get('outcome'), 'error': record.get('error'),
            'latency': run_row.get('latency_s'), 'complete': bool(run_row.get('complete')),
            'run_id': route.get('run_id'), 'trace_id': route.get('trace_id'),
            'route': {'expected': route.get('expected_path') or route.get('expected_mode'),
                      'actual': route.get('actual_path') or route.get('actual_mode'),
                      'expected_caps': route.get('expected_capabilities'), 'actual_caps': route.get('actual_capabilities'),
                      'correct': route['correct']},
            'sql': sql, 'rag': rag,
            'sql_ok': sum(1 for x in sql if x['correct']), 'sql_n': len(sql),
            'recall': min(recalls) if recalls else None, 'sat': min(sat) if sat else None,
            'sat_pending': any(x['score'] is None for x in rag),
            'cost': {'tokens': run_row.get('llm_tokens_observed'), 'prompt': run_row.get('llm_prompt_tokens'),
                     'completion': run_row.get('llm_completion_tokens'), 'complete': run_row.get('tokens_complete'),
                     'missing': run_row.get('llm_usage_missing_routes') or [], 'requests': run_row.get('requests') or {}},
            'answer': response.get('answer'), 'evidence': _evidence(response), 'trace': _trace(response),
        })

    categories = []
    for name in _order({t['category'] for t in turns}):
        group = [t for t in turns if t['category'] == name]
        runs_in = [r for r in by_kind['run'] if r['category'] == name]
        done = [r['latency_s'] for r in runs_in if r.get('complete') and r.get('latency_s') is not None]
        metered = [r for r in runs_in if r.get('tokens_complete')]
        rag_rows = [r for r in by_kind['rag'] if r['category'] == name]
        scored = [r['final_score'] for r in rag_rows if r.get('final_score') is not None]
        categories.append({
            'name': name, 'cases': len({t['case'] for t in group}), 'turns': len(group),
            'route_ok': sum(t['route']['correct'] for t in group), 'route_n': len(group),
            'sql_ok': sum(t['sql_ok'] for t in group), 'sql_n': sum(t['sql_n'] for t in group),
            'recall': common.mean(r['recall_at_5'] for r in rag_rows), 'rag_n': len(rag_rows),
            'sat': common.mean(scored) if len(scored) == len(rag_rows) else None, 'sat_scored': len(scored),
            'tokens': common.mean(r['llm_tokens_observed'] for r in runs_in) if runs_in and len(metered) == len(runs_in) else None,
            'tokens_lower': sum(r.get('llm_tokens_observed') or 0 for r in runs_in),
            'requests': common.mean(r.get('requests_total') or 0 for r in runs_in),
            'lat_mean': common.mean(done), 'lat_p50': common.p50(done), 'lat_p95': common.p95(done),
            'lat_n': len(done), 'runs': len(runs_in)})

    failures = [{**f, 'key': f"{f['case_id']}|{f['repeat']}|{f['turn']}"} for f in report.get('failures', [])]
    return {
        'meta': {'batch': report['batch'], 'mode': report['mode'], 'repeat': report['repeat'], 'scored_at': report['scored_at'],
                 'dataset_version': report['dataset']['version'], 'business_date': report['dataset']['freeze']['business_date'],
                 'fingerprint': report['system']['fingerprint'], 'transport': report['system']['transport'],
                 'started_at': batch.get('started_at'), 'ended_at': batch.get('ended_at'),
                 'completeness': report['completeness'], 'judge_model': report['rag_satisfaction'].get('judge_model')},
        'report': {k: report[k] for k in ('routing', 'sql', 'rag_recall', 'rag_satisfaction', 'cost', 'latency', 'review')},
        'categories': categories, 'paths': list(common.ROUTE_PATHS), 'path_zh': common.PATH_ZH,
        'turns': turns, 'failures': failures,
    }


def _embed(data):
    # '<' only occurs inside JSON strings; \u003c keeps the JSON valid and the data block unterminable.
    return json.dumps(data, ensure_ascii=False, default=str).replace('<', '\\u003c')


def write_batch_dashboard(out_dir, manifest, cases):
    out_dir = Path(out_dir)
    data = _batch_data(out_dir, manifest, cases)
    page = (BATCH_TEMPLATE.replace('__STYLE__', STYLE)
            .replace('__TITLE__', f"评测看板 · {data['meta']['batch']}")
            .replace('__COMMON_JS__', COMMON_JS).replace('__DATA__', _embed(data)))
    path = out_dir / 'dashboard.html'
    path.write_text(page, encoding='utf-8')
    return path


def write_index(runs_root):
    runs_root = Path(runs_root)
    batches = []
    for report_path in sorted(runs_root.glob('*/report.json')):
        report = json.loads(report_path.read_text(encoding='utf-8'))
        cost, lat, sat = report['cost'], report['latency'], report['rag_satisfaction']
        batches.append({
            'batch': report['batch'], 'mode': report['mode'], 'scored_at': report['scored_at'],
            'has_dashboard': (report_path.parent / 'dashboard.html').exists(),
            'partial': report['completeness']['partial_report'], 'notes': report['completeness'].get('notes') or [],
            'turns': report['completeness']['expected_turns'], 'recorded': report['completeness']['recorded_turns'],
            'route_pct': report['routing']['accuracy_pct'], 'route': f"{report['routing']['correct']} / {report['routing']['total']}",
            'sql_pct': report['sql']['accuracy_pct'], 'sql': f"{report['sql']['correct']} / {report['sql']['total']}",
            'recall': report['rag_recall']['mean_recall_at_5'], 'rag_n': report['rag_recall']['targets'],
            'sat': sat.get('mean_score'), 'sat_pending': sat.get('pending'),
            'tokens': cost.get('mean_llm_tokens_per_run'), 'coverage': cost.get('metering_coverage_pct'),
            'requests': cost.get('mean_requests_per_run'),
            'single_mean': lat['single']['mean_s'], 'single_p50': lat['single'].get('p50_s'),
            'single_p95': lat['single']['p95_s'], 'multi_group_p50': lat['multi_group'].get('p50_s'),
            'multi_group_p95': lat['multi_group']['p95_s'], 'fingerprint': report['system']['fingerprint'][:12]})
    batches.sort(key=lambda b: b['scored_at'])
    page = (INDEX_TEMPLATE.replace('__STYLE__', STYLE).replace('__COMMON_JS__', COMMON_JS)
            .replace('__DATA__', _embed({'batches': batches})))
    path = runs_root / 'index.html'
    runs_root.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding='utf-8')
    return path


STYLE = r"""
:root { color-scheme: light;
  --page:#f9f9f7; --surface-1:#fcfcfb; --surface-2:#f0efec; --text-primary:#0b0b0b; --text-secondary:#52514e;
  --muted:#898781; --grid:#e1e0d9; --axis:#c3c2b7; --border:rgba(11,11,11,.10); --series-1:#2a78d6;
  --seq-1:#86b6ef; --seq-2:#5598e7; --seq-3:#2a78d6; --seq-4:#1c5cab; --seq-5:#0d366b;
  --seq-ink-1:#0b0b0b; --seq-ink-2:#0b0b0b; --seq-ink-3:#ffffff; --seq-ink-4:#ffffff; --seq-ink-5:#ffffff;
  --good:#0ca30c; --warning:#fab219; --serious:#ec835a; --critical:#d03b3b; --scrim:rgba(11,11,11,.32); }
@media (prefers-color-scheme: dark) { :root:where(:not([data-theme="light"])) { color-scheme: dark;
  --page:#0d0d0d; --surface-1:#1a1a19; --surface-2:#242422; --text-primary:#f0efec; --text-secondary:#c3c2b7;
  --muted:#898781; --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10); --series-1:#3987e5;
  --seq-1:#184f95; --seq-2:#256abf; --seq-3:#3987e5; --seq-4:#6da7ec; --seq-5:#b7d3f6;
  --seq-ink-1:#ffffff; --seq-ink-2:#ffffff; --seq-ink-3:#ffffff; --seq-ink-4:#0b0b0b; --seq-ink-5:#0b0b0b; --scrim:rgba(0,0,0,.55); } }
:root[data-theme="dark"] { color-scheme: dark;
  --page:#0d0d0d; --surface-1:#1a1a19; --surface-2:#242422; --text-primary:#f0efec; --text-secondary:#c3c2b7;
  --muted:#898781; --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10); --series-1:#3987e5;
  --seq-1:#184f95; --seq-2:#256abf; --seq-3:#3987e5; --seq-4:#6da7ec; --seq-5:#b7d3f6;
  --seq-ink-1:#ffffff; --seq-ink-2:#ffffff; --seq-ink-3:#ffffff; --seq-ink-4:#0b0b0b; --seq-ink-5:#0b0b0b; --scrim:rgba(0,0,0,.55); }
* { box-sizing: border-box; }
body { margin:0; background:var(--page); color:var(--text-primary); font:14px/1.55 system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }
a { color:var(--series-1); }
header.top { display:flex; flex-wrap:wrap; align-items:flex-start; justify-content:space-between; gap:12px; padding:20px 28px 8px; }
header.top h1 { margin:0; font-size:20px; font-weight:600; }
.meta { color:var(--text-secondary); font-size:13px; margin-top:4px; }
.meta span + span::before { content:"·"; margin:0 6px; color:var(--muted); }
main { padding:8px 28px 40px; display:grid; gap:20px; }
.card { background:var(--surface-1); border:1px solid var(--border); border-radius:10px; padding:16px 18px; min-width:0; }
.card h2 { margin:0 0 2px; font-size:15px; font-weight:600; }
.card .sub { color:var(--text-secondary); font-size:12.5px; margin-bottom:10px; }
.grid2 { display:grid; grid-template-columns:repeat(auto-fit,minmax(440px,1fr)); gap:20px; }
.kpis { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:12px; }
@media (max-width:900px) { .kpis { grid-template-columns:repeat(2,minmax(0,1fr)); } .grid2 { grid-template-columns:1fr; } }
.nowrap { white-space:nowrap; }
.tile { background:var(--surface-1); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }
.tile .label { color:var(--text-secondary); font-size:12.5px; }
.tile .value { font-size:26px; font-weight:600; margin-top:2px; }
.tile .value small { font-size:14px; font-weight:500; color:var(--text-secondary); margin-left:4px; }
.tile .detail { color:var(--muted); font-size:12px; margin-top:2px; }
.banner { display:flex; gap:10px; align-items:flex-start; border:1px solid var(--border); border-left:4px solid var(--warning);
  background:var(--surface-1); border-radius:8px; padding:10px 14px; }
.banner .icon { color:var(--warning); font-weight:700; }
table { border-collapse:collapse; width:100%; }
th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--grid); vertical-align:top; }
th { color:var(--text-secondary); font-weight:500; font-size:12.5px; white-space:nowrap; }
td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
tbody tr.clickable { cursor:pointer; }
tbody tr.clickable:hover, tbody tr.clickable:focus { background:var(--surface-2); outline:none; }
.mark-ok::before { content:"✓"; color:var(--good); font-weight:700; margin-right:4px; }
.mark-bad::before { content:"✗"; color:var(--critical); font-weight:700; margin-right:4px; }
.mark-warn::before { content:"▲"; color:var(--warning); margin-right:4px; }
.muted { color:var(--muted); }
.secondary { color:var(--text-secondary); }
.filters { display:flex; flex-wrap:wrap; gap:10px; align-items:center; margin-bottom:10px; }
select, input[type=search], button { font:inherit; color:var(--text-primary); background:var(--surface-1); border:1px solid var(--border);
  border-radius:6px; padding:5px 9px; }
button { cursor:pointer; }
button:hover { background:var(--surface-2); }
details.datatable { margin-top:8px; }
details.datatable summary { cursor:pointer; color:var(--text-secondary); font-size:12.5px; }
.chart svg { display:block; width:100%; height:auto; overflow:visible; }
.chart text { fill:var(--text-secondary); font-size:11.5px; }
.chart .axis-label { fill:var(--muted); }
.chart line.grid { stroke:var(--grid); stroke-width:1; }
.chart line.axis { stroke:var(--axis); stroke-width:1; }
.legend { display:flex; flex-wrap:wrap; gap:14px; font-size:12px; color:var(--text-secondary); margin:4px 0 6px; }
.legend i { display:inline-block; vertical-align:-1px; margin-right:5px; }
.tooltip { position:fixed; pointer-events:none; z-index:30; background:var(--surface-1); color:var(--text-primary);
  border:1px solid var(--border); border-radius:6px; padding:6px 9px; font-size:12px; box-shadow:0 4px 14px rgba(0,0,0,.14);
  max-width:320px; white-space:pre-line; display:none; }
.focusable:focus { outline:2px solid var(--series-1); outline-offset:2px; }
.scrim { position:fixed; inset:0; background:var(--scrim); z-index:20; display:none; }
aside.drawer { position:fixed; top:0; right:0; bottom:0; width:min(780px,100%); background:var(--surface-1); z-index:25;
  border-left:1px solid var(--border); overflow:auto; padding:18px 22px 40px; display:none; }
aside.drawer h3 { margin:18px 0 6px; font-size:14px; }
aside.drawer { padding-top:0; }
.drawer-head { position:sticky; top:0; z-index:1; background:var(--surface-1); display:flex; justify-content:space-between;
  align-items:center; gap:12px; padding:14px 0 10px; border-bottom:1px solid var(--grid); margin-bottom:10px; }
.drawer-head h2 { margin:0; font-size:18px; }
pre { white-space:pre-wrap; word-break:break-all; background:var(--surface-2); border-radius:6px; padding:8px 10px; margin:4px 0;
  font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; }
.answer { white-space:pre-wrap; background:var(--surface-2); border-radius:6px; padding:8px 10px; }
.trace-row { display:grid; grid-template-columns:56px 150px 1fr 170px; gap:8px; align-items:center; padding:3px 0;
  border-bottom:1px solid var(--grid); font-size:12.5px; }
.trace-row.collect { color:var(--muted); }
.trace-row .t { text-align:right; font-variant-numeric:tabular-nums; color:var(--text-secondary); }
.track { position:relative; height:10px; background:var(--surface-2); border-radius:5px; }
.track .span { position:absolute; top:1px; height:8px; background:var(--series-1); border-radius:4px; min-width:3px; }
.track .dot { position:absolute; top:1px; width:8px; height:8px; margin-left:-4px; border-radius:50%; background:var(--text-secondary); }
.pill { display:inline-block; border:1px solid var(--border); border-radius:999px; padding:0 8px; font-size:12px; color:var(--text-secondary); }
.kv { display:grid; grid-template-columns:120px 1fr; gap:4px 12px; font-size:13px; }
.kv div:nth-child(odd) { color:var(--text-secondary); }
.empty { color:var(--muted); padding:16px 0; }
"""

COMMON_JS = r"""
const DATA = JSON.parse(document.getElementById('data').textContent);
const $ = (sel, root = document) => root.querySelector(sel);
const SVG = 'http://www.w3.org/2000/svg';
function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') node.className = v; else if (k === 'text') node.textContent = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v); else node.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined) node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return node;
}
function s(tag, attrs = {}, parent) {
  const node = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined) node.setAttribute(k, v);
  if (parent) parent.append(node);
  return node;
}
const fmt = {
  pct: v => v === null || v === undefined ? '不适用' : `${(+v).toFixed(1)}%`,
  num: (v, d = 2) => v === null || v === undefined ? '不适用' : (+v).toFixed(d),
  int: v => v === null || v === undefined ? '不适用' : Math.round(v).toLocaleString('zh-CN'),
  sec: v => v === null || v === undefined ? '不适用' : `${(+v).toFixed(2)}s`,
};
// Axis scale with round steps (1/2/5 × 10^k); labels carry exactly the step's decimals.
function niceScale(v, target = 4, integer = false) {
  if (!v || v <= 0) v = 1;
  const raw = v / target, p = Math.pow(10, Math.floor(Math.log10(raw)));
  let step = [1, 2, 5, 10].map(m => m * p).find(x => x >= raw - 1e-12);
  if (integer) step = Math.max(1, Math.round(step));
  const max = Math.ceil(v / step - 1e-9) * step;
  const ticks = []; for (let t = 0; t <= max + 1e-9; t += step) ticks.push(+t.toFixed(10));
  return { max, ticks, dec: Math.max(0, -Math.floor(Math.log10(step) + 1e-9)) };
}
function tickLabel(v, dec = 0) {
  return Math.abs(v) >= 10000 ? `${(v / 1000).toFixed(0)}K` : v.toLocaleString('zh-CN', { minimumFractionDigits: dec, maximumFractionDigits: dec });
}
const STATUS_ZH = { succeeded: '完成', partial: '部分完成', failed: '失败', clarify: '澄清', cancelled: '已取消',
  budget_exceeded: '预算耗尽', client_timeout: '客户端超时', connection_error: '连接失败', exception: '异常' };
function statusZh(v) { return STATUS_ZH[v] || (String(v || '').startsWith('http_') ? `接口错误 ${String(v).slice(5)}` : (v || '未执行')); }
function capsZh(caps) { return caps && caps.length ? caps.join('、') : '不调用领域能力'; }
const tooltip = h('div', { class: 'tooltip', role: 'status' });
document.body.append(tooltip);
function attachTip(node, text) {
  node.classList?.add('focusable');
  node.setAttribute('tabindex', '0');
  const show = e => {
    tooltip.textContent = text; tooltip.style.display = 'block';
    const r = e.clientX !== undefined && e.type !== 'focus' ? { x: e.clientX, y: e.clientY } : (() => { const b = node.getBoundingClientRect(); return { x: b.right, y: b.top }; })();
    const w = tooltip.offsetWidth, hgt = tooltip.offsetHeight;
    tooltip.style.left = `${Math.min(window.innerWidth - w - 8, r.x + 12)}px`;
    tooltip.style.top = `${Math.max(8, r.y - hgt - 10)}px`;
  };
  const hide = () => { tooltip.style.display = 'none'; };
  node.addEventListener('mousemove', show); node.addEventListener('focus', show);
  node.addEventListener('mouseleave', hide); node.addEventListener('blur', hide);
}
function barPath(x, y, w, hgt, horizontal) {
  const r = Math.min(4, horizontal ? w / 2 : hgt / 2, horizontal ? hgt / 2 : w / 2);
  if (horizontal) return `M${x},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + hgt - r}Q${x + w},${y + hgt} ${x + w - r},${y + hgt}H${x}Z`;
  return `M${x},${y + hgt}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + hgt}Z`;
}
function dataTable(columns, rows) {
  return h('details', { class: 'datatable' }, h('summary', { text: '查看数据表' }),
    h('table', {}, h('thead', {}, h('tr', {}, columns.map(c => h('th', { class: c.num ? 'num' : null, text: c.label })))),
      h('tbody', {}, rows.map(r => h('tr', {}, columns.map(c => h('td', { class: c.num ? 'num' : null, text: r[c.key] })))))));
}
function themeToggle() {
  const order = ['auto', 'light', 'dark']; const label = { auto: '跟随系统', light: '浅色', dark: '深色' };
  let mode = 'auto';
  const btn = h('button', { type: 'button', text: `主题：${label[mode]}`, onclick: () => {
    mode = order[(order.indexOf(mode) + 1) % 3];
    if (mode === 'auto') document.documentElement.removeAttribute('data-theme'); else document.documentElement.setAttribute('data-theme', mode);
    btn.textContent = `主题：${label[mode]}`;
  } });
  return btn;
}
"""

BATCH_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title><style>__STYLE__</style></head>
<body>
<header class="top"><div><h1 id="title"></h1><div class="meta" id="meta"></div></div><div id="tools"></div></header>
<main id="main"></main>
<div class="scrim" id="scrim"></div><aside class="drawer" id="drawer" role="dialog" aria-modal="true" aria-labelledby="drawer-title"></aside>
<script type="application/json" id="data">__DATA__</script>
<script>
__COMMON_JS__
const M = DATA.meta, R = DATA.report;
$('#title').textContent = `评测看板 · ${M.batch}`;
const metaItems = [M.mode === 'formal' ? '正式批次' : '调试批次', `评测集 ${M.dataset_version}`, `业务基准日 ${M.business_date}`,
  `重复 ${M.repeat} 次`, `评分 ${M.scored_at.replace('T', ' ').slice(0, 19)}`, `被测系统配置 ${M.fingerprint.slice(0, 12)}`];
metaItems.forEach(t => $('#meta').append(h('span', { text: t })));
$('#tools').append(themeToggle());
const main = $('#main');

// ---------------------------------------------------------------- completeness
const C = M.completeness;
const warn = [];
if (C.partial_report) warn.push(`部分报告：应有 ${C.expected_turns} 轮，已记录 ${C.recorded_turns} 轮，缺失 ${C.missing_turns.length} 轮，满意度待评分 ${C.satisfaction_pending} 项。`);
(C.notes || []).forEach(n => warn.push(n));
if (warn.length) main.append(h('div', { class: 'banner' }, h('span', { class: 'icon', text: '▲' }),
  h('div', {}, h('strong', { text: '注意 ' }), warn.join(' '))));

// ---------------------------------------------------------------- KPI row
const lat = R.latency, cost = R.cost, sat = R.rag_satisfaction;
const tiles = [
  ['路由准确率（工具路径）', fmt.pct(R.routing.accuracy_pct), `${R.routing.correct} / ${R.routing.total} 轮；按实际执行的工具判定`],
  ['SQL 准确率', fmt.pct(R.sql.accuracy_pct), `${R.sql.correct} / ${R.sql.total} 个目标`],
  ['RAG 证据召回 Recall@5', fmt.num(R.rag_recall.mean_recall_at_5, 3), `${R.rag_recall.targets} 个目标均值；全中 ${R.rag_recall.full_hit_targets}，零命中 ${R.rag_recall.zero_hit_targets}`],
  ['RAG 答案满意度', sat.mean_score === null ? (sat.scored ? `${fmt.num(sat.mean_score_scored_only)}*` : '待评分') : fmt.num(sat.mean_score), sat.pending ? `已评 ${sat.scored} 项，待评分 ${sat.pending} 项（*非最终）` : `${sat.targets} 个目标，满分 5`, '/ 5'],
  ['平均业务 LLM tokens', cost.mean_llm_tokens_per_run === null ? '计量不完整' : fmt.int(cost.mean_llm_tokens_per_run), `计量覆盖 ${fmt.pct(cost.metering_coverage_pct)}；已观测 ${fmt.int(cost.observed_llm_tokens_lower_bound)}`],
  ['平均模型请求次数', fmt.num(cost.mean_requests_per_run), `LLM ${fmt.num(cost.mean_requests_by_kind.llm)} · Embedding ${fmt.num(cost.mean_requests_by_kind.embedding)} · 重排 ${fmt.num(cost.mean_requests_by_kind.rerank)}`],
  ['单轮时延 P50', fmt.sec(lat.single.p50_s), `均值 ${fmt.sec(lat.single.mean_s)} · P95 ${fmt.sec(lat.single.p95_s)}；成功 ${lat.single.n}，失败 ${lat.single.failed_n}`],
  ['多轮每轮时延 P50', fmt.sec(lat.multi_per_turn.p50_s), `均值 ${fmt.sec(lat.multi_per_turn.mean_s)} · P95 ${fmt.sec(lat.multi_per_turn.p95_s)}；成功 ${lat.multi_per_turn.n} 轮`],
  ['多轮整组时延 P50', fmt.sec(lat.multi_group.p50_s), `均值 ${fmt.sec(lat.multi_group.mean_s)} · P95 ${fmt.sec(lat.multi_group.p95_s)}；完整 ${lat.multi_group.n} 组`],
];
main.append(h('section', { class: 'kpis', 'aria-label': '指标总览' }, tiles.map(([label, value, detail, unit]) =>
  h('div', { class: 'tile' }, h('div', { class: 'label', text: label }),
    h('div', { class: 'value' }, value, unit ? h('small', { text: unit }) : null), h('div', { class: 'detail', text: detail })))));

// ---------------------------------------------------------------- by category
const cats = DATA.categories;
const ratio = (ok, n) => n ? `${ok} / ${n}（${(100 * ok / n).toFixed(1)}%）` : '—';
const catCols = [
  { key: 'name', label: '类型' }, { key: 'cases', label: '用例', num: true }, { key: 'turns', label: '轮', num: true },
  { key: 'route', label: '路径正确', num: true }, { key: 'sql', label: 'SQL 正确', num: true },
  { key: 'recall', label: 'Recall@5', num: true }, { key: 'sat', label: '满意度', num: true },
  { key: 'tokens', label: '平均 tokens', num: true }, { key: 'requests', label: '平均请求', num: true },
  { key: 'lat', label: '时延 均值 / P50 / P95', num: true }];
const catRows = cats.map(c => ({ name: c.name, cases: c.cases, turns: c.turns, route: ratio(c.route_ok, c.route_n),
  sql: c.sql_n ? ratio(c.sql_ok, c.sql_n) : '—', recall: c.rag_n ? fmt.num(c.recall, 3) : '—',
  sat: c.rag_n ? (c.sat === null ? `待评分（已评 ${c.sat_scored}）` : fmt.num(c.sat)) : '—',
  tokens: c.tokens === null ? `计量不完整（≥ ${fmt.int(c.tokens_lower)}）` : fmt.int(c.tokens), requests: fmt.num(c.requests),
  lat: c.lat_n ? `${fmt.sec(c.lat_mean)} / ${fmt.sec(c.lat_p50)} / ${fmt.sec(c.lat_p95)}` : '—' }));
main.append(h('section', { class: 'card' }, h('h2', { text: '分类型结果' }),
  h('div', { class: 'sub', text: '各指标使用各自的分母；“—”表示该类型没有这项目标。多轮时延为每轮。' }),
  h('div', { style: 'overflow-x:auto' }, h('table', {}, h('thead', {}, h('tr', {}, catCols.map(c => h('th', { class: c.num ? 'num' : null, text: c.label })))),
    h('tbody', {}, catRows.map(r => h('tr', {}, catCols.map(c => h('td', { class: c.num ? 'num' : null, text: r[c.key] })))))))));

// ---------------------------------------------------------------- charts
const charts = h('section', { class: 'grid2' });
main.append(charts);

function card(title, sub, ...body) { const c = h('div', { class: 'card chart' }, h('h2', { text: title }), h('div', { class: 'sub', text: sub }), ...body); charts.append(c); return c; }

// routing confusion heatmap (sequential, share of each expected tool path)
(function confusion() {
  const paths = DATA.paths, conf = R.routing.confusion;
  const actual = [...paths, ...new Set(Object.values(conf).flatMap(r => Object.keys(r)).filter(a => !paths.includes(a)))];
  const rows = paths.filter(m => conf[m]);
  if (!rows.length) return card('路由混淆矩阵', '没有路由数据。');
  const cell = 52, left = 96, top = 70, W = left + actual.length * cell + 40, H = top + rows.length * cell + 8;
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': '路由混淆矩阵', style: `max-width:${W}px` });
  actual.forEach((a, j) => {
    const t = s('text', { x: left + j * cell + cell / 2, y: top - 8, 'text-anchor': 'start', transform: `rotate(-35 ${left + j * cell + cell / 2} ${top - 8})` }, svg);
    t.textContent = DATA.path_zh[a] || a;
  });
  rows.forEach((m, i) => {
    const t = s('text', { x: left - 8, y: top + i * cell + cell / 2 + 4, 'text-anchor': 'end' }, svg); t.textContent = DATA.path_zh[m] || m;
    const total = Object.values(conf[m]).reduce((a, b) => a + b, 0);
    actual.forEach((a, j) => {
      const n = conf[m][a] || 0, share = total ? n / total : 0;
      const step = n ? Math.min(5, Math.max(1, Math.ceil(share * 5))) : 0;
      const g = s('g', {}, svg);
      s('rect', { x: left + j * cell + 1, y: top + i * cell + 1, width: cell - 2, height: cell - 2, rx: 4,
        fill: step ? `var(--seq-${step})` : 'var(--surface-2)' }, g);
      const label = s('text', { x: left + j * cell + cell / 2, y: top + i * cell + cell / 2 + 4, 'text-anchor': 'middle',
        style: `fill:${step ? `var(--seq-ink-${step})` : 'var(--muted)'};font-weight:${a === m ? 600 : 400}` }, g);
      label.textContent = n;
      attachTip(g, `金标 ${DATA.path_zh[m] || m} → 实际 ${DATA.path_zh[a] || a}\n${n} 轮，占该金标 ${(share * 100).toFixed(0)}%`);
    });
  });
  const legend = h('div', { class: 'legend' }, '颜色深浅 = 占该行金标路径的比例（20% 一档）；对角线为正确。');
  const tableRows = rows.map(m => Object.fromEntries([['m', DATA.path_zh[m] || m], ...actual.map(a => [a, conf[m][a] || 0])]));
  card('路由混淆矩阵', `行：金标路径；列：实际工具路径。正确 ${R.routing.correct} / ${R.routing.total}。`,
    legend, svg, dataTable([{ key: 'm', label: '金标 \\ 实际' }, ...actual.map(a => ({ key: a, label: DATA.path_zh[a] || a, num: true }))], tableRows));
})();

// satisfaction distribution (columns, one series)
(function satisfaction() {
  const dist = sat.distribution || {}; const scores = ['1', '2', '3', '4', '5'];
  const values = scores.map(k => dist[k] || 0);
  if (!sat.targets) return card('RAG 答案满意度分布', '本批次没有法规问答目标。');
  const W = 560, H = 230, left = 36, bottom = 28, top = 18, plotH = H - top - bottom;
  const scale = niceScale(Math.max(...values, 1), 4, true), max = scale.max;
  const band = (W - left) / scores.length; const bw = Math.min(24, band * 0.5);
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': '满意度分布', style: `max-width:${W}px` });
  scale.ticks.forEach(v => { const y = top + plotH - plotH * v / max;
    s('line', { x1: left, x2: W, y1: y, y2: y, class: v ? 'grid' : 'axis' }, svg);
    const t = s('text', { x: left - 6, y: y + 4, 'text-anchor': 'end', class: 'axis-label' }, svg); t.textContent = tickLabel(v, scale.dec); });
  scores.forEach((k, i) => {
    const n = values[i], x = left + band * i + (band - bw) / 2, hgt = plotH * n / max, y = top + plotH - hgt;
    const g = s('g', {}, svg);
    s('rect', { x: left + band * i, y: top, width: band, height: plotH, fill: 'transparent' }, g);
    if (n) s('path', { d: barPath(x, y, bw, hgt, false), fill: 'var(--series-1)' }, g);
    const v = s('text', { x: x + bw / 2, y: y - 5, 'text-anchor': 'middle' }, g); v.textContent = n;
    const lab = s('text', { x: x + bw / 2, y: H - 8, 'text-anchor': 'middle' }, g); lab.textContent = `${k} 分`;
    attachTip(g, `${k} 分：${n} 个目标`);
  });
  card('RAG 答案满意度分布', `评分模型 ${M.judge_model || '未调用'}；人工纠正 ${sat.manual_corrections} 项；待评分 ${sat.pending} 项。`, svg,
    dataTable([{ key: 'k', label: '分数' }, { key: 'n', label: '目标数', num: true }], scores.map((k, i) => ({ k: `${k} 分`, n: values[i] }))));
})();

// latency strip plot per category (each run a dot; open ring = not completed)
(function latency() {
  const runs = DATA.turns.filter(t => t.latency !== null && t.latency !== undefined);
  if (!runs.length) return card('各轮时延分布', '没有计时数据。');
  const names = cats.map(c => c.name).filter(n => runs.some(r => r.category === n));
  const W = 600, left = 82, right = 14, top = 8, rowH = 40, axisH = 26, H = top + names.length * rowH + axisH;
  const scale = niceScale(Math.max(...runs.map(r => r.latency)), 5), max = scale.max;
  const x = v => left + (W - left - right) * v / max;
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': '各轮时延分布', style: `max-width:${W}px` });
  scale.ticks.forEach(v => { s('line', { x1: x(v), x2: x(v), y1: top, y2: top + names.length * rowH, class: v ? 'grid' : 'axis' }, svg);
    const t = s('text', { x: x(v), y: H - 8, 'text-anchor': 'middle', class: 'axis-label' }, svg); t.textContent = `${tickLabel(v, scale.dec)}s`; });
  names.forEach((n, i) => {
    const cy = top + i * rowH + rowH / 2;
    const t = s('text', { x: left - 10, y: cy + 4, 'text-anchor': 'end' }, svg); t.textContent = n;
    const group = runs.filter(r => r.category === n);
    const done = group.filter(r => r.complete).map(r => r.latency);
    if (done.length) { const m = done.reduce((a, b) => a + b, 0) / done.length;
      s('line', { x1: x(m), x2: x(m), y1: cy - 14, y2: cy + 14, stroke: 'var(--text-primary)', 'stroke-width': 2, 'stroke-linecap': 'round' }, svg); }
    group.forEach((r, j) => {
      const jitter = ((j * 37) % 11 - 5) * 1.6;
      const g = s('g', { style: 'cursor:pointer' }, svg);
      s('circle', { cx: x(r.latency), cy: cy + jitter, r: 12, fill: 'transparent' }, g);
      s('circle', { cx: x(r.latency), cy: cy + jitter, r: 4.5, fill: r.complete ? 'var(--series-1)' : 'var(--surface-1)',
        stroke: r.complete ? 'var(--surface-1)' : 'var(--series-1)', 'stroke-width': 2 }, g);
      attachTip(g, `${r.case} 第${r.turn}轮${r.repeat > 1 ? ` · 重复${r.repeat}` : ''}\n${r.latency.toFixed(2)}s · ${r.complete ? '已完成' : `未完成（${statusZh(r.status)}）`}\n点击查看详情`);
      g.addEventListener('click', () => openDrawer(r.key));
      g.addEventListener('keydown', e => { if (e.key === 'Enter') openDrawer(r.key); });
    });
  });
  const legend = h('div', { class: 'legend' },
    h('span', {}, h('i', { style: 'width:9px;height:9px;border-radius:50%;background:var(--series-1)' }), '已完成'),
    h('span', {}, h('i', { style: 'width:9px;height:9px;border-radius:50%;border:2px solid var(--series-1)' }), '未完成或失败'),
    h('span', {}, h('i', { style: 'width:2px;height:12px;background:var(--text-primary)' }), '已完成均值'));
  card('各轮时延分布', '每个点是一轮运行的客户端耗时（秒）；点击点查看该轮详情。', legend, svg,
    dataTable([{ key: 'name', label: '类型' }, { key: 'n', label: '已完成', num: true }, { key: 'mean', label: '均值', num: true },
      { key: 'p50', label: 'P50', num: true }, { key: 'p95', label: 'P95', num: true }],
      cats.map(c => ({ name: c.name, n: c.lat_n, mean: fmt.sec(c.lat_mean), p50: fmt.sec(c.lat_p50), p95: fmt.sec(c.lat_p95) }))));
})();

// mean tokens by category (horizontal bars, one series)
(function tokens() {
  const rows = cats.map(c => ({ name: c.name, value: c.tokens, lower: c.tokens_lower, runs: c.runs }));
  const W = 600, left = 82, right = 150, rowH = 36, top = 6, H = top + rows.length * rowH + 4;
  const max = niceScale(Math.max(1, ...rows.map(r => r.value || 0))).max;
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': '各类型平均业务 tokens', style: `max-width:${W}px` });
  s('line', { x1: left, x2: left, y1: top, y2: top + rows.length * rowH, class: 'axis' }, svg);
  rows.forEach((r, i) => {
    const y = top + i * rowH, bh = Math.min(20, rowH - 12), by = y + (rowH - bh) / 2;
    const g = s('g', {}, svg);
    s('rect', { x: 0, y, width: W, height: rowH, fill: 'transparent' }, g);
    const t = s('text', { x: left - 10, y: y + rowH / 2 + 4, 'text-anchor': 'end' }, g); t.textContent = r.name;
    if (r.value !== null) {
      const w = (W - left - right) * r.value / max;
      s('path', { d: barPath(left, by, Math.max(w, 2), bh, true), fill: 'var(--series-1)' }, g);
      const v = s('text', { x: left + w + 6, y: y + rowH / 2 + 4 }, g); v.textContent = fmt.int(r.value);
    } else {
      const v = s('text', { x: left + 6, y: y + rowH / 2 + 4 }, g); v.textContent = `计量不完整（已观测 ≥ ${fmt.int(r.lower)}）`;
    }
    attachTip(g, `${r.name}：平均 ${r.value === null ? '计量不完整' : fmt.int(r.value)} tokens / 轮\n${r.runs} 轮，已观测合计 ${fmt.int(r.lower)}`);
  });
  card('平均业务 LLM tokens（每轮）', '业务 LLM 的 input + output；任一调用缺少用量时该类型只给已观测下界。', svg,
    dataTable([{ key: 'name', label: '类型' }, { key: 'v', label: '平均 tokens', num: true }, { key: 'l', label: '已观测合计', num: true }, { key: 'runs', label: '轮', num: true }],
      rows.map(r => ({ name: r.name, v: r.value === null ? '计量不完整' : fmt.int(r.value), l: fmt.int(r.lower), runs: r.runs }))));
})();

// ---------------------------------------------------------------- per-turn table
const failKeys = new Map();
DATA.failures.forEach(f => { if (!failKeys.has(f.key)) failKeys.set(f.key, new Set()); failKeys.get(f.key).add(f.metric); });
const turnSection = h('section', { class: 'card' }, h('h2', { text: '逐题明细' }),
  h('div', { class: 'sub', text: `共 ${DATA.turns.length} 轮；失败记录 ${DATA.failures.length} 条。点击任一行查看问题、标准答案、系统返回、评分理由与完整中文运行轨迹。` }));
main.append(turnSection);
const catSel = h('select', { 'aria-label': '类型' }, h('option', { value: '', text: '全部类型' }), cats.map(c => h('option', { value: c.name, text: c.name })));
const resultSel = h('select', { 'aria-label': '结果' }, [['', '全部结果'], ['any', '有任一失败'], ['路由准确率', '路由错误'], ['SQL准确率', 'SQL 错误'],
  ['RAG证据召回', '召回不足'], ['RAG答案满意度', '满意度 ≤ 2'], ['incomplete', '运行未完成']].map(([v, t]) => h('option', { value: v, text: t })));
const search = h('input', { type: 'search', placeholder: '搜索编号或问题', 'aria-label': '搜索' });
const counter = h('span', { class: 'muted' });
turnSection.append(h('div', { class: 'filters' }, catSel, resultSel, search, counter));
const showRepeat = M.repeat > 1;
const tbody = h('tbody');
turnSection.append(h('div', { style: 'overflow-x:auto' }, h('table', {}, h('thead', {}, h('tr', {},
  ['编号', '轮', showRepeat ? '重复' : null, '问题', '路径', 'SQL', 'Recall@5', '满意度', '终态', '耗时'].filter(Boolean)
    .map(t => h('th', { class: ['轮', '重复', 'Recall@5', '满意度', '耗时'].includes(t) ? 'num' : null, text: t })))), tbody)));
function mark(ok, text) { return h('span', { class: ok ? 'mark-ok' : 'mark-bad', text }); }
function renderTable() {
  const cat = catSel.value, res = resultSel.value, q = search.value.trim().toLowerCase();
  const rows = DATA.turns.filter(t => (!cat || t.category === cat) &&
    (!q || `${t.case} ${t.question}`.toLowerCase().includes(q)) &&
    (!res || (res === 'any' ? failKeys.has(t.key) || !t.complete : res === 'incomplete' ? !t.complete : failKeys.get(t.key)?.has(res))));
  tbody.replaceChildren(...rows.map(t => {
    const tr = h('tr', { class: 'clickable', tabindex: '0', onclick: () => openDrawer(t.key), onkeydown: e => { if (e.key === 'Enter') openDrawer(t.key); } },
      h('td', { class: 'nowrap', text: t.case }), h('td', { class: 'num', text: t.turn }), showRepeat ? h('td', { class: 'num', text: t.repeat }) : null,
      h('td', { text: t.question }),
      h('td', { class: 'nowrap' }, mark(t.route.correct, DATA.path_zh[t.route.actual] || t.route.actual)),
      h('td', {}, t.sql_n ? mark(t.sql_ok === t.sql_n, `${t.sql_ok}/${t.sql_n}`) : h('span', { class: 'muted', text: '—' })),
      h('td', { class: 'num' }, t.recall === null ? h('span', { class: 'muted', text: '—' }) : mark(t.recall >= 1, fmt.num(t.recall, 2))),
      h('td', { class: 'num' }, t.rag.length ? (t.sat === null ? h('span', { class: 'mark-warn', text: '待评分' }) : mark(t.sat > 2, `${t.sat}`)) : h('span', { class: 'muted', text: '—' })),
      h('td', { class: 'nowrap secondary', text: statusZh(t.status) }),
      h('td', { class: 'num', text: fmt.sec(t.latency) }));
    return tr;
  }));
  counter.textContent = `显示 ${rows.length} / ${DATA.turns.length} 轮`;
}
[catSel, resultSel].forEach(n => n.addEventListener('change', renderTable)); search.addEventListener('input', renderTable);
renderTable();

// ---------------------------------------------------------------- drawer
const drawer = $('#drawer'), scrim = $('#scrim');
let lastFocus = null;
function closeDrawer() { drawer.style.display = 'none'; scrim.style.display = 'none'; lastFocus?.focus(); }
scrim.addEventListener('click', closeDrawer);
document.addEventListener('keydown', e => { if (e.key === 'Escape' && drawer.style.display === 'block') closeDrawer(); });
function kv(...items) { return h('div', { class: 'kv' }, items.map(item => item instanceof Node ? h('div', {}, item) : h('div', { text: item ?? '—' }))); }
function rowsTable(rows) {
  if (!rows || !rows.length) return h('div', { class: 'muted', text: '（无结果行）' });
  const cols = Object.keys(rows[0]);
  return h('div', { style: 'overflow-x:auto' }, h('table', {}, h('thead', {}, h('tr', {}, cols.map(c => h('th', { text: c })))),
    h('tbody', {}, rows.map(r => h('tr', {}, cols.map(c => h('td', { text: r[c] === null ? 'NULL' : String(r[c]) })))))));
}
function openDrawer(key) {
  const t = DATA.turns.find(x => x.key === key); if (!t) return;
  lastFocus = document.activeElement;
  const close = h('button', { type: 'button', text: '关闭', onclick: closeDrawer });
  const parts = [h('div', { class: 'drawer-head' }, h('h2', { id: 'drawer-title', text: `${t.case} · 第${t.turn}轮${showRepeat ? ` · 重复${t.repeat}` : ''}` }), close),
    h('div', { class: 'secondary', text: `${t.category} · ${t.subcategory || ''}` }),
    h('p', { style: 'font-size:15px;font-weight:500', text: t.question }),
    kv('终态', `${statusZh(t.status)}（${t.status}）` + (t.error ? `：${t.error}` : ''), '客户端耗时', fmt.sec(t.latency),
      '运行编号', t.run_id || '—', 'Trace 编号', t.trace_id || '—')];
  parts.push(h('h3', { text: '路由路径' }), kv(
    '金标', `${DATA.path_zh[t.route.expected] || t.route.expected}；能力 ${capsZh(t.route.expected_caps)}`,
    '实际', h('span', {}, mark(t.route.correct, `${DATA.path_zh[t.route.actual] || t.route.actual}；能力 ${capsZh(t.route.actual_caps)}`))));
  t.sql.forEach(x => {
    parts.push(h('h3', {}, `SQL 目标 ${x.target} `, mark(x.correct, x.correct ? '正确' : '错误')));
    parts.push(kv('口径', x.requirement || '—', '判定', x.correct ? '与参考结果一致' : (x.reason || '—'),
      '中文节点', x.node || '—'));
    parts.push(h('div', { class: 'secondary', text: '标准结果' }), h('pre', { text: x.gold || '—' }));
    parts.push(h('details', {}, h('summary', { class: 'secondary', text: '参考查询' }), h('pre', { text: x.reference_sql || '—' })));
    if (!x.actual.length) parts.push(h('div', { class: 'muted', text: '系统没有执行业务数据查询。' }));
    x.actual.forEach((a, i) => parts.push(h('div', { class: 'secondary', text: `系统查询 ${i + 1}` }),
      h('pre', { text: `${a.sql || '—'}\n参数：${JSON.stringify(a.params || [])}` }), rowsTable(a.rows)));
  });
  t.rag.forEach(x => {
    parts.push(h('h3', {}, `RAG 目标 ${x.target}`));
    parts.push(kv('Recall@5', h('span', {}, mark(x.recall >= 1, fmt.num(x.recall, 2))),
      '满意度', x.score === null ? h('span', { class: 'mark-warn', text: '待评分' }) : h('span', {}, mark(x.score > 2, `${x.score} 分`), x.manual ? `（人工复核，原模型分 ${x.model_score}）` : ''),
      '评分理由', x.judge || '—', '中文节点', x.node || '—'));
    parts.push(h('div', { class: 'secondary', text: '必要证据组' }),
      h('ul', {}, x.groups.map(g => h('li', {}, mark(g.hit, g.hit ? '命中' : '未命中'), ` ${g.point}`))));
    parts.push(h('div', { class: 'secondary', text: '答案要点' }), h('ul', {}, x.points.map(p => h('li', { text: p }))));
    if (x.forbidden.length) parts.push(h('div', { class: 'secondary', text: '禁止断言' }), h('ul', {}, x.forbidden.map(p => h('li', { text: p }))));
  });
  if (t.evidence.length) parts.push(h('h3', { text: '系统送入答案生成的证据' }),
    ...t.evidence.map(e => h('div', { style: 'margin-bottom:6px' }, h('span', { class: 'pill', text: `[${e.n}] ${e.chunk}` }),
      ` 《${e.title}》${e.citation || ''}`, h('pre', { text: e.text }))));
  parts.push(h('h3', { text: '系统回答' }), h('div', { class: 'answer', text: t.answer || '（无）' }));
  const req = t.cost.requests || {};
  parts.push(h('h3', { text: '成本' }), kv(
    '业务 LLM tokens', t.cost.complete ? `${fmt.int(t.cost.tokens)}（输入 ${fmt.int(t.cost.prompt)} / 输出 ${fmt.int(t.cost.completion)}）` : `计量缺失（${(t.cost.missing || []).join('、') || '未返回'}）；已观测 ${fmt.int(t.cost.tokens)}`,
    '模型请求', `LLM ${req.llm || 0} · Embedding ${req.embedding || 0} · 重排 ${req.rerank || 0}`));
  const trace = t.trace || [];
  const hideCollect = h('input', { type: 'checkbox', id: 'hide-collect', checked: true });
  const traceBox = h('div');
  const total = Math.max(1, ...trace.map(e => e.t || 0));
  function drawTrace() {
    const rows = trace.filter(e => !(hideCollect.checked && e.collect));
    traceBox.replaceChildren(h('div', { class: 'trace-row secondary' }, h('div', { class: 't', text: '时刻' }), h('div', { text: '节点' }), h('div', { text: '内容' }), h('div', { text: `时间轴（0–${total}ms）` })),
      ...rows.map(e => {
        const track = h('div', { class: 'track' });
        if (e.t !== null && e.t !== undefined) {
          if (e.dur) { const start = Math.max(0, e.t - e.dur); track.append(h('div', { class: 'span', style: `left:${100 * start / total}%;width:${100 * e.dur / total}%` })); }
          else track.append(h('div', { class: 'dot', style: `left:${100 * e.t / total}%` }));
        }
        const row = h('div', { class: `trace-row${e.collect ? ' collect' : ''}` }, h('div', { class: 't', text: e.t === null || e.t === undefined ? '—' : `${e.t}ms` }),
          h('div', { text: e.name }), h('div', { class: 'secondary', text: e.info || '' }), track);
        attachTip(row, `${e.seq ?? ''} ${e.name}（${e.event}）${e.dur ? `\n耗时 ${e.dur}ms` : ''}${e.info ? `\n${e.info}` : ''}`);
        return row;
      }));
  }
  hideCollect.addEventListener('change', drawTrace);
  parts.push(h('h3', { text: `运行轨迹（${trace.length} 个事件）` }),
    h('label', { class: 'secondary', style: 'font-size:12.5px' }, hideCollect, ' 隐藏观测采集事件'),
    h('div', { class: 'legend' }, h('span', {}, h('i', { style: 'width:14px;height:8px;border-radius:4px;background:var(--series-1)' }), '有耗时的步骤（模型调用、查询等）'),
      h('span', {}, h('i', { style: 'width:8px;height:8px;border-radius:50%;background:var(--text-secondary)' }), '瞬时事件')), traceBox);
  drawTrace();
  drawer.replaceChildren(...parts);
  drawer.style.display = 'block'; scrim.style.display = 'block'; drawer.scrollTop = 0; close.focus();
}
</script></body></html>
"""

INDEX_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>评测批次汇总</title><style>__STYLE__</style></head>
<body>
<header class="top"><div><h1>评测批次汇总</h1><div class="meta" id="meta"></div></div><div id="tools"></div></header>
<main id="main"></main>
<script type="application/json" id="data">__DATA__</script>
<script>
__COMMON_JS__
const B = DATA.batches, main = $('#main');
$('#tools').append(themeToggle());
$('#meta').append(h('span', { text: `共 ${B.length} 个批次` }), h('span', { text: '正式批次执行全部用例；调试批次只执行部分用例，指标不能与正式批次直接比较' }));
if (!B.length) main.append(h('div', { class: 'card empty', text: '还没有已评分的批次。' }));

const modeSel = h('select', { 'aria-label': '批次类型' }, h('option', { value: 'formal', text: '只看正式批次' }), h('option', { value: 'all', text: '全部批次' }));
if (!B.some(b => b.mode === 'formal')) modeSel.value = 'all';
const filterRow = h('div', { class: 'filters' }, modeSel);
const charts = h('section', { class: 'grid2' });
const tableHead = [h('h2', { text: '批次列表' }), h('div', { class: 'sub', text: '点击批次名打开该批次看板。' })];
const tableCard = h('section', { class: 'card' }, ...tableHead);
main.append(filterRow, charts, tableCard);
const metrics = [
  { key: 'route_pct', label: '工具路径准确率（%）', fmt: v => fmt.pct(v), scale: { max: 100, ticks: [0, 25, 50, 75, 100], dec: 0 } },
  { key: 'sql_pct', label: 'SQL 准确率（%）', fmt: v => fmt.pct(v), scale: { max: 100, ticks: [0, 25, 50, 75, 100], dec: 0 } },
  { key: 'recall', label: 'RAG 证据召回 Recall@5', fmt: v => fmt.num(v, 3), scale: { max: 1, ticks: [0, 0.25, 0.5, 0.75, 1], dec: 2 } },
  { key: 'sat', label: 'RAG 答案满意度（1–5）', fmt: v => fmt.num(v), scale: { max: 5, ticks: [0, 1, 2, 3, 4, 5], dec: 0 } },
  { key: 'tokens', label: '平均业务 LLM tokens', fmt: v => fmt.int(v) },
  { key: 'single_p50', label: '单轮时延 P50（秒）', fmt: v => fmt.sec(v) },
  { key: 'single_p95', label: '单轮时延 P95（秒）', fmt: v => fmt.sec(v) },
];
function trend(metric, rows) {
  const W = 600, H = 190, left = 48, right = 40, top = 20, bottom = 30, plotH = H - top - bottom;
  const vals = rows.map(r => r[metric.key]);
  const scale = metric.scale || niceScale(Math.max(1, ...vals.filter(v => v !== null)), 4), max = scale.max;
  const x = i => rows.length === 1 ? (left + W - right) / 2 : left + (W - left - right) * i / (rows.length - 1);
  const y = v => top + plotH - plotH * v / max;
  const svg = s('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': metric.label, style: `max-width:${W}px` });
  scale.ticks.forEach(v => { s('line', { x1: left, x2: W - right, y1: y(v), y2: y(v), class: v ? 'grid' : 'axis' }, svg);
    const t = s('text', { x: left - 6, y: y(v) + 4, 'text-anchor': 'end', class: 'axis-label' }, svg); t.textContent = tickLabel(v, scale.dec); });
  const pts = rows.map((r, i) => [x(i), r[metric.key]]).filter(p => p[1] !== null);
  if (pts.length > 1) s('path', { d: pts.map((p, i) => `${i ? 'L' : 'M'}${p[0]},${y(p[1])}`).join(''), fill: 'none', stroke: 'var(--series-1)', 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }, svg);
  rows.forEach((r, i) => {
    const v = r[metric.key]; const g = s('g', {}, svg);
    const lab = s('text', { x: x(i), y: H - 8, 'text-anchor': 'middle', class: 'axis-label' }, g); lab.textContent = `#${i + 1}`;
    if (v === null) return;
    s('circle', { cx: x(i), cy: y(v), r: 12, fill: 'transparent' }, g);
    s('circle', { cx: x(i), cy: y(v), r: 4.5, fill: 'var(--series-1)', stroke: 'var(--surface-1)', 'stroke-width': 2 }, g);
    if (i === rows.length - 1) { const t = s('text', { x: x(i), y: y(v) - 10, 'text-anchor': 'middle' }, g); t.textContent = metric.fmt(v); }
    attachTip(g, `#${i + 1} ${r.batch}\n${metric.label}：${metric.fmt(v)}${r.partial ? '\n部分报告' : ''}`);
  });
  return h('div', { class: 'card chart' }, h('h2', { text: metric.label }), h('div', { class: 'sub', text: '横轴为批次序号（按评分时间）；最后一点标注数值。' }), svg);
}
function render() {
  const rows = B.filter(b => modeSel.value === 'all' || b.mode === 'formal');
  charts.replaceChildren(...(rows.length >= 2 ? metrics.map(m => trend(m, rows)) : [h('div', { class: 'card empty', text: '至少两个批次才显示指标变化；下表列出当前批次。' })]));
  const cols = [['#', true], ['批次', false], ['类型', false], ['评分时间', false], ['完整性', false], ['路径', true], ['SQL', true], ['Recall@5', true],
    ['满意度', true], ['平均 tokens', true], ['平均请求', true], ['单轮 均值 / P50 / P95', true], ['多轮整组 P50 / P95', true], ['被测系统配置', false]];
  const body = rows.map((b, i) => h('tr', {},
    h('td', { class: 'num', text: i + 1 }),
    h('td', { class: 'nowrap' }, b.has_dashboard ? h('a', { href: `${encodeURIComponent(b.batch)}/dashboard.html`, text: b.batch }) : b.batch),
    h('td', { class: 'nowrap', text: b.mode === 'formal' ? '正式' : '调试' }), h('td', { class: 'nowrap secondary', text: b.scored_at.replace('T', ' ').slice(0, 16) }),
    h('td', { class: 'nowrap' }, b.partial ? h('span', { class: 'mark-warn', text: `部分（${b.recorded}/${b.turns} 轮）` }) : h('span', { class: 'mark-ok', text: `完整（${b.turns} 轮）` })),
    h('td', { class: 'num', text: `${b.route}（${fmt.pct(b.route_pct)}）` }), h('td', { class: 'num', text: b.sql === '0 / 0' ? '—' : `${b.sql}（${fmt.pct(b.sql_pct)}）` }),
    h('td', { class: 'num', text: b.rag_n ? fmt.num(b.recall, 3) : '—' }),
    h('td', { class: 'num', text: !b.rag_n ? '—' : b.sat === null ? `待评分 ${b.sat_pending}` : fmt.num(b.sat) }),
    h('td', { class: 'num', text: b.tokens === null ? `计量 ${fmt.pct(b.coverage)}` : fmt.int(b.tokens) }),
    h('td', { class: 'num', text: fmt.num(b.requests) }),
    h('td', { class: 'num', text: `${fmt.sec(b.single_mean)} / ${b.single_p50 === null || b.single_p50 === undefined ? '—' : fmt.sec(b.single_p50)} / ${fmt.sec(b.single_p95)}` }),
    h('td', { class: 'num', text: `${b.multi_group_p50 === null || b.multi_group_p50 === undefined ? '—' : fmt.sec(b.multi_group_p50)} / ${fmt.sec(b.multi_group_p95)}` }),
    h('td', { class: 'secondary', text: b.fingerprint })));
  tableCard.replaceChildren(...tableHead,
    h('div', { style: 'overflow-x:auto' }, h('table', {}, h('thead', {}, h('tr', {}, cols.map(([t, n]) => h('th', { class: n ? 'num' : null, text: t })))), h('tbody', {}, body))));
}
modeSel.addEventListener('change', render);
render();
</script></body></html>
"""
