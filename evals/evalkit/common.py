"""评测工具包：独立于被测 Agent 系统运行。

被测系统只通过它的 HTTP 接口访问（提交问题、读取运行状态）；业务库只用只读账号执行参考查询；
法规切块只作为冻结语料读取。本包不导入、不调用被测系统的任何代码，配置只来自 evals/.env 或环境变量。
"""
from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parents[1]
DATASET_VERSION = 'v1'
DATASET_DIR = EVAL_ROOT / 'datasets' / DATASET_VERSION
DATASET_PATH = DATASET_DIR / 'dataset.yaml'
FROZEN_DIR = DATASET_DIR / 'frozen'
RUNS_ROOT = EVAL_ROOT / 'runs'

SQL_CAPABILITY = 'sql_query_business_metrics_skill'
RAG_CAPABILITY = 'qa_rag_mcp'
CAPABILITY_CODES = {SQL_CAPABILITY: 'SQL', RAG_CAPABILITY: 'RAG'}
MODES = ('simple_sql', 'simple_rag', 'complex', 'clarify', 'unsupported')
MODE_ZH = {'simple_sql': '业务数据查询', 'simple_rag': '法规问答', 'complex': '组合任务',
           'clarify': '需要澄清', 'unsupported': '范围外请求'}

# 当前架构没有前置意图路由：路由评测按运行轨迹里的实际工具调用推断“工具路径”。
# SQL = 调用 query_metrics；RAG = 调用 regulation.search / regulation.ask；两者都调用为 SQL+RAG。
# 同时兼容旧轨迹直接以领域能力名记录动作（sql_query_business_metrics_skill / qa_rag_mcp）。
# 未调用业务工具时按终态区分澄清与直接回答；失败、超时或无有效返回为无有效输出。
ROUTE_PATHS = ('SQL', 'RAG', 'SQL+RAG', '澄清', '直接回答', '无有效输出')
PATH_ZH = {path: path for path in ROUTE_PATHS}
SQL_TOOLS = ('query_metrics', SQL_CAPABILITY)
RAG_TOOLS = ('regulation.search', 'regulation.ask', RAG_CAPABILITY)
NULL_TOKENS = {None, '', 'None', 'null', 'NULL'}


def tool_actions(response):
    """运行轨迹中实际执行的工具名，不含合成 plan 与文本形式的调用。

    以 agent.action.selected 为准，并要求同一 task_id 有执行结束事件；旧轨迹没有
    执行事件时退回全部选中动作，避免把整批工具调用误判为空。
    """
    trace = (response or {}).get('trace') or []
    finished = {event.get('task_id') for event in trace
                if event.get('event') in ('task.actual.finished', 'agent.observation.received')
                and event.get('task_id')}
    actions = []
    for event in trace:
        if event.get('event') != 'agent.action.selected' or not event.get('capability'):
            continue
        if finished and event.get('task_id') not in finished:
            continue
        actions.append(event['capability'])
    return actions


def actual_capabilities(response):
    """按实际执行的工具推导能力集合：query_metrics -> SQL，regulation.* -> RAG。"""
    actions = tool_actions(response)
    capabilities = []
    if any(name in SQL_TOOLS for name in actions):
        capabilities.append('SQL')
    if any(name in RAG_TOOLS for name in actions):
        capabilities.append('RAG')
    return capabilities


def finish_reason(response):
    for event in (response or {}).get('trace') or []:
        if event.get('event') == 'answer.completed':
            return str(event.get('reason') or '')
    return ''


def infer_tool_path(run):
    """从一轮运行推断工具路径：只看实际执行的工具与终态，不看 frontdoor.mode。"""
    response = (run or {}).get('response')
    if (run or {}).get('outcome') != 'returned' or not response:
        return '无有效输出'
    if (run or {}).get('status') == 'failed':
        return '无有效输出'
    actions = tool_actions(response)
    sql = any(name in SQL_TOOLS for name in actions)
    rag = any(name in RAG_TOOLS for name in actions)
    if sql and rag:
        return 'SQL+RAG'
    if sql:
        return 'SQL'
    if rag:
        return 'RAG'
    status = (run or {}).get('status')
    if status == 'clarify':
        return '直接回答' if 'unsupported' in finish_reason(response) else '澄清'
    if status in ('succeeded', 'partial'):
        return '直接回答'
    return '无有效输出'


