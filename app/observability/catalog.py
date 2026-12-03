"""Generate a source-backed node registry; no application imports or service calls."""
import ast
import json
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parents[2]


def collect():
    nodes=[];modules=[]
    paths=sorted((ROOT/'app').rglob('*.py'))+sorted((ROOT/'scripts').glob('*.py'))
    for path in paths:
        rel=path.relative_to(ROOT).as_posix()
        # scripts/_observe_entry.py is the shared collector installer (manifest.COLLECTOR_FILES).
        if rel.startswith(('app/observability/','app/diagnostics/')) or rel=='scripts/_observe_entry.py':continue
        tree=ast.parse(path.read_text());definitions=[];boundaries=[]
        def visit(body,prefix=''):
            for fn in body:
                if isinstance(fn,ast.ClassDef):visit(fn.body,prefix+fn.name+'.')
                elif isinstance(fn,(ast.FunctionDef,ast.AsyncFunctionDef)):
                    definitions.append(prefix+fn.name)
                    for d in fn.decorator_list:
                        if isinstance(d,ast.Call) and isinstance(d.func,ast.Name) and d.func.id=='traced':
                            nid,label=[ast.literal_eval(a) for a in d.args[:2]]
                            item={'node_id':nid,'node_zh':label,'file':rel,'line':fn.lineno,'symbol':prefix+fn.name,
                                  'scope':'离线脚本' if rel.startswith('scripts/') else '后端运行边界',
                                  'instrumentation':'显式装饰器已接入','runtime_validation':'本次是否触发需查看执行记录'}
                            nodes.append(item);boundaries.append(nid)
        visit(tree.body)
        modules.append({'file':rel,'definitions':len(definitions),'nodes':boundaries,
                        'status':('已接入' if boundaries else '无业务函数的包文件' if not definitions else '缺埋点')})
    web={}
    span_patterns=(r"telemetry\.(?:start|sync|span)\('([^']+)'",                 # explicit spans
                   r"telemetry\.listen\([^,]+,\s*'[^']+',\s*'([^']+)'",          # DOM/window entry points
                   r"telemetry\.every\([^,]+,\s*'([^']+)'")                      # timer entry points
    for path in sorted((ROOT/'web').glob('*.js')):
        if path.name=='telemetry.js':continue
        text=path.read_text()
        for name in [n for pattern in span_patterns for n in re.findall(pattern,text)]:
            # The same Chinese node name on several pages is one node type (export uses 'web.'+name).
            node=web.setdefault(name,{'node_id':'web.'+name,'node_zh':name,'file':path.relative_to(ROOT).as_posix(),'instrumentation':'显式前端span'})
            if path.relative_to(ROOT).as_posix() not in node['file'].split('、'):node['file']+='、'+path.relative_to(ROOT).as_posix()
    for name in ['问答请求','状态请求','运维统计请求','追踪请求','追踪导出请求','会话读取请求','取消请求','反馈请求','接口请求']:
        web[name]={'node_id':'web.'+name,'node_zh':name,'file':'web/telemetry.js','instrumentation':'同源fetch子节点'}
    for name in ['页面未捕获错误','页面资源加载失败','未处理的异步异常']:
        web[name]={'node_id':'web.'+name,'node_zh':name,'file':'web/telemetry.js','instrumentation':'全局错误采集'}
    web=list(web.values())
    return {'backend_nodes':nodes,'modules':modules,'web_nodes':web,
            'excluded':['无可执行行为的配置/YAML/SQLDDL/数据/文档：由读取和执行它们的节点观测',
                        '本目录只列显式架构边界节点；systemd/launchd和shell入口在全路径目录中单独核验，不以托管进程替代覆盖',
                        '第三方SDK、数据库内核、浏览器绘制引擎：在项目调用边界观测',
                        '诊断自身防递归另列；getter与序列化helper属于全路径盘点范围，不由本视图豁免']}


def write():
    data=collect();out=ROOT/'docs/observability';out.mkdir(parents=True,exist_ok=True)
    assert len({n['node_id'] for n in data['backend_nodes']})==len(data['backend_nodes'])
    missing=[m['file'] for m in data['modules'] if m['status']=='缺埋点']
    (out/'node-catalog.json').write_text(json.dumps(data,ensure_ascii=False,indent=2))
    lines=['# 中文架构节点埋点覆盖表','',
           f"后端/脚本显式节点：{len(data['backend_nodes'])}；前端节点：{len(data['web_nodes'])}；有业务函数的模块：{sum(m['definitions']>0 for m in data['modules'])}；缺少模块入口埋点：{len(missing)}。",'',
           '这里只展示显式架构边界节点，不代表全路径覆盖率。辅助函数、脚本和分支以 docs/observability/python-manifest.json.gz 及全路径目录门禁为准；未触发与未埋点分开标识。','',
           '## 模块覆盖','', '| 文件 | 显式节点数 | 状态 |','|---|---:|---|']
    lines += [f"| `{m['file']}` | {len(m['nodes'])} | {m['status']} |" for m in data['modules']]
    lines += ['', '## 后端节点', '', '| ID | 中文节点 | 源码 | 范围 |','|---|---|---|---|']
    lines += [f"| `{n['node_id']}` | {n['node_zh']} | [{n['file']}:{n['line']}]({ROOT/n['file']}:{n['line']}) | {n['scope']} |" for n in data['backend_nodes']]
    lines += ['', '## 前端节点','', '| 中文节点 | 文件 | 接入 |','|---|---|---|']
    lines += [f"| {n['node_zh']} | `{n['file']}` | {n['instrumentation']} |" for n in data['web_nodes']]
    lines += ['','## 非执行资源与观测边界','']+['- '+s for s in data['excluded']]
    (out/'coverage.md').write_text('\n'.join(lines)+'\n')
    backend=[n for n in data['backend_nodes'] if any(n['file'].startswith('app/'+x+'/') for x in ('agent','skills','capabilities','rag','infra'))]
    (out/'backend-nodes.md').write_text('# 后端显式节点清单\n\n总清单见同目录 coverage.md，包含静态覆盖与验证边界。\n\n| ID | 中文节点 | 函数 |\n|---|---|---|\n'+'\n'.join(f"| `{n['node_id']}` | {n['node_zh']} | `{n['file']}:{n['symbol']}` |" for n in backend)+'\n')
    print(json.dumps({'backend_nodes':len(data['backend_nodes']),'web_nodes':len(data['web_nodes']),'business_modules':sum(m['definitions']>0 for m in data['modules']),'missing_modules':missing},ensure_ascii=False))

if __name__=='__main__':write()
