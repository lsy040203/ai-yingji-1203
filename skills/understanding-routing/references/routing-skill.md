# Semantic Routing Skill

为前置路由判为复杂（complex）的请求生成一个候选解：任务列表、每个任务绑定的唯一能力、任务间依赖。只规划，不执行任何 SQL 或 RAG。
单一 SQL / 单一 RAG 请求由前置路由直接执行，不会进入本阶段。

- 版本：见 `references/routing-rules.yaml` 的 `version`
- 运行方式：模型优先（Gateway 环节 `routing`），不合法时使用规则拆解
- 规则与能力说明：`references/routing-rules.md`、`references/routing-rules.yaml`

输出约束：
1. 每个任务只绑定 `sql_query_business_metrics_skill` 或 `qa_rag_mcp` 之一，最多 4 个任务。
2. `task_question` 必须自包含（补全省略的主语）；只有指代上游查询结果时（“这些企业”“上述隐患”）才声明依赖。
3. SQL 任务只给出要查询的业务问题，不填写指标名或 SQL；指标和槽位由 Business Metrics Skill 决定。
4. `depends_on` 只能引用排在前面的任务，不能成环。
5. 用户消息写明“前置路由未能判定处理模式”时，按问题本身决定任务：单一目标只生成一个任务；
   信息不足或超出范围时 `tasks` 为空并给出 `clarification_question`。
