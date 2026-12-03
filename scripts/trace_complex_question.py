"""Capture real HTTP → Agent → SQL/RAG execution. No scripted model/tool replies.

Default offline uses packaged SQLite and BM25, memory auth/audit and disabled ops
persistence. Online uses configured business/model backends but still ephemeral
local HTTP auth. Run in a fresh process; hooks intentionally trace all app workers.
"""
from __future__ import annotations

# yingji-observe: bootstrap-begin
try:
    from ._observe_entry import install as _yingji_observe_install
except ImportError:
    from _observe_entry import install as _yingji_observe_install
_yingji_observe_install()
del _yingji_observe_install
# yingji-observe: bootstrap-end
from contextlib import nullcontext
import uuid
import argparse
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import threading
import urllib.request

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.observability.runtime import traced

QUESTION='统计江都区2026年9月的特殊作业数量并按作业类型分组；针对这些特殊作业的审批和安全措施有什么法规要求？另外统计江都区未整改隐患数量并按隐患等级分组；针对这些隐患的排查治理和整改有什么法规要求？'


def configure_environment(mode, output=None):
    """Only the explicitly selected offline diagnostic enables rule fixtures."""
    if output is not None:
        os.environ.setdefault("SESSION_STORAGE_BACKEND", "sqlite")
        os.environ.setdefault("SESSION_DB_PATH",str(Path(output)/"sessions.sqlite3"))
    if mode == 'offline':
        os.environ['AI_YINGJI_OFFLINE'] = '1'
        os.environ['AI_YINGJI_RULE_TEST_MODE'] = '1'
        os.environ['SQL_EXECUTOR'] = 'local_mirror'
        os.environ['RAG_VECTOR_ENABLED'] = '0'


def configure_domain(service, mode):
    if mode == 'offline':
        from app.agent.state import RAG_CAPABILITY
        service.agent.registry.get(RAG_CAPABILITY).service.vector_enabled = False
        service.agent.registry.get(RAG_CAPABILITY).service._milvus_error = (
            '离线诊断明确禁用向量后端；执行真实本地BM25')


