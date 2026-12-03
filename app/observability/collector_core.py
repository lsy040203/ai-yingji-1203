"""Exact collector internals, independently covered by queue/source health counters.

Business authorization, history, schema initialization and actual retention remain
in diagnostic.py. No worker-thread or call-stack exclusion is used.
"""
from __future__ import annotations
import hashlib,hmac,json,os,queue,re,threading,time

SECRET = re.compile(r'password|passwd|pwd|secret|(?:^|[_-])token$|access.?token|refresh.?token|api.?key|authorization|cookie|credential|headers?|密码|密钥|令牌', re.I)


PERSONAL = re.compile(r'phone|mobile|email|identity|id_card|身份证|手机号|电话|姓名|地址|address', re.I)


PHONE = re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)')


EMAIL = re.compile(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}')


ID_CARD = re.compile(r'(?<!\w)\d{17}[\dXx](?!\w)')


REDACTION_VERSION = 'diagnostic-redaction-v1'


_REDACTION_SEED = os.getenv('YINGJI_DIAGNOSTIC_REDACTION_SEED', '').encode() or os.urandom(32)


class Redactor:
    def __init__(self, trace_id, *, max_bytes=1024 * 1024):
        self.key = hmac.new(_REDACTION_SEED, ('diagnostic:' + trace_id).encode(), hashlib.sha256).digest()
        self.max_bytes = max_bytes
        self.secrets = tuple(value for key, value in os.environ.items() if value and SECRET.search(key))

    def alias(self, value):
        if re.fullmatch(r'\[个人信息:[0-9a-f]{16}\]', value): return value
        return '[个人信息:' + hmac.new(self.key, value.encode(), hashlib.sha256).hexdigest()[:16] + ']'

    def text(self, value):
        if value.lstrip().startswith(('{', '[')):
            try:
                decoded = json.loads(value)
                if type(decoded) in (dict, list):
                    return json.dumps(self.clean(decoded), ensure_ascii=False)
            except (ValueError, TypeError): pass
        for secret in self.secrets:
            value = value.replace(secret, '[凭证已脱敏]')
        value = re.sub(r'\b[a-z][a-z0-9+.-]*://[^\s/@]+:[^\s/@]*@', '[连接凭证已脱敏]@', value, flags=re.I)
        value = re.sub(r'Bearer\s+[^\s,;\"\']+', 'Bearer [凭证已脱敏]', value, flags=re.I)
        value = re.sub(r'''(?i)(password|passwd|pwd|secret|token|api[_-]?key|authorization|密码|密钥)["']?\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')''', r'\1="[凭证已脱敏]"', value)
        value = re.sub(r'(?i)(password|passwd|pwd|secret|token|api[_-]?key|authorization|密码|密钥)\s*[:=]\s*[\"\']?[^\s,;\"\'}]+', r'\1=[凭证已脱敏]', value)
        value = re.sub(r'\bsk-[A-Za-z0-9_.-]{12,}', '[凭证已脱敏]', value)
        value = ID_CARD.sub(lambda m: self.alias(m[0]), value)
        value = PHONE.sub(lambda m: self.alias(m[0]), value)
        return EMAIL.sub(lambda m: self.alias(m[0]), value)

    def clean(self, value, *, depth=0, seen=None):
        if depth > 40: raise ValueError('depth_limit')
        if value is None or type(value) in (bool, int): return value
        if type(value) is float:
            if not (-float('inf') < value < float('inf')): raise ValueError('nonfinite')
            return value
        if type(value) is str: return self.text(value)
        if type(value) not in (dict, list, tuple): raise ValueError('unsupported_type')
        seen = set() if seen is None else seen
        if id(value) in seen: raise ValueError('cycle')
        seen.add(id(value))
        try:
            if type(value) in (list, tuple):
                return [self.clean(item, depth=depth + 1, seen=seen) for item in value]
            result = {}
            for key, item in value.items():
                if type(key) is not str: raise ValueError('unsupported_key')
                safe_key = self.text(key)
                if SECRET.search(key): result[safe_key] = '[凭证已脱敏]'
                elif PERSONAL.search(key) and type(item) in (str, int): result[safe_key] = self.alias(str(item))
                else: result[safe_key] = self.clean(item, depth=depth + 1, seen=seen)
            return result
        finally: seen.remove(id(value))

    def body(self, value, *, full=False):
        result = {'redaction_version': REDACTION_VERSION, 'status': 'unavailable', 'content': None,
                  'hash': None, 'bytes': None, 'reason': None}
        try:
            cleaned = self.clean(value)
            encoded = json.dumps(cleaned, ensure_ascii=False, allow_nan=False).encode()
            result.update(hash=hashlib.sha256(encoded).hexdigest(), bytes=len(encoded))
            if len(encoded) > self.max_bytes:
                result.update(status='truncated', reason='正文超过容量上限')
            elif not full:
                result.update(status='summary', content={'type': type(value).__name__, 'bytes': len(encoded)})
            else: result.update(status='complete', content=cleaned)
        except Exception:
            result['reason'] = '正文不可安全序列化或脱敏失败'
        return result