def expected_tool_path(turn):
    """由金标路由推导期望工具路径；complex 按金标能力集合区分 SQL / RAG / SQL+RAG。"""
    route = turn['route']
    mode = route.get('mode')
    capabilities = set(route.get('capabilities') or [])
    if mode == 'simple_sql':
        return 'SQL'
    if mode == 'simple_rag':
        return 'RAG'
    if mode == 'complex':
        if {'SQL', 'RAG'} <= capabilities:
            return 'SQL+RAG'
        if 'SQL' in capabilities:
            return 'SQL'
        if 'RAG' in capabilities:
            return 'RAG'
        return '无有效输出'
    if mode == 'clarify':
        return '澄清'
    if mode == 'unsupported':
        return '直接回答'
    return '无有效输出'


# ------------------------------------------------------------------ configuration
def _load_env_file():
    path = EVAL_ROOT / '.env'
    if not path.is_file():
        return
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = (part.strip() for part in line.split('=', 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '\'"':
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_env_file()


class ConfigError(RuntimeError):
    """A required evaluation setting is missing."""


def setting(name, default=None, *, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        raise ConfigError(f'缺少评测配置 {name}：在 evals/.env 中填写（参考 evals/.env.example）')
    return value


def corpus_chunks_path():
    path = Path(setting('EVAL_CORPUS_CHUNKS', required=True))
    return path if path.is_absolute() else (EVAL_ROOT / path).resolve()


def evidence_chars():
    return int(setting('EVAL_EVIDENCE_CHARS', '600'))


# ------------------------------------------------------------------ files and hashes
def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sha256_json(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')).hexdigest()


def read_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')


def now_iso():
    return dt.datetime.now().astimezone().isoformat(timespec='milliseconds')


def load_dataset():
    import yaml
    return yaml.safe_load(DATASET_PATH.read_text(encoding='utf-8'))


FROZEN_HISTORY = FROZEN_DIR / 'history'


def load_frozen(directory=None):
    directory = Path(directory or FROZEN_DIR)
    manifest_path = directory / 'manifest.json'
    if not manifest_path.exists():
        raise ConfigError('评测集尚未冻结：先运行 python3.12 evals/build.py')
    return json.loads(manifest_path.read_text(encoding='utf-8')), read_jsonl(directory / 'cases.jsonl')


def frozen_versions():
    """Current frozen set first, then archived ones (newest first)."""
    dirs = [FROZEN_DIR] if (FROZEN_DIR / 'manifest.json').exists() else []
    if FROZEN_HISTORY.exists():
        dirs += sorted((d for d in FROZEN_HISTORY.iterdir() if (d / 'manifest.json').exists()), reverse=True)
    return dirs


def load_frozen_for(dataset_sha256):
    """The frozen set a batch was executed against, current or archived."""
    for directory in frozen_versions():
        manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
        if manifest.get('dataset_sha256') == dataset_sha256:
            return manifest, read_jsonl(directory / 'cases.jsonl')
    raise ConfigError('找不到该批次执行时的冻结评测集（当前与历史版本中都没有）')


BATCH_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')


def check_batch_name(name):
    if not isinstance(name, str) or not BATCH_NAME.match(name):
        raise ConfigError('批次名只能使用字母、数字、点、下划线和连字符，以字母或数字开头，最长 64 个字符')
    return name


def load_chunks():
    return {row['chunk_id']: row for row in read_jsonl(corpus_chunks_path())}


# ------------------------------------------------------------------ system under test (HTTP only)
class AgentClient:
    """Minimal HTTP client for the Agent API; the only channel to the system under test."""

    def __init__(self, base_url=None, api_key=None, per_minute=None):
        self.base = (base_url or setting('EVAL_AGENT_BASE_URL', 'http://127.0.0.1:8000')).rstrip('/')
        self.key = api_key or setting('EVAL_AGENT_API_KEY', required=True)
        self.per_minute = int(per_minute or setting('EVAL_AGENT_RATE_PER_MIN', '10'))
        self._sent = []
        self._pace_lock = threading.Lock()

    def _request(self, method, path, body=None, timeout=30):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={'Authorization': f'Bearer {self.key}',
                                                  'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, json.loads(response.read().decode('utf-8') or '{}'), dict(response.headers)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode('utf-8', 'replace')
            try:
                payload = json.loads(text)
            except ValueError:
                payload = {'error': {'message': text[:300]}}
            return exc.code, payload, dict(exc.headers or {})

    def status(self):
        try:
            return self._request('GET', '/v1/status', timeout=15)
        except (TimeoutError, OSError) as exc:
            return None, {'error': {'message': f'{type(exc).__name__}: {exc}'}}, {}

    def pace(self):
        """Stay inside the per-key question limit so throttling never counts as a system failure.

        并发执行时多个线程共用同一个客户端，配额判断与等待必须串行，否则会同时越过每分钟上限。
        """
        with self._pace_lock:
            now = time.monotonic()
            self._sent = [t for t in self._sent if now - t < 60]
            if len(self._sent) >= self.per_minute:
                time.sleep(max(0.0, 60 - (now - self._sent[0])) + 0.5)
            self._sent.append(time.monotonic())

    def ask(self, question, *, session_id, run_id, timeout):
        """Submit one turn. Returns (record without timing, throttle_wait_s)."""
        waited = 0.0
        while True:
            self.pace()
            started = time.perf_counter()
            started_at = now_iso()
            try:
                status, payload, headers = self._request('POST', '/v1/agent/run',
                                                         {'question': question, 'session_id': session_id, 'run_id': run_id},
                                                         timeout=timeout)
            except (TimeoutError, OSError) as exc:  # socket timeout or connection failure
                elapsed = time.perf_counter() - started
                outcome = 'client_timeout' if 'timed out' in str(exc).lower() else 'connection_error'
                return {'outcome': outcome, 'status': outcome, 'http_status': None, 'response': None,
                        'error': f'{type(exc).__name__}: {exc}', 'started_at': started_at,
                        'latency_s': round(elapsed, 3), 'throttle_wait_s': round(waited, 3)}
            elapsed = time.perf_counter() - started
            if status == 429:  # rejected before running: wait and resubmit, not a system result
                retry = float(headers.get('Retry-After') or 10)
                time.sleep(retry)
                waited += retry
                continue
            record = {'http_status': status, 'started_at': started_at, 'latency_s': round(elapsed, 3),
                      'throttle_wait_s': round(waited, 3)}
            if status == 200:
                record.update(outcome='returned', status=payload.get('status'), response=payload)
            else:
                record.update(outcome='http_error', status=f'http_{status}', response=None,
                              error=json.dumps(payload.get('error') or payload, ensure_ascii=False)[:500])
            return record


def system_fingerprint(status_payload):
    """Batch-invariant configuration of the system under test, read from /v1/status."""
    rag = (status_payload or {}).get('rag') or {}
    stable = {'models': (status_payload or {}).get('models'), 'capabilities': (status_payload or {}).get('capabilities'),
              'references': (status_payload or {}).get('references'), 'budget': (status_payload or {}).get('budget'),
              'rag': {k: rag.get(k) for k in ('version', 'collection', 'vector_enabled', 'index_versions')}}
    return {'sha256': sha256_json(stable), 'detail': stable}


# ------------------------------------------------------------------ read-only business database
def business_connection():
    import pymysql
    return pymysql.connect(host=setting('EVAL_DB_HOST', required=True), port=int(setting('EVAL_DB_PORT', '3306')),
                           user=setting('EVAL_DB_USER', required=True), password=setting('EVAL_DB_PASSWORD', required=True),
                           database=setting('EVAL_DB_NAME', required=True), charset='utf8mb4',
                           cursorclass=pymysql.cursors.DictCursor, read_timeout=120)


READ_ONLY = re.compile(r'^\s*SELECT\b', re.I)
FORBIDDEN_SQL = re.compile(r';|\b(INSERT|UPDATE|DELETE|REPLACE|DROP|ALTER|CREATE|TRUNCATE|GRANT|CALL|LOAD|INTO\s+OUTFILE)\b', re.I)


def reference_query(connection, sql):
    if not READ_ONLY.match(sql) or FORBIDDEN_SQL.search(sql):
        raise ValueError('参考查询必须是单条只读 SELECT')
    with connection.cursor() as cursor:
        cursor.execute(sql)  # no parameters: literal '%' in DATE_FORMAT/LIKE stays literal
        return list(cursor.fetchall())


SNAPSHOT_QUERIES = {
    '企业档案': "SELECT COUNT(*) AS n, SUM(delete_status = 0) AS active FROM base_t_enterprise_draft",
    '特殊作业': "SELECT COUNT(*) AS n, MAX(start_time) AS latest FROM v_work",
    '超期报警': "SELECT COUNT(*) AS n, SUM(handle_status = 0) AS unhandled, MAX(warning_time) AS latest FROM v_work_warning",
    '隐患': "SELECT COUNT(*) AS n, SUM(delete_status = 0) AS active, MAX(discover_date) AS latest FROM sys_trouble",
    '危险化学品': "SELECT COUNT(*) AS n FROM v_sds",
    '高危工艺': "SELECT COUNT(*) AS n FROM v_process",
    '装置': "SELECT COUNT(*) AS n FROM base_device_draft",
    '仓库': "SELECT COUNT(*) AS n FROM base_t_warehouse_draft",
    '安全承诺': "SELECT COUNT(*) AS n, MAX(create_date) AS latest FROM enterprise_promise",
}


def snapshot_summary(connection):
    return {name: {k: normalize_value(v) for k, v in reference_query(connection, sql)[0].items()}
            for name, sql in SNAPSHOT_QUERIES.items()}


# ------------------------------------------------------------------ value normalisation and comparison
def normalize_value(value):
    """Canonical comparison text: ints exact, datetimes 'YYYY-MM-DD HH:MM:SS', NULL unified."""
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, decimal.Decimal):
        value = int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(round(value, 6))
    if isinstance(value, int):
        return str(value)
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=' ')
    if isinstance(value, dt.date):
        return value.isoformat()
    if value in NULL_TOKENS:
        return 'NULL'
    text = str(value).strip()
    if re.fullmatch(r'-?\d+(\.0+)?', text):
        return str(int(float(text)))
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.0+)?', text):
        return text.replace('T', ' ')[:19]
    return text


def gold_cell(raw_row, column, spec, code_labels):
    """One gold cell as a list of acceptable normalised values."""
    any_of = (spec.get('any_of') or {}).get(column)
    if any_of:
        values = {normalize_value(raw_row.get(source)) for source in any_of}
        values.discard('NULL')
        return sorted(values) or ['NULL']
    value = raw_row.get(column)
    table = (spec.get('labels') or {}).get(column)
    if table and value is not None:
        value = code_labels[table].get(normalize_value(value), value)
    return [normalize_value(value)]


def output_columns(spec, raw_columns):
    if spec.get('key_columns'):
        return list(spec['key_columns'])
    sources = {source for sources in (spec.get('any_of') or {}).values() for source in sources}
    return list((spec.get('any_of') or {}).keys()) + [c for c in raw_columns if c not in sources]


def row_values(row):
    return [normalize_value(value) for value in (row.values() if isinstance(row, dict) else row)]


def match_row(gold, values, *, exact_width):
    """True when every gold cell is satisfied by a distinct system cell."""
    if exact_width and len(values) != len(gold):
        return False
    pool = Counter(values)
    for options in sorted(gold, key=len):
        hit = next((v for v in options if pool[v] > 0), None)
        if hit is None:
            return False
        pool[hit] -= 1
    return True


def assign_rows(gold_rows, system_rows, *, exact_width):
    """Maximum one-to-one matching of gold rows to system rows."""
    edges = [[j for j, values in enumerate(system_rows) if match_row(g, values, exact_width=exact_width)]
             for g in gold_rows]
    owner = {}

    def augment(i, seen):
        for j in edges[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in owner or augment(owner[j], seen):
                owner[j] = i
                return True
        return False

    for i in range(len(gold_rows)):
        augment(i, set())
    return {i: j for j, i in owner.items()}


def compare_sql(gold, system_rows):
    """Return (correct, reason) for rows exactly as the system returned them."""
    values = [row_values(row) for row in system_rows]
    mode = gold['compare']
    if mode == 'scalar':
        if len(values) != 1:
            return False, f'应为 1 行统计结果，实际 {len(values)} 行'
        ok = gold['value'] in values[0] and len(values[0]) == 1
        return ok, None if ok else f"数值不一致：标准 {gold['value']}，实际 {values[0]}"
    if mode == 'rows':
        rows = gold['rows']
        if len(values) != len(rows):
            return False, f'分组行数不一致：标准 {len(rows)} 行，实际 {len(values)} 行'
        matched = assign_rows(rows, values, exact_width=True)
        ok = len(matched) == len(rows)
        return ok, None if ok else f'有 {len(rows) - len(matched)} 个分组的维度或数值不一致'
    if mode == 'keyset':
        rows = gold['rows']
        matched = assign_rows(rows, values, exact_width=False)
        extra = [j for j in range(len(values)) if j not in matched.values()
                 and not any(match_row(g, values[j], exact_width=False) for g in rows)]
        if len(matched) != len(rows):
            return False, f'缺少 {len(rows) - len(matched)} 个标准条目'
        if extra:
            return False, f'多出 {len(extra)} 个不在标准答案中的条目'
        return True, None
    if mode == 'ordered':
        must, pool, limit = gold['must_rows'], gold['tie_pool'], gold['limit']
        if gold.get('allow_extra_rows'):
            head = values[:limit]
        else:
            if len(values) != limit:
                return False, f'应返回 {limit} 行，实际 {len(values)} 行'
            head = values
        if len(head) < limit:
            return False, f'应返回 {limit} 行，实际 {len(head)} 行'
        ranks = []
        for row in head:
            index = next((i for i, g in enumerate(must) if match_row(g, row, exact_width=False)), None)
            if index is not None:
                ranks.append(('must', gold['must_order'][index]))
            elif any(match_row(g, row, exact_width=False) for g in pool):
                ranks.append(('pool', gold['pool_order']))
            else:
                return False, f'出现不在标准答案中的行：{row}'
        if len(assign_rows(must, head, exact_width=False)) != len(must):
            return False, '缺少必须出现的行'
        if sum(1 for kind, _ in ranks if kind == 'pool') != limit - len(must):
            return False, '并列行数量不符'
        order = [rank for _, rank in ranks]
        return (order == sorted(order)), (None if order == sorted(order) else '排序不符合要求')
    raise ValueError('unknown compare mode: ' + str(mode))


# ------------------------------------------------------------------ evidence
_SPACE = re.compile(r'\s+')


def squash(text):
    return _SPACE.sub('', text or '')


def evidence_hits(groups, evidence, max_chars, k=5):
    """Recall@k over necessary evidence groups, judged on the truncated text actually sent."""
    top = [(item.get('chunk_id'), squash((item.get('snippet') or '')[:max_chars]))
           for item in sorted(evidence or [], key=lambda e: e.get('n') or 0)[:k]]
    details = []
    for group in groups:
        hit_by = None
        for option in group['any_of']:
            parts = option.get('all_of') or [option]
            if all(any(cid == part['chunk'] and squash(part['text']) in text for cid, text in top) for part in parts):
                hit_by = [part['chunk'] for part in parts]
                break
        details.append({'point': group['point'], 'hit': hit_by is not None, 'hit_by': hit_by})
    hits = sum(1 for d in details if d['hit'])
    return (hits / len(groups) if groups else None), details, [cid for cid, _ in top]


# ------------------------------------------------------------------ statistics
def percentile(values, p):
    """Nearest-rank percentile: the ceil(p/100 * n)-th value after sorting."""
    values = sorted(values)
    return values[math.ceil(p / 100 * len(values)) - 1] if values else None


def p50(values):
    """Nearest-rank P50 (median): the ceil(0.5 n)-th value after sorting."""
    return percentile(values, 50)


def p95(values):
    """Nearest-rank P95: the ceil(0.95 n)-th value after sorting."""
    return percentile(values, 95)


def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else None
