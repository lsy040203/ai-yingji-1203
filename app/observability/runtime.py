"""Local structured spans with context-safe thread/async/transport propagation.

Enabled by default; YINGJI_TRACE_ENABLED=0 disables collection. JSONL goes to
YINGJI_TRACE_FILE or artifacts/node-traces/<pid>.jsonl. Never uses model keys,
network exporters or business Trace.emit. Output values are shape summaries.
"""
from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, fields, is_dataclass
from functools import wraps
from collections import OrderedDict
import inspect
import json
import os
from pathlib import Path
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as LogWaitTimeout
_LOG_WRITERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="node-log")
_LOG_SLOTS = threading.BoundedSemaphore(4)

ROOT=Path(__file__).resolve().parents[2]
SECRET=re.compile(r'api.?key|secret|password|authorization|credential|access.?token|refresh.?token',re.I)
HEX32=re.compile(r'^[0-9a-f]{32}$');HEX16=re.compile(r'^[0-9a-f]{16}$')
@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str | None = None
_context=ContextVar('yingji_node_context',default=None)
_collector=ContextVar('yingji_node_collector',default=None)
_lock=threading.RLock()
_stats={'written':0,'write_errors':0,'snapshot_errors':0}
REGISTRY={}
_failure_reporter=ContextVar('node_failure_reporter',default=None)
_reporting_failure=ContextVar('reporting_node_failure',default=False)
_trace_failures=OrderedDict()
_failure_lock=threading.Lock()

@contextmanager
def observe_failures(callback):
    marker=_failure_reporter.set(callback)
    try: yield
    finally: _failure_reporter.reset(marker)

def trace_health(trace_id):
    with _failure_lock:
        return dict(_trace_failures.get(trace_id) or {'write_errors':0,'pending_events':0,'status':'no_recorded_errors'})

def _report_failure(record,reason):
    pending='pending' in reason
    with _failure_lock:
        info=_trace_failures.setdefault(record.get('trace_id'),{'write_errors':0,'pending_events':0,'status':'incomplete'})
        info['pending_events' if pending else 'write_errors']+=1
        while len(_trace_failures)>100000: _trace_failures.popitem(last=False)
    callback=_failure_reporter.get()
    if callback and not _reporting_failure.get():
        marker=_reporting_failure.set(True)
        try: callback('backend_spans: '+reason)
        except Exception: pass
        finally: _reporting_failure.reset(marker)



def enabled():return os.getenv('YINGJI_TRACE_ENABLED','1').lower() not in {'0','false','off','no'}
def current_context():return _context.get()
def health():
    with _lock:return dict(_stats)
def _valid(value,pattern):return isinstance(value,str) and bool(pattern.fullmatch(value)) and int(value,16)!=0

def _clean(text):
    for k,v in os.environ.items():
        if SECRET.search(k) and v:text=text.replace(v,'[已脱敏]')
    return re.sub(r'Bearer\s+[^\s,]+','Bearer [已脱敏]',text,flags=re.I)[:1000]

def snapshot(value,depth=0):
    if value is None or isinstance(value,(bool,int,float)):return value
    if isinstance(value,str):return _clean(value)+('…[已截断]' if len(value)>1000 else '')
    if depth>=3:return {'类型':type(value).__name__,'摘要':'层级已截断'}
    if isinstance(value,dict):
        result={str(k):('[已脱敏]' if SECRET.search(str(k)) else snapshot(v,depth+1)) for k,v in list(value.items())[:16]}
        if len(value)>16:result['省略字段数']=len(value)-16
        return result
    if isinstance(value,(list,tuple,set,frozenset)):
        # Positional lists can contain generated credentials; do not dump contents.
        return {'类型':type(value).__name__,'项数':len(value)}
    if is_dataclass(value) and not isinstance(value,type):
        return snapshot({f.name:getattr(value,f.name) for f in fields(value) if f.name not in {'events','trace'}},depth+1)
    return {'类型':type(value).__name__}

def output_summary(value):
    result={'类型':type(value).__name__}
    if isinstance(value,(str,list,tuple,dict,set)):result['长度']=len(value)
    if isinstance(value,dict):
        result['字段']=list(value)[:20]
        for key in ('status','backend','generate_backend','retrieval_mode','row_count','run_id','trace_id','task_count'):
            if key in value:result[key]=snapshot(value[key])
        for key in ('rows','evidence','tasks'):
            if isinstance(value.get(key),list):result[key+'_count']=len(value[key])
    elif is_dataclass(value) and not isinstance(value,type):
        for key in ('status','backend','capability'):
            if hasattr(value,key):result[key]=snapshot(getattr(value,key))
    return result


