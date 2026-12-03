"""Opt-in diagnostic hooks. Run in a fresh, dedicated process, never per HTTP request.

All named Python functions under root are observed, including future worker threads.
Only same-thread stack ancestry is asserted; cross-thread roots share capture_id.
No business methods are patched. Exceptions caught in a frame are reported separately.
"""
from __future__ import annotations
import ast
import dataclasses
import dis
import inspect
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid

MODULES = {
'api':'接口接入','request_gateway':'请求网关','auth':'身份认证','rate_limiter':'请求限流',
'audit':'请求审计','ops_store':'运维数据库','trace_repository':'轨迹存储','feedback_store':'用户反馈',
'ops_report':'运维统计','eval':'评测执行','eval_metrics':'评测指标','config':'环境配置','cli':'命令行入口',
'agent.service':'会话与运行管理','agent.factory':'智能体装配','agent.loop':'智能体主循环',
'agent.state':'运行状态','agent.frontdoor':'前置理解','agent.decider':'执行决策','agent.binder':'依赖绑定',
'agent.composer':'答案整合','agent.control':'预算与取消','agent.trace':'业务事件','agent.trace_sink':'轨迹持久化',
'capabilities.base':'能力注册','capabilities.sql_metrics':'业务查询能力','capabilities.qa_rag':'法规问答能力',
'skills.understanding_routing':'理解与规划','skills.routing':'复杂任务规划','skills.intent':'旧版意图识别',
'skills.follow_up':'追问上下文','skills.references':'业务规则快照','skills.base':'模型与规则回退',
'skills.metrics.skill':'业务指标执行','skills.metrics.catalog':'指标目录','skills.metrics.slots':'槽位解析',
'skills.metrics.timeparse':'日期解析','skills.metrics.builder':'安全查询生成','skills.metrics.executor':'数据库执行',
'rag.service':'法规检索与回答','rag.store':'向量数据库','rag.bm25':'关键词检索','rag.rerank':'证据重排',
'rag.chunker':'法规切块',
'infra.gateway':'模型网关','infra.llm':'模型底层客户端','infra.settings':'运行配置'}
ACTIONS={'__init__':'初始化','run':'执行','execute':'执行查询','invoke':'调用能力','classify':'识别问题',
'plan':'规划任务','rule':'规则推断','direct_plan':'生成直达任务','clarify_plan':'生成澄清任务',
'_understand_and_plan':'理解与规划','_plan':'生成任务计划','_loop':'调度循环','_act':'执行任务',
'_conclude':'判断运行结果','_finish':'完成运行','_phase':'切换阶段','_effective_question':'获取有效问题',
'decide':'选择下一步','refresh':'刷新依赖状态','bind':'绑定上游结果','_sql_facts':'提取业务事实',
'compose':'整合回答','draft':'生成模板答案','check':'校验结果','clarification':'生成澄清回答',
'snapshot':'固定规则快照','stage':'读取阶段规则','yaml':'读取规则内容','meta':'读取版本信息',
'build_sql':'生成安全查询','label_rows':'转换中文结果','normalize':'规范化槽位','parse_time':'解析时间',
'default_executor':'选择数据库后端','_translate':'转换镜像查询','_assert_read_only':'校验只读查询',
'_spec':'生成查询规格','_apply_term_filters':'应用业务口径','_follow_up_hints':'生成追问提示',
'query':'检索并回答','search':'召回证据','answer':'生成法规回答','_hybrid':'混合召回',
'_bm25_only':'关键词降级召回','_mmr':'筛选多样性证据','_rerank':'证据重排','_evidence':'构建引用',
'_load':'加载知识库','_milvus':'连接向量库','_load_business_terms':'读取业务词表',
'_apply_tenant_scope':'过滤法规可见范围','_evidence_sufficient':'检查证据充分性',
'rare_topics_missing_from_evidence':'检查稀有主题覆盖','uncovered_topics':'检查主题缺失',
'chat':'调用对话模型','chat_json':'调用结构化模型','embed':'生成向量','available':'检查模型可用性',
'call':'调用法规工具','query_qa':'法规问答工具','_target':'选择工具传输','_ensure':'建立工具会话',
'_run':'启动工具事件循环','hold':'保持工具会话','get_service':'获取法规服务',
'get_gateway':'获取模型网关','get_settings':'读取运行配置','build_agent':'装配智能体',
'emit':'记录业务事件','to_list':'导出业务事件','record':'记录会话结果','register':'登记运行',
'complete':'保存运行结果','last_turn':'读取上一轮','pending':'读取待澄清上下文',
'summarize_turn':'生成会话摘要','run_step':'执行受控步骤','clamp':'计算剩余预算',
'encode_query':'编码检索问题','tokenize':'中文分词','load':'加载索引','_score':'计算相关性',
'get':'查找能力或状态','names':'列出能力','_from_specs':'构建任务列表','_split':'拆解问题子句',
'model_or_rule':'模型优先与规则回退','fallback':'前置识别降级','to_intent_result':'转换意图结果',
'resolve':'补全前置路由','_draft_only':'仅返回模板','_summary':'提取观察摘要'}
ACTIONS.update({
'_render_sql':'渲染业务查询结果','task_defaults':'读取任务预算','cancelled':'检查取消状态','throw_if_cancelled':'执行取消检查',
'elapsed':'计算已耗时','expired':'检查预算到期','remaining':'计算剩余时间','load_agent_config':'加载智能体配置',
'undecided':'检查是否未判定','_clarifications':'读取澄清话术','_rules':'读取前置规则','_response':'构建最终响应',
'_regulation_topics':'提取法规主题','task':'查找上游任务','dependencies':'导出任务依赖','new_id':'生成运行标识',
'_dispatch':'分发接口请求','_do_POST':'处理提交请求','_handle':'处理请求','_json':'返回接口结果','_run_agent':'发起问答运行',
'do_POST':'接收提交请求','log_message':'记录访问日志','svc':'获取应用服务','to_dict':'导出结构化结果',
'is_expired':'检查凭证过期','is_valid':'检查凭证有效性','verify_secret':'核验凭证密文','authenticate':'验证调用身份',
'data_scope':'生成业务数据范围','has_permission':'核验接口权限','tenant_scope':'生成法规可见范围','extract_api_key':'解析认证头',
'load_dotenv':'加载环境文件','_env':'解析环境变量','_weights':'计算检索权重','query_weights':'计算问题词权重',
'enabled':'检查重排开关','reason':'说明不可用原因','_chunk_scope':'读取证据可见范围','_excerpt':'摘录法规原文',
'_similarity':'计算证据相似度','reference_warnings':'读取规则缺失告警','rerank_status':'读取重排状态',
'topic_coverage':'计算主题覆盖率','_iter_strings':'提取业务词条','get_remaining':'计算剩余请求额度',
'get_reset_time':'计算限流恢复时间','is_allowed':'判断请求额度','__repr__':'格式化规则说明','__post_init__':'初始化请求元信息',
'_check_rate_limit':'执行双层限流','admit':'执行请求准入','audit_status':'转换审计状态','endpoint_key':'归一化接口路径',
'permission_for':'读取接口权限要求','hits':'匹配业务关键词','intent_rules':'读取意图词表','previous_turn':'读取追问摘要',
'_filter_clause':'生成过滤条件','ensure_no_forbidden':'拦截禁止字段','forbidden_hits':'检查禁止字段',
'metric_expressions':'提取指标表达式','label_of':'转换码值名称','lookup':'查询业务码表','scan':'识别业务实体',
'code_table_for_slot':'查找槽位码表','slot_label':'读取槽位名称','terms':'读取化学品词表','_county_terms':'读取行政区划词',
'rows':'读取企业目录','scan_partial':'匹配企业简称','_resolve_scope':'解析权限范围','rule_fill':'规则填充指标槽位',
'scan_filters':'识别查询条件','_add_months':'计算月份偏移','normalize_time_range':'规范化时间范围',
'parse_time_range':'解析查询时间','out':'构建时间区间','_current_stamp':'计算规则文件版本戳',
'__getitem__':'读取规则分组','_load_skill':'加载技能规则材料','reference_path':'定位业务规则文件'})
ENTITIES={'LocalMirrorExecutor':'本地镜像','MySQLExecutor':'生产数据库','EnterpriseDirectory':'企业目录',
'ChemicalDirectory':'化学品目录','RuntimeStore':'持久会话与运行','MemoryAPIKeyStore':'内存凭证库',
'APIKeyManager':'密钥管理','Deadline':'时间预算','CancellationToken':'取消令牌','Observation':'执行观察',
'Task':'子任务','RoutePlan':'任务计划','IntentResult':'意图结果','CodeTable':'业务码表'}