class BatchWriter:
    def __init__(self, store, *, capacity=2048, batch_size=128, retries=2):
        if min(capacity, batch_size) < 1 or retries < 0: raise ValueError('invalid writer bounds')
        self.store, self.batch_size, self.retries = store, batch_size, retries
        self.queue = queue.Queue(capacity)
        self.condition = threading.Condition()
        self.stopping = False
        self.sessions = {}
        self.trace_stats = {}
        self.stats = dict(current_pending=0, wait_timeout_total=0, permanent_drop_total=0, write_error_total=0)
        self.worker = threading.Thread(target=self._run, name='diagnostic-mysql', daemon=True)
        self.worker.start()

    def _trace_bump(self, row, key, amount=1):
        trace_ids = {row.get('trace_id'), (row.get('linked_context') or {}).get('trace_id')} - {None, ''}
        for trace_id in trace_ids:
            if trace_id not in self.trace_stats and len(self.trace_stats) >= 100000: continue
            counters = self.trace_stats.setdefault(trace_id, dict.fromkeys(self.stats, 0))
            counters[key] += amount

    def submit(self, row):
        with self.condition:
            if self.stopping:
                self.stats['permanent_drop_total'] += 1
                self._trace_bump(row, 'permanent_drop_total')
                return False
            try: self.queue.put_nowait(row)
            except queue.Full:
                self.stats['permanent_drop_total'] += 1
                self._trace_bump(row, 'permanent_drop_total')
                return False
            self.stats['current_pending'] += 1
            self._trace_bump(row, 'current_pending')
            return True

    def _run(self):
        while True:
            try: first = self.queue.get(timeout=.05)
            except queue.Empty:
                if self.stopping: return
                continue
            rows = [first]
            while len(rows) < self.batch_size:
                try: rows.append(self.queue.get_nowait())
                except queue.Empty: break
            written = False
            for _ in range(self.retries + 1):
                try:
                    self.store.write_batch(rows)
                    written = True
                    break
                except Exception:
                    with self.condition:
                        self.stats['write_error_total'] += 1
                        for row in rows: self._trace_bump(row, 'write_error_total')
            with self.condition:
                if not written: self.stats['permanent_drop_total'] += len(rows)
                self.stats['current_pending'] -= len(rows)
                for row in rows:
                    self._trace_bump(row, 'current_pending', -1)
                    if not written: self._trace_bump(row, 'permanent_drop_total')
                self.condition.notify_all()
            for _ in rows: self.queue.task_done()

    def flush(self, timeout=.1):
        deadline = time.monotonic() + timeout
        with self.condition:
            while self.stats['current_pending']:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.stats['wait_timeout_total'] += 1
                    for counters in self.trace_stats.values():
                        if counters['current_pending']: counters['wait_timeout_total'] += 1
                    return False
                self.condition.wait(remaining)
            return True

    def health(self, trace_id=None):
        with self.condition:
            if trace_id is None: return dict(self.stats)
            return dict(self.trace_stats.get(trace_id) or {**dict.fromkeys(self.stats, 0), 'trace_health_unknown':True})

    def close(self, timeout=1):
        with self.condition: self.stopping = True
        self.flush(timeout)
        self.worker.join(timeout)