def _emit(record):
    record={**record,'timestamp_ns':time.time_ns(),'pid':os.getpid(),
            'thread_id':threading.get_ident(),'thread_name':threading.current_thread().name}
    collector=_collector.get()
    if collector is not None: collector.append(record)
    def incomplete(reason):
        _stats['write_errors'] += 1
        _report_failure(record,reason)
        if collector is not None:
            collector.append({**record, 'event':'trace.collection.error', 'reason':reason, 'dropped_events':1})
    if not _LOG_SLOTS.acquire(blocking=False):
        incomplete('node log writer capacity exhausted')
        return
    ctx=copy_context()
    def work():
        try: ctx.run(_write_record, record)
        finally: _LOG_SLOTS.release()
    try:
        future=_LOG_WRITERS.submit(work)
    except Exception as exc:
        _LOG_SLOTS.release()
        incomplete(type(exc).__name__)
        return
    try:
        future.result(timeout=max(.001,min(.1,float(os.getenv('YINGJI_TRACE_WRITE_TIMEOUT_MS','20'))/1000)))
    except LogWaitTimeout:
        incomplete('node log write pending beyond wait budget; worker not terminated')
    except Exception as exc:
        incomplete(type(exc).__name__)


def _write_record(record):
    """Best effort; visible error counters, never stderr (stdio MCP must stay clean)."""
    try:
        collector=_collector.get()
        path=Path(os.getenv('YINGJI_TRACE_FILE') or ROOT/'artifacts'/'node-traces'/f'{os.getpid()}.jsonl')
        raw=(json.dumps(record,ensure_ascii=False,default=lambda x:{'类型':type(x).__name__})+'\n').encode()
        with _lock:
            path.parent.mkdir(parents=True,exist_ok=True)
            cap = int(os.getenv('YINGJI_TRACE_MAX_BYTES', str(1024**3)))
            retention = float(os.getenv('YINGJI_TRACE_RETENTION_DAYS', '30')) * 86400
            files = list(path.parent.glob('*.jsonl'))
            for old in files:
                if old == path or time.time() - old.stat().st_mtime < retention:
                    continue
                # A running process may still append to its own file.
                if old.stem.isdigit():
                    try: os.kill(int(old.stem), 0)
                    except ProcessLookupError: pass
                    except PermissionError: continue
                    else: continue
                old.unlink()
                if collector is not None:
                    collector.append({**record, 'event':'trace.retention.cleaned', 'removed_file':old.name})
            if sum(f.stat().st_size for f in path.parent.glob('*.jsonl')) + len(raw) > cap:
                raise OSError('trace capacity exceeded')
            fd=os.open(path,os.O_APPEND|os.O_CREAT|os.O_WRONLY,0o600)
            try:
                if os.write(fd,raw)!=len(raw):raise OSError('short trace write')
            finally:os.close(fd)
            _stats['written']+=1
    except Exception as exc:
        _report_failure(record,type(exc).__name__)
        with _lock:
            _stats['write_errors']+=1
            if _collector.get() is not None:
                _collector.get().append({**record, 'event':'trace.collection.error', 'reason':type(exc).__name__, 'dropped_events':1})


@contextmanager
def capture_events():
    events=[];token=_collector.set(events)
    try:yield events
    finally:_collector.reset(token)

@contextmanager
def request_context(trace_id=None,parent_span_id=None):
    trace_id=trace_id if _valid(trace_id,HEX32) else uuid.uuid4().hex
    parent_span_id=parent_span_id if _valid(parent_span_id,HEX16) else None
    from app.observability.integration import execution_scope
    with execution_scope(trace_id=trace_id, new_root=True):
        token=_context.set(TraceContext(trace_id,parent_span_id))
        try:yield _context.get()
        finally:_context.reset(token)


def propagation_headers():
    c=current_context()
    if c is None:return {}
    headers={'X-Trace-Id':c.trace_id}
    if c.span_id:
        headers['X-Parent-Span-Id']=c.span_id
        headers['traceparent']=f'00-{c.trace_id}-{c.span_id}-01'
    return headers


def context_from_headers(headers):
    values={str(k).lower():v for k,v in headers.items()} if hasattr(headers,'items') else {}
    trace_id=values.get('x-trace-id');parent=values.get('x-parent-span-id')
    parts=str(values.get('traceparent') or '').split('-')
    if len(parts)==4 and parts[0]=='00' and _valid(parts[1],HEX32) and _valid(parts[2],HEX16):trace_id,parent=parts[1:3]
    return request_context(trace_id,parent)