SECRET = re.compile(r'api.?key|secret|password|authorization|credential|access.?token|refresh.?token', re.I)


def safe_snapshot(value, depth=0, _secrets=None):
    """Bounded JSON snapshots; no object repr or arbitrary property access."""
    secrets = _secrets if _secrets is not None else [v for k,v in os.environ.items() if SECRET.search(k) and len(v)>7]
    if isinstance(value,str):
        for secret in secrets: value=value.replace(secret,'[已脱敏]')
        value=re.sub(r'Bearer\s+\S+', 'Bearer [已脱敏]', value, flags=re.I)
        return value[:1200]+('…[已截断]' if len(value)>1200 else '')
    if value is None or isinstance(value,(int,float,bool)): return value
    if depth>=3: return {'类型':type(value).__name__,'摘要':'层级已截断'}
    if isinstance(value,dict):
        result={str(k):('[已脱敏]' if SECRET.search(str(k)) else safe_snapshot(v,depth+1,secrets)) for k,v in list(value.items())[:12]}
        if len(value)>12: result['省略字段数']=len(value)-12
        return result
    if isinstance(value,(list,tuple,set,frozenset)):
        values=list(value); result=[safe_snapshot(v,depth+1,secrets) for v in values[:12]]
        return result+([{'省略项数':len(values)-12}] if len(values)>12 else [])
    if dataclasses.is_dataclass(value) and not isinstance(value,type):
        return safe_snapshot({f.name:getattr(value,f.name) for f in dataclasses.fields(value) if f.name not in ('events','trace')},depth,secrets)
    return {'类型':type(value).__name__}


