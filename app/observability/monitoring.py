"""CPython 3.12 execution evidence, opt-in and payload-free.

Only explicitly registered code objects are collected. No AST rewrites, wrappers,
user hooks, object serialization or I/O occurs in callbacks. This file's own code
is the precise recursion exclusion boundary. Raw instruction/edge evidence is
NOT an assertion that all AST paths have semantic mappings. Storage and reviewed
business names are supplied by the integration and manifest layers.
"""
from __future__ import annotations

import dis
import hashlib
import json
import struct
import os
import sys
import threading
import types
import uuid

CODE_REVISION_ALGORITHM = 'python-code-fields-v1'


def code_digest(code, *, filename_aliases=None):
    """Canonical code metadata without marshal reference-count flags.

    Constants are tagged builtin values only. IEEE float/complex bits preserve
    negative zero and NaN payloads; frozenset members are canonically sorted.
    Unsupported constants fail explicitly, never call user repr/str hooks.
    Optional caller-verified aliases affect only co_filename fields, never
    string constants or the live code object. Without aliases v1 is unchanged.
    """
    if filename_aliases is not None and (type(filename_aliases) is not dict or
        any(type(k) is not str or type(v) is not str for k, v in filename_aliases.items())):
        raise TypeError('filename aliases must be a plain string mapping')
    aliases = filename_aliases or {}
    def normalize(value):
        typ = type(value)
        if typ is types.CodeType:
            fields = ('co_argcount', 'co_posonlyargcount', 'co_kwonlyargcount',
                      'co_nlocals', 'co_stacksize', 'co_flags', 'co_code',
                      'co_consts', 'co_names', 'co_varnames', 'co_filename',
                      'co_name', 'co_qualname', 'co_firstlineno', 'co_linetable',
                      'co_exceptiontable', 'co_freevars', 'co_cellvars')
            return ['code', [[field, normalize(aliases.get(value.co_filename, value.co_filename) if field == 'co_filename' else getattr(value, field))] for field in fields]]
        if value is None: return ['none']
        if value is Ellipsis: return ['ellipsis']
        if typ is bool: return ['bool', value]
        if typ is int: return ['int', hex(value)]
        if typ is float: return ['float64', struct.pack('>d', value).hex()]
        if typ is complex: return ['complex128', struct.pack('>dd', value.real, value.imag).hex()]
        if typ is str: return ['str', value]
        if typ is bytes: return ['bytes', value.hex()]
        if typ is tuple: return ['tuple', [normalize(v) for v in value]]
        if typ is frozenset:
            members = [normalize(v) for v in value]
            members.sort(key=lambda v: json.dumps(v, ensure_ascii=True, separators=(',', ':')))
            return ['frozenset', members]
        raise ValueError('unsupported code constant for deterministic digest')
    if type(code) is not types.CodeType:
        raise TypeError('expected code object')
    payload = json.dumps([CODE_REVISION_ALGORITHM, normalize(code)], ensure_ascii=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode()).hexdigest()


EVENT_NAMES = ('PY_START', 'PY_RESUME', 'PY_RETURN', 'PY_YIELD', 'PY_UNWIND',
               'PY_THROW', 'RAISE', 'RERAISE', 'EXCEPTION_HANDLED',
               'BRANCH', 'JUMP', 'INSTRUCTION')
GLOBAL_EVENTS = {'PY_UNWIND', 'PY_THROW', 'RAISE', 'RERAISE', 'EXCEPTION_HANDLED'}