@traced('scripts.trace_complex_question.main', '复杂问题诊断入口')
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode',choices=['offline','online'],default='offline')
    p.add_argument('--question',default=QUESTION)
    p.add_argument('--function-hooks',action='store_true',help='额外开启旧版函数剖析；默认使用显式架构埋点')
    p.add_argument('--output',type=Path,default=ROOT/'artifacts/chinese-trace')
    args=p.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    node_file=args.output/'nodes.jsonl'
    os.environ['YINGJI_TRACE_FILE']=str(node_file.resolve())
    os.environ['YINGJI_TRACE_ENABLED']='1'
    request_trace_id=uuid.uuid4().hex
    configure_environment(args.mode,args.output)
    from http.server import ThreadingHTTPServer
    from app.diagnostics.node_hooks import NodeHooks, SECRET
    from app.diagnostics.viewer import write_viewer
    from app.api import APIHandler, PUBLIC_PATHS
    from app.auth import APIKeyManager, Role
    from app.audit import AuditLog
    from app.ops_store import OpsStore
    from app.infra.settings import get_settings
    from app.agent.factory import build_service
    from app.agent.service import AgentService
    from app.request_gateway import RequestGateway, default_limiter

    # Existing memory auth backend and real disabled-ops degradation. No faked results.
    key_manager=APIKeyManager()
    key_id,secret=key_manager.generate_key('trace-demo',Role.USER,'中文节点诊断临时凭证')
    disabled_ops=OpsStore(replace(get_settings(),ops_mysql_host='',ops_mysql_database='',ops_mysql_user=''))
    audit=AuditLog(disabled_ops)
    gateway=RequestGateway(lambda:key_manager,lambda:audit,default_limiter(),PUBLIC_PATHS)
    events=[]
    class DiagnosticHandler(APIHandler):
        @classmethod
        def gateway(cls): return gateway
    with (NodeHooks(ROOT/'app') if args.function_hooks else nullcontext()) as hooks:
        if hooks: hooks._secrets.append(secret)
        DiagnosticHandler.service=build_service(trace_sink=lambda event:events.append(dict(event)))
        configure_domain(DiagnosticHandler.service, args.mode)
        server=ThreadingHTTPServer(('127.0.0.1',0),DiagnosticHandler)
        from app.observability.integration import thread_with_context
        thread=thread_with_context(target=server.serve_forever,name='诊断HTTP服务',daemon=True);thread.start()
        try:
            req=urllib.request.Request(f'http://127.0.0.1:{server.server_port}/v1/agent/run',
                data=json.dumps({'question':args.question,'session_id':'diagnostic-'+request_trace_id,'trace_id':request_trace_id},ensure_ascii=False).encode(),
                headers={'X-Trace-Id':request_trace_id,'Content-Type':'application/json','Authorization':f'Bearer {key_id}:{secret}'})
            with urllib.request.urlopen(req,timeout=120) as response: result=json.load(response)
        finally:
            server.shutdown();server.server_close();thread.join(timeout=5)
    prefixes={'agent':'智能体控制','intent':'问题理解','frontdoor':'前置路由','routing':'任务规划','skill':'技能执行',
              'sql':'业务查询','mcp':'历史法规工具','rag':'法规检索','llm':'模型调用','compose':'答案整合',
              'answer':'回答输出','reference':'业务规则'}
    actions={'started':'开始','completed':'完成','selected':'选择','received':'接收','called':'调用',
             'fallback':'降级','executed':'执行','decision':'决策','rejected':'拒绝','text':'正文',
             'skipped':'跳过','missing':'缺失','cancelled':'取消','rerank':'重排','follow_up':'追问改写'}
    for e in events:e['node_zh']=prefixes.get(e['event'].split('.')[0],'运行事件')+' · '+actions.get(e['event'].split('.')[-1],'状态记录')
    from app.observability.export import export_events
    from app.observability.runtime import health
    node_events=[json.loads(line) for line in node_file.read_text().splitlines() if line.strip()]
    node_events=[e for e in node_events if e['trace_id']==request_trace_id]
    node_export=export_events(node_events)
    node_export['hook_errors']=health()['write_errors']+health()['snapshot_errors']
    secrets=[secret]+[v for k,v in os.environ.items() if SECRET.search(k) and v]
    def redact(x):
        if isinstance(x,str):
            for s in secrets:x=x.replace(s,'[已脱敏]')
            return x
        if isinstance(x,dict):return {k:('[已脱敏]' if SECRET.search(k) else redact(v)) for k,v in x.items()}
        if isinstance(x,(list,tuple)):return [redact(v) for v in x]
        return x
    data=redact({'question':args.question,'mode':args.mode,'environment':
        '真实本机HTTP、认证、限流、Agent与内部法规领域调用。临时内存Key与内存审计；Trace写入本地文件，未写运维MySQL。'+
        ('业务查询读取交付包SQLite镜像；模型关闭，真实规则规划/填槽；向量后端显式禁用，真实BM25/MMR检索与模板回答。没有预录或模拟答案。' if args.mode=='offline' else '业务库与模型使用现有项目配置；实际成功/降级以Trace为准。'),
        'trace_kind':'explicit_spans','hooks':node_export,'node_events':node_events,'events':events,'result':result,'audit':audit.query()})
    args.output.mkdir(parents=True,exist_ok=True)
    if hooks: data['function_profile']=redact(hooks.export())
    (args.output/'trace.json').write_text(json.dumps(data,ensure_ascii=False,indent=2,default=str))
    write_viewer(data,args.output/'trace.html')
    (args.output/'问题与运行说明.md').write_text('# 中文复杂问题实际轨迹\n\n'+args.question+'\n\n'+data['environment']+'\n\n'+data['hooks']['scope']+'\n\n运行：`python3 scripts/trace_complex_question.py --mode offline`；有正确项目配置后可用 `--mode online`。\n\nTrace采集本身有开销，不能作为线上性能基准；输入输出为脱敏限长摘要，业务事件与最终结果独立完整保存。\n')
    print(json.dumps({'status':result.get('status'),'tasks':len(result.get('results',[])),'calls':len(node_export['spans']),
                      'dropped':node_export['dropped_calls'],'hook_errors':node_export['hook_errors'],'html':str(args.output/'trace.html')},ensure_ascii=False))

if __name__=='__main__':main()