def node_label(relative, symbol):
    mod=relative.removesuffix('.py').replace('/','.')
    area=MODULES.get(mod, '项目模块')
    method=symbol.split('.')[-1]
    entity=ENTITIES.get(symbol.split('.')[0])
    return area+(' / '+entity if entity else '')+' · '+ACTIONS.get(method,'辅助处理')


class NodeHooks:
    def __init__(self, root, max_spans=100000):
        self.root=Path(root).resolve(); self.max_spans=max_spans
        self.capture_id='capture_'+uuid.uuid4().hex[:12]
        self.spans=[]; self.frames={}; self.dropped_calls=0; self.errors=0
        self.active=False; self.lock=threading.RLock(); self.started=time.perf_counter()
        self._files={}; self._secrets=[v for k,v in os.environ.items() if SECRET.search(k) and len(v)>7]

    def __enter__(self):
        self.previous=sys.gettrace(); self.previous_thread=threading.gettrace()
        if self.previous or self.previous_thread: raise RuntimeError('已有调试器或Trace hooks；请使用独立进程')
        self.started=time.perf_counter(); self.active=True
        threading.settrace(self._trace); sys.settrace(self._trace)
        return self

    def __exit__(self,*args):
        self.active=False; sys.settrace(self.previous); threading.settrace(self.previous_thread)
        self.ended=time.perf_counter()
        for span in self.spans:
            if span['status'] in ('执行中','挂起'):
                span['status']='采集结束时未返回'; span['duration_ms']=round((self.ended-self.started)*1000-span['start_ms'],3)
        self.frames.clear()

    def _relative(self, filename):
        if filename not in self._files:
            try:
                rel=Path(filename).resolve().relative_to(self.root).as_posix()
                self._files[filename]=None if rel.startswith('diagnostics/') else rel
            except (ValueError,OSError): self._files[filename]=None
        return self._files[filename]

    def _trace(self,frame,event,arg):
        if not self.active: return None
        try:
            return self._observe(frame,event,arg)
        except Exception:
            self.errors+=1
            return None  # hooks never change business outcome

    def _observe(self,frame,event,arg):
        key=id(frame)
        if event=='call':
            if key in self.frames:
                self.frames[key]['status']='执行中'
                self.frames[key]['resumes']=self.frames[key].get('resumes',0)+1
                return self._trace
            rel=self._relative(frame.f_code.co_filename)
            if rel is None or frame.f_code.co_name.startswith('<'): return None
            with self.lock:
                if len(self.spans)>=self.max_spans: self.dropped_calls+=1; return None
                parent=frame.f_back
                while parent is not None and id(parent) not in self.frames: parent=parent.f_back
                symbol=frame.f_code.co_qualname.replace('.<locals>.','.')
                arginfo=inspect.getargvalues(frame)
                names=arginfo.args+([arginfo.varargs] if arginfo.varargs else [])+([arginfo.keywords] if arginfo.keywords else [])
                values={n:frame.f_locals.get(n) for n in names if n not in ('self','cls')}
                span={'span_id':len(self.spans)+1,'parent_id':self.frames[id(parent)]['span_id'] if parent else None,
                      'node_id':f'{rel}:{symbol}:{frame.f_code.co_firstlineno}','node_zh':node_label(rel,symbol),
                      'file':rel,'line':frame.f_code.co_firstlineno,'symbol':symbol,
                      'thread_id':threading.get_ident(),'thread_name':threading.current_thread().name,
                      'start_ms':round((time.perf_counter()-self.started)*1000,3),'duration_ms':None,
                      'status':'执行中','input':safe_snapshot(values,_secrets=self._secrets),'exceptions':[]}
                self.spans.append(span); self.frames[key]=span
            frame.f_trace_lines=False
        elif key in self.frames:
            span=self.frames[key]
            if event=='exception':
                kind,exc,_=arg
                if kind not in (StopIteration,GeneratorExit):
                    span['exceptions'].append({'类型':kind.__name__,'信息':safe_snapshot(str(exc),_secrets=self._secrets)})
                    span['_pending_error']=True; frame.f_trace_lines=True
            elif event=='line':
                span['_pending_error']=False; frame.f_trace_lines=False
            elif event=='return':
                if dis.opname[frame.f_code.co_code[frame.f_lasti]] in ('YIELD_VALUE','YIELD_FROM'):
                    span['status']='挂起'
                    return self._trace
                span['status']='异常退出' if span.pop('_pending_error',False) else '已完成'
                span['duration_ms']=round((time.perf_counter()-self.started)*1000-span['start_ms'],3)
                span['output']=safe_snapshot(arg,_secrets=self._secrets)
                self.frames.pop(key,None)
        return self._trace

    def catalog(self):
        nodes=[]
        def visit(body,rel,prefix=''):
            for n in body:
                if isinstance(n,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef)):
                    symbol=prefix+n.name
                    if not isinstance(n,ast.ClassDef):
                        line=min([n.lineno]+[d.lineno for d in n.decorator_list])
                        nodes.append({'node_id':f'{rel}:{symbol}:{line}','node_zh':node_label(rel,symbol),'file':rel,'line':line,'symbol':symbol,'kind':'函数'})
                    visit(n.body,rel,symbol+'.')
        for path in sorted(self.root.rglob('*.py')):
            rel=path.relative_to(self.root).as_posix()
            if rel.startswith('diagnostics/'): continue
            nodes.append({'node_id':rel,'node_zh':MODULES.get(rel.removesuffix('.py').replace('/','.'),'包定义'),'file':rel,'line':1,'symbol':'','kind':'模块'})
            visit(ast.parse(path.read_text()).body,rel)
        hits={}
        for s in self.spans:
            for k in (s['node_id'],s['file']):hits[k]=hits.get(k,0)+1
        for n in nodes:n['calls']=hits.get(n['node_id'],0); n['status']='已执行' if n['calls'] else '本次未执行'
        return nodes

    def export(self):
        return {'capture_id':self.capture_id,'duration_ms':round((getattr(self,'ended',time.perf_counter())-self.started)*1000,3),
                'spans':self.spans,'nodes':self.catalog(),'dropped_calls':self.dropped_calls,'hook_errors':self.errors,
                'scope':'应用目录所有具名Python函数（含协程/生成器，耗时包含挂起等待）；第三方库、数据库内部、离线脚本不插装。跨线程父关系不推断。输入输出为脱敏限长摘要。'}