class ExecutionMonitor:
    """One explicitly owned monitoring slot; bounded, non-sampling evidence.

    Overflow makes completeness false. Frame identities are not retained as frame
    objects: suspended abandoned calls remain unknown until close, with a bounded
    state table. Starting a new call replaces any reused frame address. Threads
    start independent roots; task/transport causal propagation is not claimed.
    """
    tool_id = 3

    def __init__(self, capacity=100000, max_calls=10000, max_codes=10000):
        if any(type(v) is not int or v < 1 for v in (capacity, max_calls, max_codes)):
            raise ValueError('capacities must be positive integers')
        self.capacity, self.max_calls, self.max_codes = capacity, max_calls, max_codes
        self._codes, self._calls, self._records = {}, {}, []
        self._sequence = self._call_sequence = 0
        self._dropped = self._errors = self._unknown = 0
        self._running = False
        self._used = False
        self._callbacks = {}
        self._lock = threading.RLock()
        self._pid = os.getpid()
        self._source_id = uuid.uuid4().hex

    def register(self, code, node_id, name_zh):
        if self._running or self._used:
            raise RuntimeError('registration is frozen after installation')
        if not isinstance(code, types.CodeType):
            raise TypeError('expected a code object')
        if code.co_filename == __file__:
            raise ValueError('collector code is the recursion boundary')
        if not isinstance(node_id, str) or not node_id or not isinstance(name_zh, str) or not name_zh:
            raise ValueError('explicit reviewed ID and responsibility name required')
        if id(code) in self._codes or any(r['node_id'] == node_id for r in self._codes.values()):
            raise ValueError('duplicate code or responsibility ID')
        if len(self._codes) >= self.max_codes:
            raise ValueError('code registration capacity exceeded')
        instructions = {i.offset: i for i in dis.get_instructions(code)}
        self._codes[id(code)] = {'code': code, 'node_id': node_id, 'name_zh': name_zh,
            'code_revision': code_digest(code),
            'instructions': instructions}

    def _discard_call(self, frame_id):
        """Single lifecycle invalidation hook for bounded dependent metadata."""
        return self._calls.pop(frame_id, None)

    def _callback(self, event):
        def callback(code, offset, *args):
            # sys.monitoring suppresses recursive monitoring while this callback
            # executes, including stdlib functions called here. No blanket app
            # observability namespace exemption is used.
            if id(code) not in self._codes:
                return
            frame = None
            try:
                frame = sys._getframe(1)
                with self._lock:
                    self._record(event, code, offset, args, frame)
            except BaseException as exc:
                # Isolate ordinary collection faults; process control must propagate.
                with self._lock:
                    self._errors += 1
                    # A failed event invalidates this invocation, even for a
                    # nonterminal event. Never let a recycled frame address
                    # inherit the old invocation or become a false parent.
                    if frame is not None:
                        self._discard_call(id(frame))
                if not isinstance(exc, Exception): raise
        return callback

    def _record(self, event, code, offset, args, frame):
        if frame.f_code is not code or os.getpid() != self._pid:
            self._unknown += 1
            return
        registration = self._codes[id(code)]
        key = id(frame)
        if event == 'PY_START':
            parent = frame.f_back
            parent_call_id = None
            parent_relation = 'root'
            while parent is not None:
                ancestor = self._calls.get(id(parent))
                if ancestor is not None:
                    if ancestor['code'] is parent.f_code:
                        parent_call_id = ancestor['call_id']
                        parent_relation = 'observed'
                    else:
                        self._discard_call(id(parent))
                        self._unknown += 1
                        parent_relation = 'unknown'
                    break
                if id(parent.f_code) in self._codes:
                    # A registered parent without state may have lost its start
                    # or a later event. Do not attach to a more distant ancestor.
                    self._unknown += 1
                    parent_relation = 'unknown'
                    break
                parent = parent.f_back
            self._call_sequence += 1
            if len(self._calls) >= self.max_calls and key not in self._calls:
                self._unknown += 1
                return
            self._discard_call(key)
            self._calls[key] = {'call_id': f'{self._source_id}:call:{self._call_sequence}',
                                'parent_call_id': parent_call_id,
                                'parent_relation': parent_relation, 'code': code}
        call = self._calls.get(key)
        if call is None or call['code'] is not code:
            self._discard_call(key)
            # Installation after a frame starts must not fabricate its start.
            self._unknown += 1
            return
        self._sequence += 1
        record = {'sequence': self._sequence, 'pid': self._pid,
                  'source_id': self._source_id,
                  'event_id': f'{self._source_id}:event:{self._sequence}',
                  'call_id': call['call_id'], 'parent_call_id': call['parent_call_id'],
                  'parent_relation': call['parent_relation'],
                  'thread_id': threading.get_ident(), 'event': event,
                  'node_id': registration['node_id'], 'name_zh': registration['name_zh'],
                  'code_revision': registration['code_revision'],
                  'code_revision_algorithm': CODE_REVISION_ALGORITHM, 'offset': offset}
        instruction = registration['instructions'].get(offset)
        if instruction:
            record['opcode'] = instruction.opname
            record['line'] = instruction.positions.lineno
            record['end_line'] = instruction.positions.end_lineno
            record['column'] = instruction.positions.col_offset
            record['end_column'] = instruction.positions.end_col_offset
        if event in ('BRANCH', 'JUMP'):
            record['destination'] = args[0]
            if instruction:
                record['jump_taken'] = args[0] == instruction.argval
        # Return/yield values and exceptions are deliberately not inspected.
        if event in ('PY_RETURN', 'PY_UNWIND'):
            self._discard_call(key)
        if len(self._records) < self.capacity:
            self._records.append(record)
        else:
            self._dropped += 1

    def __enter__(self):
        if self._used or self._running:
            raise RuntimeError('monitor instances are single-use')
        if sys.version_info[:2] != (3, 12) or not hasattr(sys, 'monitoring'):
            raise RuntimeError('native execution monitoring is validated only on CPython 3.12')
        monitoring = sys.monitoring
        try:
            monitoring.use_tool_id(self.tool_id, 'yingji.execution.b2a')
        except ValueError as exc:
            raise RuntimeError('monitoring slot already owned; existing owner preserved') from exc
        try:
            global_mask = local_mask = 0
            for name in EVENT_NAMES:
                callback = self._callback(name)
                self._callbacks[name] = callback
                flag = getattr(monitoring.events, name)
                monitoring.register_callback(self.tool_id, flag, callback)
                if name in GLOBAL_EVENTS:
                    global_mask |= flag
                else:
                    local_mask |= flag
            self._running = self._used = True
            for registration in self._codes.values():
                monitoring.set_local_events(self.tool_id, registration['code'], local_mask)
            monitoring.set_events(self.tool_id, global_mask)
        except BaseException:
            self.close()
            raise
        return self

    def close(self):
        if not self._callbacks:
            return
        sys.monitoring.set_events(self.tool_id, 0)
        for registration in self._codes.values():
            sys.monitoring.set_local_events(self.tool_id, registration['code'], 0)
        for name in self._callbacks:
            sys.monitoring.register_callback(self.tool_id, getattr(sys.monitoring.events, name), None)
        sys.monitoring.free_tool_id(self.tool_id)
        self._callbacks.clear()
        self._running = False

    def __exit__(self, *exc):
        self.close()

    def events(self):
        with self._lock:
            return [dict(event) for event in self._records]

    def health(self):
        with self._lock:
            return {'recorded_events': len(self._records), 'dropped_events': self._dropped,
                    'callback_errors': self._errors, 'unknown_events': self._unknown,
                    'active_calls': len(self._calls), 'running': self._running,
                    'complete': not (self._dropped or self._errors or self._unknown or self._calls)}
