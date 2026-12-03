"""Adapt explicit node events to the existing local Chinese trace viewer."""
from collections import Counter
from .catalog import collect


def export_events(events):
    starts=sorted((e for e in events if e['event']=='node.started'),key=lambda e:e['timestamp_ns'])
    ends={e['span_id']:e for e in events if e['event']=='node.finished'}
    origin=min((e['timestamp_ns'] for e in events),default=0)
    all_nodes=collect();catalog=all_nodes['backend_nodes']+all_nodes['web_nodes'];byid={n['node_id']:n for n in catalog}
    counts=Counter(e['node_id'] for e in starts)
    spans=[]
    for e in starts:
        end=ends.get(e['span_id'],{});n=byid.get(e['node_id'],{})
        spans.append({'span_id':e['span_id'],'parent_id':e['parent_span_id'],'trace_id':e['trace_id'],
                      'node_id':e['node_id'],'node_zh':e['node_zh'],'file':n.get('file','边界'),
                      'line':n.get('line',0),'symbol':n.get('symbol',e['node_id']),
                      'thread_id':e['thread_id'],'thread_name':e['thread_name'],'pid':e['pid'],
                      'start_ms':(e['timestamp_ns']-origin)/1e6,'duration_ms':end.get('duration_ms',0),
                      'status':end.get('status','采集结束时未返回'),'input':e.get('input'),
                      'output':end.get('output'),'business_status':end.get('business_status'),'boundary_completed':end.get('boundary_completed'),'exceptions':[end['error']] if end.get('error') else []})
    nodes=[{**n,'kind':'架构节点','calls':counts[n['node_id']],
            'status':'已触发' if counts[n['node_id']] else '已埋点／本次未触发'} for n in catalog]
    return {'capture_id':starts[0]['trace_id'] if starts else '', 'spans':spans,'nodes':nodes,
            'duration_ms':(max((e['timestamp_ns'] for e in events),default=origin)-origin)/1e6,
            'dropped_calls':sum(e.get('dropped_events',0) for e in events if e.get('event')=='trace.collection.error'),
            'hook_errors':sum(e.get('event')=='trace.collection.error' for e in events),
            'frontend_status':'merged' if any(str(e.get('node_id','')).startswith('web.') for e in events) else 'not_collected_or_merged',
            'scope':'显式架构节点跨度；按trace_id关联HTTP、线程池、内部领域，输入限长脱敏、输出为结构摘要。未触发不等于未埋点。前端记录可独立导出并按trace_id合并。'}


def merge_web_events(backend,web):
    """Join only matching trace IDs; browser data remains independently exported."""
    from datetime import datetime
    ids={e['trace_id'] for e in backend}
    merged=list(backend)
    for e in web.get('events',[]):
        if e.get('trace_id') not in ids or e.get('event') not in ('span.start','span.end'):continue
        end=e['event']=='span.end'
        merged.append({'event':'node.finished' if end else 'node.started','trace_id':e['trace_id'],
                       'span_id':e['span_id'],'parent_span_id':e.get('parent_span_id'),
                       'node_id':'web.'+e['name'],'node_zh':e['name'],
                       'timestamp_ns':int(datetime.fromisoformat(e['ts'].replace('Z','+00:00')).timestamp()*1e9),
                       'pid':'browser','thread_id':'browser-main','thread_name':'浏览器主线程',
                       'status':('失败' if e.get('status')=='error' else '已完成') if end else '执行中',
                       'duration_ms':e.get('duration_ms',0),'input':e.get('attributes',{}),
                       'output':e.get('attributes',{}) if end else None})
    return merged

if __name__=='__main__':
    import argparse,json
    from pathlib import Path
    from app.diagnostics.viewer import write_viewer
    p=argparse.ArgumentParser(description='合并同一trace_id的后端诊断JSON与前端导出JSON')
    p.add_argument('backend',type=Path);p.add_argument('--web',required=True,type=Path);p.add_argument('--output',required=True,type=Path)
    a=p.parse_args();data=json.loads(a.backend.read_text());web=json.loads(a.web.read_text())
    data['node_events']=merge_web_events(data['node_events'],web)
    previous_errors=data['hooks'].get('hook_errors',0)
    data['hooks']=export_events(data['node_events']);data['hooks']['hook_errors']=max(previous_errors,data['hooks']['hook_errors'])
    data['hooks']['dropped_calls']+=web.get('dropped_events',0)
    data['hooks']['hook_errors']+=web.get('hook_errors',0)
    data['hooks']['frontend_truncated']=web.get('truncated',False)
    data['environment']+=' 已按trace_id合并前端导出事件；不匹配的前端操作未合入。'
    a.output.parent.mkdir(parents=True,exist_ok=True)
    a.output.with_suffix('.json').write_text(json.dumps(data,ensure_ascii=False,indent=2))
    write_viewer(data,a.output)


def export_native_records(records):
    """Project native invocations into the existing viewer without inventing calls."""
    native = [row for row in records if row.get('record_type') == 'native']
    origins = {}
    for row in native:
        source = row.get('source_id')
        origins[source] = min(origins.get(source, row['monotonic_ns']), row['monotonic_ns'])
    starts = {row['call_id']:row for row in native if row.get('event') in {'PY_START','PY_ATTACH'}}
    ends = {row['call_id']:row for row in native if row.get('event') in {'PY_RETURN','PY_UNWIND'}}
    details = {}
    for row in records:
        if row.get('node_span_id'):
            details.setdefault(row['node_span_id'], []).append(row)
    spans = []
    for call_id, start in starts.items():
        end = ends.get(call_id)
        elapsed = (end['monotonic_ns']-start['monotonic_ns'])/1e6 if end else None
        spans.append({'span_id':call_id,'parent_id':start.get('parent_call_id'),
                      'trace_id':start.get('trace_id'),'node_id':start.get('node_id'),
                      'node_zh':start.get('name_zh') or start.get('node_zh') or '执行代码位置',
                      'file':start.get('source_file','未知来源'),'line':start.get('line',0),
                      'symbol':start.get('code_qualname',''), 'thread_id':start.get('thread_id'),
                      'thread_name':str(start.get('source_id')) + ':' + str(start.get('thread_id')),
                      'pid':start.get('pid'), 'start_ms':(start['monotonic_ns']-origins[start.get('source_id')])/1e6,
                      'duration_ms':elapsed, 'status':('异常退出' if end.get('event')=='PY_UNWIND' else '已完成') if end else '采集结束时未返回',
                      'input':{'位置关系':start.get('positions',[]),'关联诊断':details.get(start.get('explicit_span_id'),[])},
                      'output':end, 'exceptions':[end] if end and end.get('event')=='PY_UNWIND' else []})
    duration = max((span['start_ms']+(span['duration_ms'] or 0) for span in spans),default=0)
    return {'capture_id':next((row.get('trace_id') for row in records if row.get('trace_id')), ''),
            'spans':spans,'nodes':[], 'duration_ms':duration, 'dropped_calls':0,'hook_errors':0,
            'frontend_status':'not_collected_or_merged',
            'scope':'原生调用按来源单调时钟展示；跨来源时间不能直接相减。位置关系不是额外调用。目录覆盖门禁单独验收。'}