class Span:
    def __init__(self,node_id,node_zh,attributes=None):
        c=current_context()
        self.context=TraceContext(c.trace_id if c else uuid.uuid4().hex,uuid.uuid4().hex[:16])
        self.base={'trace_id':self.context.trace_id,'span_id':self.context.span_id,
                   'parent_span_id':c.span_id if c else None,'node_id':node_id,'node_zh':node_zh}
        self.started=time.perf_counter_ns();self.output=None
        self.on=enabled()
        if self.on:_emit({**self.base,'event':'node.started','status':'执行中','input':attributes or {}})
    def finish(self,exc=None):
        if not self.on:return
        status='已完成' if exc is None else ('已取消' if type(exc).__name__ in {'CancelledError','CancellationRequested','GeneratorExit','KeyboardInterrupt'} else '失败')
        if isinstance(exc,SystemExit) and exc.code in (None,0):status='已完成'
        business_status = self.output.get('status') if isinstance(self.output, dict) else None
        if exc is None and business_status in {'failed','partial','cancelled','budget_exceeded'}:
            status = {'failed':'业务失败','partial':'部分完成','cancelled':'已取消','budget_exceeded':'预算耗尽'}[business_status]
        record={**self.base,'event':'node.finished','status':status, 'boundary_completed': exc is None, 'business_status': business_status,
                'duration_ms':round((time.perf_counter_ns()-self.started)/1e6,3),'output':self.output}
        if exc is not None:record['error']={'type':type(exc).__name__,'message':_clean(str(exc))}
        _emit(record)

@contextmanager
def span(node_id,node_zh,attributes=None):
    s=Span(node_id,node_zh,attributes);token=_context.set(s.context)
    try:yield s
    except BaseException as exc:
        s.finish(exc);raise
    else:s.finish()
    finally:_context.reset(token)


def traced(node_id,node_zh):
    def decorate(fn):
        try:signature=inspect.signature(fn,eval_str=True)
        except (NameError,TypeError):signature=inspect.signature(fn)
        REGISTRY[node_id]={'node_id':node_id,'node_zh':node_zh,'file':inspect.getsourcefile(fn),'function':fn.__qualname__}
        def inputs(args,kwargs):
            try:return snapshot({k:v for k,v in signature.bind_partial(*args,**kwargs).arguments.items() if k not in {'self','cls'}})
            except Exception:
                with _lock:_stats['snapshot_errors']+=1
                return {'摘要':'输入采集失败'}
        if inspect.isasyncgenfunction(fn) or inspect.isgeneratorfunction(fn):
            # Lifetime instrumentation must not leak context while yielding to a caller.
            if inspect.isasyncgenfunction(fn):
                @wraps(fn)
                async def wrapper(*args,**kwargs):
                    gen=fn(*args,**kwargs);s=Span(node_id,node_zh,inputs(args,kwargs));exc=None;sent=None;thrown=None
                    try:
                        while True:
                            token=_context.set(s.context)
                            try:
                                value=await gen.athrow(thrown) if thrown is not None else await gen.asend(sent)
                                thrown=None
                            except StopAsyncIteration:break
                            finally:_context.reset(token)
                            try:sent=yield value
                            except GeneratorExit:raise
                            except BaseException as e:thrown=e
                    except BaseException as e:exc=e;raise
                    finally:
                        token=_context.set(s.context)
                        try:await gen.aclose()
                        except BaseException as e:exc=e;raise
                        finally:_context.reset(token);s.finish(exc)
            else:
                @wraps(fn)
                def wrapper(*args,**kwargs):
                    gen=fn(*args,**kwargs);s=Span(node_id,node_zh,inputs(args,kwargs));exc=None;sent=None;thrown=None
                    try:
                        while True:
                            token=_context.set(s.context)
                            try:
                                value=gen.throw(thrown) if thrown is not None else gen.send(sent)
                                thrown=None
                            except StopIteration as done:s.output=output_summary(done.value);return done.value
                            finally:_context.reset(token)
                            try:sent=yield value
                            except GeneratorExit:raise
                            except BaseException as e:thrown=e
                    except BaseException as e:exc=e;raise
                    finally:
                        token=_context.set(s.context)
                        try:gen.close()
                        except BaseException as e:exc=e;raise
                        finally:_context.reset(token);s.finish(exc)
        elif inspect.iscoroutinefunction(fn):
            @wraps(fn)
            async def wrapper(*args,**kwargs):
                if not enabled():return await fn(*args,**kwargs)
                with span(node_id,node_zh,inputs(args,kwargs)) as s:
                    result=await fn(*args,**kwargs);s.output=output_summary(result);return result
        else:
            @wraps(fn)
            def wrapper(*args,**kwargs):
                if not enabled():return fn(*args,**kwargs)
                with span(node_id,node_zh,inputs(args,kwargs)) as s:
                    result=fn(*args,**kwargs);s.output=output_summary(result);return result
        wrapper.__signature__=signature
        # FastMCP resolves annotations on the wrapper, so evaluate original globals.
        try:wrapper.__annotations__=inspect.get_annotations(fn,eval_str=True)
        except (NameError,TypeError):pass
        wrapper.__trace_node__=REGISTRY[node_id]
        return wrapper
    return decorate


def submit_with_context(executor,fn,*args,**kwargs):
    from app.observability.integration import submit_with_context as submit
    return submit(executor,fn,*args,**kwargs)


def http_context(fn):
    @wraps(fn)
    def wrapper(self,*args,**kwargs):
        # External trace headers are correlation hints, never internal ownership IDs.
        with request_context():
            return fn(self,*args,**kwargs)
    return wrapper
