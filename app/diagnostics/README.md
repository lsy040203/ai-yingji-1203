# 中文节点 hooks 与完整 Trace

运行（项目根目录）：

```sh
python3 scripts/trace_complex_question.py --mode offline
# 配置好项目业务库、模型路由与法规后端后：
python3 scripts/trace_complex_question.py --mode online --output artifacts/online-trace
# 自定义问题：
python3 scripts/trace_complex_question.py --question '你的复杂问题'
```

打开 `artifacts/chinese-trace/trace.html`；文件自包含，无CDN或外部服务依赖。JSON保存于同目录。也可通过本地HTTP静态服务查看。

## 埋点机制

`NodeHooks` 使用 Python `sys.settrace` + `threading.settrace`，在专用诊断进程按需开启，自动覆盖 app 目录具名函数、方法、协程与生成器。不需要给每个业务函数复制装饰器，不修改原业务算法，普通启动方式默认不启用。源码模块和函数节点通过AST生成清单，未经过的分支显示未执行。

包括：中文节点、源码位置、同线程父调用、开始时间、持续时间、脱敏限长输入输出摘要、捕获的异常和结束状态。协程/生成器暂停不会被误当函数返回；持续时间包含挂起。跨线程调用共用采集标识，但没有可靠因果信息时不虚构父调用。为避免递归采集，诊断代码自身、匿名lambda、推导式和第三方库内部不插装。

一次复杂问题不会执行每个分支，例如MySQL和SQLite互斥、重试只在错误时触发；部署、数据导入和备份不是在线请求节点。未执行清单能明确看到这些覆盖边界。catalog中的模块调用数是其具名函数调用总数，不是import次数。

必须使用全新独立进程，不能在正在承载其他用户的生产服务中开启。hooks覆盖主线程及开启后新建线程，不覆盖开启前已存在的工作线程；有调试器时拒绝开启。采集退出恢复当前线程和未来线程hooks，专用进程结束回收常驻线程。大对象/字符串有截断标记；调用容量耗尽会增加dropped_calls，采集异常增加hook_errors，不会伪称完整。

## 实际运行边界

默认离线样例走真实HTTP认证/权限/限流/审计、AgentService、AgentLoop、SQLite查询、内部法规领域调用、BM25/MMR和模板回答。临时凭证保存在项目既有MemoryAPIKeyStore中，AuditLog用原有内存降级分支，运维数据库明确禁用；Loop业务事件写入本地文件而非持久化sink。没有模拟模型回答或伪造数据库结果。

`online`仅沿用项目已有业务/模型配置；诊断HTTP认证仍为临时内存凭证，不等于测试生产Key库。在线模型可用需要正确的OPENAI_API_BASE/OPENAI_API_KEY与LLM_ROUTE_*配置；不会自动把任意现有模型端点假定为支持qwen。真实运行是否降级见Trace。


## 默认样例问题

四任务问题：先统计江都区2026年9月特殊作业并按类型分组，再查询针对这些作业的审批/安全法规；再统计未整改隐患按等级分组，最后查询针对这些隐患的治理/整改法规。覆盖 2 次业务查询、2 次内部法规问答和 2 条 SQL→RAG 依赖。本地镜像数据截至 2026-10-08，不代表线上实时数据。

注意：run.status 为 succeeded 只表示内部任务全部完成，不代表完整回答了用户问题，回答质量需结合答案与证据判断。
