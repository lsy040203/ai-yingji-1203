"""Lazy, payload-free application monitoring and explicit causal scopes.

A native invocation freezes its context at PY_START. Later run/task binding is a
separate CONTEXT_LINK; it never rewrites that invocation's identity. Cross-trace
or cross-run calls retain a causal reference rather than a false parent. No
business arguments or objects are inspected by callbacks.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
import dis
import os
from pathlib import Path
import sys
import threading
import time
import types
import uuid

from app.observability.monitoring import ExecutionMonitor, EVENT_NAMES, GLOBAL_EVENTS, CODE_REVISION_ALGORITHM, code_digest
from app.observability.registry import PathEvents

_execution = ContextVar('yingji_execution_scope', default=None)
_cause = ContextVar('yingji_execution_cause', default=None)
_active = None
_UNSET = object()
_FIELDS = ('trace_id', 'run_id', 'task_id', 'attempt_id')


def _snapshot():
    context = dict(_execution.get() or {})
    legacy = sys.modules.get('app.observability.runtime')
    legacy_context = legacy._context.get() if legacy is not None and hasattr(legacy, '_context') else None
    trace = context.get('trace_id') or (legacy_context.trace_id if legacy_context else None)
    return {**{key: context.get(key) for key in _FIELDS}, 'trace_id': trace,
            'explicit_span_id': legacy_context.span_id if legacy_context and legacy_context.trace_id == trace else None,
            'scope_kind': 'operation' if context.get('run_id') else 'request' if trace else 'startup'}


@contextmanager
def execution_scope(*, trace_id=_UNSET, run_id=_UNSET, task_id=_UNSET, attempt_id=_UNSET, new_root=False):
    context = {} if new_root else dict(_execution.get() or {})
    values = dict(trace_id=trace_id, run_id=run_id, task_id=task_id, attempt_id=attempt_id)
    for key, value in values.items():
        if value is not _UNSET:
            if value is None:
                context[key] = None
            elif type(value) is str and len(value) <= 512:
                context[key] = value
            else:
                context[key] = None
                if _active is not None: _active._integration_errors['invalid_context_field'] += 1
    if new_root and not context.get('trace_id'): context['trace_id'] = uuid.uuid4().hex
    token = _execution.set(context)
    legacy = sys.modules.get('app.observability.runtime'); legacy_token = None
    if new_root and legacy is not None:
        legacy_token = legacy._context.set(legacy.TraceContext(context['trace_id'], None))
    try:
        if _active is not None: _active.associate_current_call()
        yield context
    finally:
        if legacy_token is not None: legacy._context.reset(legacy_token)
        _execution.reset(token)


def _captured(fn, args, kwargs):
    context = copy_context()
    cause = _active.current_call_id() if _active is not None else None
    def invoke():
        marker = _cause.set(cause)
        try: return fn(*args, **kwargs)
        finally: _cause.reset(marker)
    return lambda: context.run(invoke)


def submit_with_context(executor, fn, *args, **kwargs):
    return executor.submit(_captured(fn, args, kwargs))


def thread_with_context(*, target, args=(), kwargs=None, **options):
    return threading.Thread(target=_captured(target, args, kwargs or {}), **options)


def create_task(coroutine, **kwargs):
    import asyncio
    marker = _cause.set(_active.current_call_id() if _active is not None else None)
    try: return asyncio.create_task(coroutine, **kwargs)
    finally: _cause.reset(marker)


class ApplicationMonitor(ExecutionMonitor):
    """One owned sys.monitoring slot, fixed manifest, bounded incrementally drained events.

    Installation never imports manifest modules. Global PY_START lazily binds a
    matching code revision before its first instruction. Raw and path relations
    share event IDs; path relations are not extra calls or independent spans.
    close stops observation but retains buffered events for a final drain.
    """
    def __init__(self, bundle, *, diagnostic=False, **kwargs):
        super().__init__(**kwargs)
        if bundle.get('python') != [3, 12] or bundle.get('code_revision_algorithm') != CODE_REVISION_ALGORITHM:
            raise ValueError('unsupported manifest runtime/digest')
        self._root = str(Path(bundle['project_root']).resolve())
        self._manifest = bundle
        self._diagnostic = diagnostic
        self._files = {str(Path(self._root) / relative): entry for relative, entry in bundle['files'].items()}
        self._plans = {}
        self._resolved_filenames = {}
        self._filename_cache_limit = self.max_codes + 1024
        self._instruction_offsets = defaultdict(set)
        merged = {'positions': {}}
        for filename, entry in self._files.items():
            plans = defaultdict(list)
            for unit in entry['code_units']: plans[unit['code_revision']].append(unit)
            self._plans[filename] = plans
            if entry.get('collector_boundary'): continue
            merged['positions'].update(entry['mapping']['positions'])
            for position in entry['mapping']['positions'].values():
                for trigger in position['triggers']:
                    if trigger['event'] == 'INSTRUCTION':
                        self._instruction_offsets[trigger['code_revision']].add(trigger['offset'])
        self._adapter = PathEvents(merged, bundle['registry']['active'])
        self._records = deque()
        self._drain_lock = threading.Lock()
        self._integration_errors = Counter()
        self._source_exclusions = Counter()
        self._call_contexts = {}
        self._owns_slot = False
        self._tool_name = 'yingji.application.' + self._source_id
        self._local_mask = 0
        self._drained = 0
        self._trace_issued = Counter()
        self._trace_dropped = Counter()
        self._trace_drained = Counter()
        self._trace_errors = Counter()
        self._unassigned_errors = 0
        self._trace_unassigned_baseline = {}
        self._trace_last_sequence = {}

    def _discard_call(self, frame_id):
        call = super()._discard_call(frame_id)
        if call is not None: self._call_contexts.pop(call['call_id'], None)
        return call

    def _resolve_filename(self, filename):
        if filename.startswith('<') and filename.endswith('>'): return None
        if filename in self._resolved_filenames: return self._resolved_filenames[filename]
        if len(self._resolved_filenames) >= self._filename_cache_limit:
            self._integration_errors['source_path_capacity'] += 1
            return None
        resolved = os.path.realpath(os.path.abspath(filename))
        self._resolved_filenames[filename] = resolved
        return resolved

    def _verified_aliases(self, code, filename):
        aliases = {}
        pending = [code]
        while pending:
            current = pending.pop()
            if type(current) is types.CodeType:
                if self._resolve_filename(current.co_filename) != filename: return None
                aliases[current.co_filename] = filename
                pending.extend(current.co_consts)
            elif type(current) in {tuple, frozenset}:
                pending.extend(current)
        return aliases

    def _register_lazy(self, code):
        if code.co_filename.startswith('<') and code.co_filename.endswith('>'):
            self._source_exclusions['non_disk_filename_starts'] += 1
            return False
        filename = self._resolve_filename(code.co_filename)
        if filename is None: return False
        entry = self._files.get(filename)
        if entry is None:
            if any(filename.startswith(os.path.join(self._root, area) + os.sep) for area in ('app', 'scripts')):
                self._integration_errors['source_not_in_manifest'] += 1
            return False
        if entry.get('collector_boundary'): return False
        if len(self._codes) >= self.max_codes:
            self._integration_errors['code_capacity'] += 1
            return False
        observed_revision = code_digest(code)
        aliases = self._verified_aliases(code, filename)
        revision = code_digest(code, filename_aliases=aliases) if aliases is not None else None
        units = self._plans[filename].get(revision)
        if not units:
            self._integration_errors['code_revision_mismatch'] += 1
            return False
        unit = units[0]
        if unit['node_id'] is None:
            self._integration_errors['unresolved_code_identity'] += 1
        self._codes[id(code)] = {'code': code, 'node_id': unit['node_id'] or 'unresolved-code.' + revision,
            'name_zh': unit.get('name_zh') or '代码职责尚待审核', 'name_reviewed': unit.get('name_reviewed') is True,
            'code_revision': revision, 'instructions': {i.offset: i for i in dis.get_instructions(code)},
            'code_qualname': code.co_qualname, 'observed_filename': code.co_filename,
            'source_file': filename, 'observed_code_revision': observed_revision,
            'code_binding': 'canonical_exact' if observed_revision == revision else 'verified_filename_alias'}
        sys.monitoring.set_local_events(self.tool_id, code, self._local_mask)
        return True

    def _callback(self, event):
        def callback(code, offset, *args):
            frame = None
            try:
                if id(code) not in self._codes:
                    if event != 'PY_START': return
                    with self._lock:
                        before_errors = sum(self._integration_errors.values())
                        registered = self._register_lazy(code)
                        added_errors = sum(self._integration_errors.values()) - before_errors
                        if added_errors:
                            trace_id = _snapshot().get('trace_id')
                            if trace_id: self._trace_errors[trace_id] += added_errors
                            else: self._unassigned_errors += added_errors
                        if not registered: return sys.monitoring.DISABLE
                if event == 'INSTRUCTION' and offset not in self._instruction_offsets[self._codes[id(code)]['code_revision']]:
                    return sys.monitoring.DISABLE
                frame = sys._getframe(1)
                with self._lock: self._record(event, code, offset, args, frame)
            except BaseException as exc:
                with self._lock:
                    self._errors += 1
                    context = (self._calls.get(id(frame), {}).get('context') if frame is not None else None) or _snapshot()
                    trace_id = context.get('trace_id')
                    if trace_id: self._trace_errors[trace_id] += 1
                    else: self._unassigned_errors += 1
                    if frame is not None:
                        self._discard_call(id(frame))
                if not isinstance(exc, Exception): raise
        return callback

    def _record(self, event, code, offset, args, frame):
        clock = {'monotonic_ns': time.monotonic_ns(), 'timestamp_ns': time.time_ns()}
        existing = self._calls.get(id(frame))
        context = _snapshot() if event == 'PY_START' else dict(existing.get('context', {})) if existing else {}
        before = len(self._records)
        previous_sequence = self._sequence
        previous_dropped = self._dropped
        previous_unknown = self._unknown
        super()._record(event, code, offset, args, frame)
        if self._sequence > previous_sequence and context.get('trace_id'):
            trace_id = context['trace_id']
            if trace_id in self._trace_issued or len(self._trace_issued) < 100000:
                self._trace_unassigned_baseline.setdefault(trace_id, self._unassigned_errors)
                self._trace_issued[trace_id] += 1
                self._trace_dropped[trace_id] += self._dropped - previous_dropped
                self._trace_errors[trace_id] += self._unknown - previous_unknown
                self._trace_last_sequence[trace_id] = self._sequence
            else: self._integration_errors['trace_window_capacity'] += 1
        if self._sequence == previous_sequence and self._unknown > previous_unknown:
            trace_id = context.get('trace_id')
            if trace_id: self._trace_errors[trace_id] += self._unknown - previous_unknown
            else: self._unassigned_errors += self._unknown - previous_unknown
        call = self._calls.get(id(frame)) if event == 'PY_START' else existing
        if call is None: return
        if event == 'PY_START':
            parent_id = call['parent_call_id']; parent = self._call_contexts.get(parent_id)
            cause = _cause.get() if parent_id is None else None
            if parent is not None and (parent.get('trace_id') != context.get('trace_id') or
                parent.get('run_id') and context.get('run_id') and parent['run_id'] != context['run_id']):
                cause = parent_id
                call.update(parent_call_id=None, parent_relation='context_boundary')
            context['caused_by_call_id'] = cause
            context['call_start_observed'] = True
            call['context'] = context
            self._call_contexts[call['call_id']] = context
        if len(self._records) > before:
            record = self._records[-1]
            record.update(context, **clock, record_type='native', code_qualname=code.co_qualname,
                          name_reviewed=self._codes[id(code)]['name_reviewed'],
                          parent_call_id=call['parent_call_id'], parent_relation=call['parent_relation'])
            record.update({key: self._codes[id(code)][key] for key in
                           ('observed_filename', 'source_file', 'observed_code_revision', 'code_binding')})

    def _current_call(self):
        frame = sys._getframe(1)
        while frame is not None:
            call = self._calls.get(id(frame))
            if call is not None and call['code'] is frame.f_code:
                return call
            frame = frame.f_back
        return None

    def current_call_id(self):
        with self._lock:
            call = self._current_call()
            return call['call_id'] if call else None

    def associate_current_call(self):
        try:
            with self._lock:
                call = self._current_call()
                if call is None: return
                self._sequence += 1
                record = {**call.get('context', {}), 'record_type': 'context_link', 'event': 'CONTEXT_LINK',
                          'source_id': self._source_id, 'event_id': f'{self._source_id}:event:{self._sequence}',
                          'sequence': self._sequence, 'call_id': call['call_id'], 'linked_context': _snapshot(),
                          'monotonic_ns': time.monotonic_ns(), 'timestamp_ns': time.time_ns(),
                          'pid': self._pid, 'thread_id': threading.get_ident()}
                for trace_id in {record.get('trace_id'), record['linked_context'].get('trace_id')} - {None}:
                    if trace_id in self._trace_issued or len(self._trace_issued) < 100000:
                        self._trace_unassigned_baseline.setdefault(trace_id, self._unassigned_errors)
                        self._trace_issued[trace_id] += 1
                        self._trace_last_sequence[trace_id] = self._sequence
                    else: self._integration_errors['trace_window_capacity'] += 1
                if len(self._records) < self.capacity: self._records.append(record)
                else:
                    self._dropped += 1
                    for trace_id in {record.get('trace_id'), record['linked_context'].get('trace_id')} - {None}:
                        self._trace_dropped[trace_id] += 1
        except Exception:
            self._integration_errors['context_link_failure'] += 1
            trace_id = _snapshot().get('trace_id')
            if trace_id: self._trace_errors[trace_id] += 1
            else: self._unassigned_errors += 1

    def attach_active_entries(self):
        """Record an explicit attachment, never a fabricated historical PY_START.

        Direct scripts necessarily run their minimal bootstrap prefix before
        installation. All subsequent real instructions and terminal events are
        observed. The prefix and this attachment are reported separately.
        """
        frame = sys._getframe(1)
        while frame is not None:
            code = frame.f_code
            if id(code) not in self._codes and code.co_name == '<module>':
                try:
                    with self._lock:
                        if self._register_lazy(code):
                            before = len(self._records)
                            self._record('PY_START', code, frame.f_lasti, (), frame)
                            if len(self._records) > before:
                                self._records[-1].update(event='PY_ATTACH', entry_kind='after_minimal_bootstrap',
                                                       historical_start_observed=False, call_start_observed=False)
                                self._calls[id(frame)]['context']['call_start_observed'] = False
                except Exception: self._integration_errors['entry_attach_failure'] += 1
            frame = frame.f_back

    def __enter__(self):
        global _active
        if self._running or self._used: raise RuntimeError('monitor instances are single-use')
        if sys.version_info[:2] != (3, 12) or not hasattr(sys, 'monitoring'):
            raise RuntimeError('application monitoring requires CPython 3.12')
        try: sys.monitoring.use_tool_id(self.tool_id, self._tool_name)
        except ValueError as exc: raise RuntimeError('monitoring slot already owned') from exc
        self._owns_slot = True
        try:
            global_mask = sys.monitoring.events.PY_START
            for name in EVENT_NAMES:
                flag = getattr(sys.monitoring.events, name)
                callback = self._callback(name); self._callbacks[name] = callback
                sys.monitoring.register_callback(self.tool_id, flag, callback)
                if name in GLOBAL_EVENTS: global_mask |= flag
                else: self._local_mask |= flag
            self._running = self._used = True; _active = self
            sys.monitoring.set_events(self.tool_id, global_mask)
        except BaseException:
            self.close(); raise
        return self

    def close(self):
        global _active
        if not self._owns_slot: return
        if sys.monitoring.get_tool(self.tool_id) == self._tool_name:
            sys.monitoring.set_events(self.tool_id, 0)
            for registration in self._codes.values():
                sys.monitoring.set_local_events(self.tool_id, registration['code'], 0)
            for name in self._callbacks:
                sys.monitoring.register_callback(self.tool_id, getattr(sys.monitoring.events, name), None)
            sys.monitoring.free_tool_id(self.tool_id)
        else: self._integration_errors['slot_ownership_lost'] += 1
        self._owns_slot = False; self._running = False; self._callbacks.clear()
        if _active is self: _active = None

    def drain(self, max_events=None):
        if max_events is not None and (type(max_events) is not int or max_events < 1):
            raise ValueError('max_events must be a positive integer')
        with self._drain_lock:
            with self._lock:
                count = len(self._records) if max_events is None else min(max_events, len(self._records))
                events = [self._records.popleft() for _ in range(count)]
                self._drained += count
                for record in events:
                    for trace_id in {record.get('trace_id'), (record.get('linked_context') or {}).get('trace_id')} - {None}:
                        self._trace_drained[trace_id] += 1
            try:
                paths = self._adapter.translate([event for event in events if event['record_type'] == 'native'])
                relations = [{key: event.get(key) for key in ('event_id', 'position_id', 'position_name_zh', 'path_role', 'iteration', 'loop_iterations', 'name_reviewed')}
                             for event in paths]
            except BaseException as exc:
                self._integration_errors['adapter_failure'] += 1; relations = []
                affected = {item.get('trace_id') for item in events} - {None}
                if not affected: self._unassigned_errors += 1
                for trace_id in affected: self._trace_errors[trace_id] += 1
                if not isinstance(exc, Exception):
                    self._integration_errors['drain_interrupted_events'] += len(events)
                    raise
            return {'schema': 1, 'source_id': self._source_id, 'events': events, 'positions': relations,
                    'health': self.health()}

    def trace_window(self, trace_id):
        """Issued counts use the global source sequence; other traces are not gaps."""
        with self._lock:
            return {'source_id': self._source_id, 'trace_id': trace_id,
                    'expected_count': self._trace_issued.get(trace_id, 0),
                    'drained_count': self._trace_drained.get(trace_id, 0),
                    'last_sequence': self._trace_last_sequence.get(trace_id),
                    'source_sequence': self._sequence,
                    'active_calls': sum(context.get('trace_id') == trace_id for context in self._call_contexts.values()),
                    'source_dropped_total': self._trace_dropped.get(trace_id, 0),
                    'source_errors': self._trace_errors.get(trace_id, 0),
                    'unassigned_source_errors': self._unassigned_errors - self._trace_unassigned_baseline.get(trace_id, self._unassigned_errors),
                    'diagnostic_manifest': self._diagnostic}

    def health(self):
        result = super().health()
        result.update(unassigned_errors=self._unassigned_errors, producer_sequence=self._sequence, active_contexts=len(self._call_contexts), resolved_filenames=len(self._resolved_filenames), diagnostic_manifest=self._diagnostic, source_id=self._source_id, registered_codes=len(self._codes), drained_events=self._drained,
                      integration_errors=dict(self._integration_errors), source_exclusion_counts=dict(self._source_exclusions),
                      manifest_coverage=self._manifest['coverage'], installation_state='running' if self._running else 'closed',
                      completeness_scope='native_buffer_and_path_adapter_only', adapter_dropped_ordinals=self._adapter.dropped_ordinals)
        result['collection_complete'] = result['complete'] and not self._call_contexts and not self._integration_errors and not self._adapter.dropped_ordinals
        result['ready_for_acceptance'] = (not self._diagnostic and result['collection_complete'] and
            all(self._manifest['coverage'].get(key) is True for key in ('names_review_complete', 'identity_review_complete', 'code_units_complete', 'mapping_complete')))
        return result