class RecordTransport:
    def write_batch(self, rows):
        conn = self.connect()
        try:
            with conn.cursor() as cur:
                for row in rows:
                    if row.get('kind') == 'retention_request':
                        self._expire_run(cur, row)
                        continue
                    if row.get('producer_kind') == 'explicit' and row.get('run_id'):
                        cur.execute('INSERT INTO diagnostic_trace_owners (trace_id,run_id) VALUES (%s,%s) ON DUPLICATE KEY UPDATE trace_id=trace_id', (row['trace_id'],row['run_id']))
                        cur.execute('SELECT run_id FROM diagnostic_trace_owners WHERE trace_id=%s FOR UPDATE', (row['trace_id'],))
                        if cur.fetchone()[0] != row['run_id']: raise ValueError('diagnostic_trace_owner_conflict')
                    linked_traces = {row.get('trace_id'), (row.get('linked_context') or {}).get('trace_id')} - {None, ''}
                    active_traces = set()
                    for candidate in sorted(linked_traces):
                        # Serialize expiry with late records for already-owned traces.
                        cur.execute('SELECT run_id FROM diagnostic_trace_owners WHERE trace_id=%s FOR UPDATE', (candidate,))
                        cur.fetchone()
                        cur.execute('SELECT 1 FROM diagnostic_tombstones WHERE trace_id=%s LIMIT 1 FOR UPDATE', (candidate,))
                        if not cur.fetchone(): active_traces.add(candidate)
                    if linked_traces and not active_traces: continue
                    stored_trace = row.get('trace_id') if row.get('trace_id') in active_traces else next(iter(sorted(active_traces)), '')
                    metadata = {key: value for key, value in row.items() if key != 'body'}
                    cur.execute('INSERT INTO diagnostic_records (record_id,trace_id,kind,source_id,sequence_no,metadata) VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE record_id=record_id',
                                (row['event_id'], stored_trace, row.get('kind','event'), row.get('source_id'), row.get('sequence'), json.dumps(metadata,ensure_ascii=False,allow_nan=False)))
                    for linked_trace in sorted(active_traces):
                        cur.execute('INSERT INTO diagnostic_event_traces (record_id,trace_id) VALUES (%s,%s) ON DUPLICATE KEY UPDATE record_id=record_id', (row['event_id'], linked_trace))
                    if 'body' in row:
                        cur.execute('INSERT INTO diagnostic_bodies (record_id,body) VALUES (%s,%s) ON DUPLICATE KEY UPDATE record_id=record_id', (row['event_id'],json.dumps(row['body'],ensure_ascii=False,allow_nan=False)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally: conn.close()


EVENT_NAMES_ZH = {
    'agent.action.selected': '选择执行任务',
    'agent.decision': '决策下一步',
    'agent.loop.cancelled': '运行取消',
    'agent.loop.started': '开始问答运行',
    'agent.observation.received': '接收任务结果',
    'agent.stage.failed': '执行阶段失败',
    'agent.tasks.skipped': '跳过未执行任务',
    'answer.completed': '完成回答',
    'answer.repair.failed': '答案修复失败',
    'answer.repaired': '自动修复答案',
    'answer.text': '保存最终回答',
    'compose.rejected': '拒绝整合回答',
    'compose.template': '保存已生成的模板草稿',
    'compose.validation': '核验润色结果',
    'diagnostic.schema.checked': '核验诊断存储结构',
    'evaluation.case.started': '开始模型评测用例',
    'frontdoor.completed': '完成前置路由判定',
    'intent.completed': '完成问题理解',
    'intent.follow_up': '识别追问并改写问题',
    'llm.attempt.started': '开始模型调用',
    'llm.budget.exhausted': '模型调用预算耗尽',
    'llm.called': '模型调用实际结束',
    'llm.output.validated': '校验模型结构化输出',
    'rag.answer.failed': '法规回答生成失败',
    'rag.candidates': '记录召回候选顺序',
    'rag.citations.validated': '核验法规引用集合',
    'rag.domain.called': '开始法规问答',
    'rag.domain.completed': '完成法规问答',
    'rag.evidence.selected': '记录采用法规证据',
    'rag.recall.completed': '记录实际分路召回与融合',
    'rag.rerank': '重排法规证据',
    'rag.rerank.completed': '记录重排后的候选',
    'rag.selection.completed': '记录最终证据取舍',
    'reference.missing': '参考资料缺失',
    'routing.completed': '完成任务规划',
    'routing.follow_up': '沿用上一轮规划追问',
    'session.response.snapshot': '保存原始返回快照',
    'session.transaction.committed': '确认会话事务提交',
    'session.transaction.failed': '记录会话保存失败',
    'session.transaction.started': '开始保存会话事务',
    'skill.failed': '记录能力失败',
    'skill.fallback': '记录能力降级',
    'skill.model.validated': '核验模型业务输出',
    'skill.slots.validated': '记录槽位规范化与修正',
    'skill.term_filter': '应用业务口径过滤',
    'skill.time_range_corrected': '校正业务时间范围',
    'sql.executed': '执行只读查询',
    'sql.execution.failed': '最终查询执行失败',
    'sql.execution.started': '开始执行最终查询',
    'sql.validation.failed': '查询条件校验未通过',
    'task.actual.finished': '任务底层实际结束',
    'task.attempt.started': '开始任务尝试',
    'task.wait.stopped': '停止等待任务',
    'trace.collection.error': '观测采集不完整',
}


_METADATA_FIELDS = {'event','seq','run_id','trace_id','phase','t_ms','task_id','task_attempt_id',
    'attempt_id','model_attempt_id','node_trace_id','node_span_id','status','route','model',
    'requested_model','actual_model','previous_model_attempt_id','switch_reason','budget_before_s','budget_after_s','backend','provider','retry','budget_s','usage','latency_ms',
    'started_at','ended_at','adopted','semantic_adopted','fallback_used','row_count','truncated',
    'executor','metric_name','capability','provided_ids','actual_ids','illegal_ids','missing_citations',
    'execution_mode','task_count','loop_count','origin','tool_name','transport','timeout_ms'}


class DiagnosticSession:
    """One explicit producer. Full level is selected only by trusted Python code.

    Source closure is explicit; answer.completed is not closure because actual
    model calls can return late. Callers must close after joining producers.
    """
    def __init__(self, trace_id, run_id, writer, *, full=False):
        import uuid
        self.trace_id, self.run_id, self.writer = trace_id, run_id, writer
        self.full = full
        self.redactor = Redactor(trace_id)
        self.source_id = 'explicit-' + uuid.uuid4().hex
        self.sequence = 0
        self.lock = threading.RLock()
        self.closed = False
        self.errors = 0
        self.pending_models = set()
        self.pending_tasks = set()
        self.pending_transactions = set()
        self.terminal_seen = False
        from app.observability.bootstrap import _installer
        monitor = _installer.monitor
        for producer_kind, source_id in (('explicit', self.source_id), ('native', monitor._source_id if monitor else None)):
            self.writer.submit({'event_id':self.source_id + ':register:' + producer_kind,
                                'trace_id':trace_id,'run_id':run_id,'kind':'source_registration',
                                'source_id':source_id,'producer_kind':producer_kind,'expected':True,
                                'source_available':source_id is not None,'timestamp_ns':time.time_ns()})

    def record(self, record, body=None):
        # All diagnostic exceptions remain on the observation side.
        try:
            with self.lock:
                if hasattr(self.writer, 'sessions'):
                    with self.writer.condition:
                        if self.trace_id in self.writer.sessions or len(self.writer.sessions) < 10000:
                            self.writer.sessions[self.trace_id] = self
                        else: self.errors += 1
                self.sequence += 1
                metadata = {key: value for key, value in record.items() if key in _METADATA_FIELDS}
                details = {key: value for key, value in record.items() if key not in _METADATA_FIELDS}
                if record.get('event') == 'routing.completed':
                    plan = record.get('payload') or {}
                    metadata['plan_version'] = plan.get('plan_version')
                    metadata['task_graph'] = [{'task_id':task.get('task_id'), 'depends_on':task.get('depends_on') or []}
                                              for task in (plan.get('candidate_solution') or {}).get('tasks', [])]
                event = self.redactor.clean(metadata)
                event['name_zh'] = EVENT_NAMES_ZH.get(record.get('event'), '记录执行事件')
                event.update(event_id=f'{self.source_id}:{self.sequence}', source_id=self.source_id,
                             sequence=self.sequence, kind='event', producer_kind='explicit', trace_id=self.trace_id, run_id=self.run_id,
                             schema=1, policy_version='diagnostic-policy-v1', detail_level='full' if self.full else 'summary',
                             timestamp_ns=time.time_ns(), monotonic_ns=time.monotonic_ns())
                if body is not None or details:
                    content = {'details': details, 'content': body} if details else body
                    event['body'] = self.redactor.body(content, full=self.full)
                if self.closed:
                    event['after_source_close'] = True
                    self.closed = False
                name = record.get('event')
                model_id = record.get('model_attempt_id') or record.get('attempt_id')
                task_id = record.get('task_attempt_id') or record.get('attempt_id')
                if name == 'llm.attempt.started': self.pending_models.add(model_id)
                if name == 'llm.called': self.pending_models.discard(model_id)
                if name == 'task.attempt.started': self.pending_tasks.add(task_id)
                if name == 'task.actual.finished': self.pending_tasks.discard(task_id)
                if name == 'session.transaction.started': self.pending_transactions.add(self.run_id)
                if name in {'session.transaction.committed','session.transaction.failed'}: self.pending_transactions.discard(self.run_id)
                if name == 'answer.completed': self.terminal_seen = True
                if not self.writer.submit(event): self.errors += 1
                if self.terminal_seen and not self.pending_models and not self.pending_tasks and not self.pending_transactions: self.close()
        except Exception:
            self.errors += 1

    def close(self):
        with self.lock:
            if self.closed or self.pending_models or self.pending_tasks or self.pending_transactions: return
            self.closed = True
            self.writer.submit({'event_id': self.source_id + ':closed:' + str(self.sequence), 'trace_id': self.trace_id,
                                'run_id': self.run_id, 'kind': 'producer', 'producer_kind':'explicit', 'source_id': self.source_id,
                                'sequence': self.sequence, 'expected_count': self.sequence,
                                'closed': True, 'permanent_drop_total': self.errors})


class NativeConsumer:
    """Persist each drain exactly once; position relations remain event attributes.

    Global source sequences span traces. Source manifests use an empty trace key
    and are looked up by source_id, never interpreted as per-trace contiguous IDs.
    """
    def __init__(self, writer):
        self.writer = writer
        self.stop_event = threading.Event()
        self.revision = 0
        self.errors = 0
        self.last_retention_poll = 0
        self.thread = threading.Thread(target=self._run, name='diagnostic-native', daemon=True)
        self.thread.start()

    def consume(self):
        from app.observability.bootstrap import drain
        batch = drain(512)
        positions = {}
        for relation in batch['positions']:
            positions.setdefault(relation['event_id'], []).append(relation)
        redactors = {}
        for event in batch['events']:
            trace_id = event.get('trace_id') or ''
            if trace_id not in redactors: redactors[trace_id] = Redactor(trace_id)
            record = redactors[trace_id].clean(event)
            record.update(kind='event', producer_kind='native', positions=positions.get(event['event_id'], []))
            self.writer.submit(record)
        source = batch.get('source_id')
        if source and (batch['events'] or batch['health'].get('installation_state') == 'closed'):
            self.revision += 1
            health = batch['health']
            self.writer.submit({'event_id': f'{source}:snapshot:{self.revision}', 'kind': 'producer',
                                'trace_id': '', 'source_id': source, 'revision': self.revision,
                                'closed': health.get('installation_state') == 'closed',
                                'expected_count': health.get('producer_sequence'),
                                'health': health})
        from app.observability.bootstrap import _installer
        monitor = _installer.monitor
        with self.writer.condition: sessions = list(self.writer.sessions.values())
        for session in sessions:
            if monitor is None: continue
            with session.lock:
                window = monitor.trace_window(session.trace_id)
                closed = session.closed and window['active_calls'] == 0 and window['expected_count'] == window['drained_count'] + window['source_dropped_total']
                if closed:
                    self.revision += 1
                    self.writer.submit({'event_id': f'{source}:window:{session.trace_id}:{self.revision}',
                                        'kind': 'producer', 'producer_kind':'native', 'trace_id': session.trace_id, 'run_id':session.run_id,
                                        'source_id': source, 'closed': True, 'revision': self.revision,
                                        **window})
                    with self.writer.condition:
                        if self.writer.sessions.get(session.trace_id) is session:
                            self.writer.sessions.pop(session.trace_id)
        if time.monotonic() - self.last_retention_poll >= 5:
            self.last_retention_poll = time.monotonic()
            from .diagnostic import deliver_diagnostic_jobs
            deliver_diagnostic_jobs(self.writer.store, self.writer)
        return batch['health'].get('recorded_events', 0)

    def _run(self):
        while not self.stop_event.wait(.1):
            try: self.consume()
            except Exception: self.errors += 1

    def close(self):
        from app.observability.bootstrap import close
        self.stop_event.set()
        self.thread.join(2)
        close()
        try:
            while self.consume(): pass
        except Exception: self.errors += 1
        self.writer.close()


def connect_mysql(config):
    import pymysql
    return pymysql.connect(**config,charset='utf8mb4',autocommit=False,
                           connect_timeout=2,read_timeout=2,write_timeout=2)
