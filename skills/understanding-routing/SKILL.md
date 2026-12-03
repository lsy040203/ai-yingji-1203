# Understanding & Routing Skill

一个组合 Skill、两个阶段：前置路由判断请求的处理模式，单一 SQL/RAG 直接执行，复杂请求才进入 PLANNING 生成候选解任务列表。
处理模式与省略式追问都只由模型判定，不再用关键词规则分类；模型不可用或输出不合法时，前置路由只做安全兜底，其余请求交给 PLANNING。

- 版本：前置路由见 `references/intent-rules.yaml` 的 `version`，规划阶段见 `references/routing-rules.yaml` 的 `version`
- 规则与词表：`references/intent-rules.yaml`（澄清话术、规划兜底拆句用的子句词表）、
  `references/routing-rules.yaml`（能力清单、一轮最多任务数、拆句标记、依赖词表、上游结果绑定列）
- 说明文档：`references/intent-catalog.md`（处理模式定义与判定示例）、`references/routing-rules.md`（候选解对照）、
  `references/routing-skill.md`（规划阶段的提示词正文）

## 前置路由（UNDERSTANDING）

输入用户问题与会话上下文，输出处理模式：

| mode | 含义 | 后续 |
| --- | --- | --- |
| `simple_sql` | 单一业务数据查询 | 生成一个 SQL 任务，跳过 PLANNING，直接调用业务指标 Skill |
| `simple_rag` | 单一法规/制度问答 | 生成一个 RAG 任务，跳过 PLANNING，直接调用法规问答 MCP |
| `complex` | 多个目标、数据与法规混合、或后一步依赖前一步结果 | 进入规划 |
| `clarify` | 信息不足 | 返回澄清问题，不生成任务 |
| `unsupported` | 超出系统范围 | 返回不支持话术，不生成任务 |

输出字段：`mode`、`intent`、`sub_intents`、`confidence`、`clarification_question`、`reason_codes`，以及追问判定字段 `is_follow_up` 与 `rewritten_question`。
`intent`（`metrics` / `qa_rag` / `hybrid` / `clarify` / `unsupported`）保留为统计和兼容字段，分支只看 `mode`。

模型优先（环节 `intent`）。输出校验：`mode` 不在上表里的一律视为不合法；`clarify` / `unsupported` 没给话术时补默认话术；
只带 `intent` 字段的输出按 `metrics→simple_sql`、`qa_rag→simple_rag`、`hybrid→complex` 映射。

模型不可用、步超时或输出不合法时的安全兜底（不按关键词猜直达路线）：

1. 空问题：`clarify`。
2. 主语用指代词说不清（“那个企业”“这家公司”）且不是澄清续接：`clarify`。
3. 其余：`complex`，原因码 `frontdoor_fallback`，由规划决定任务；规划完成后按任务补上 `intent`。
   （模型不可用时**不做任何追问继承**：旧的规则判定已删除。）

## 复杂问题规划（PLANNING）

只处理 `complex` 请求（含前置路由兜底升级的请求）：生成任务列表、每个任务绑定的唯一能力、任务之间的依赖。
只规划，不执行任何 SQL 或 RAG。

输出字段：`route_type`（`sql_only` / `rag_only` / `hybrid` / `clarify`）、`tasks`（任务 id、`task_question`、
绑定的能力和 `depends_on`）、`clarification_question`。模型优先（环节 `routing`）；输出不合法时按规则拆解。

约束：

1. 每个任务只绑定 `sql_query_business_metrics_skill` 或 `qa_rag_mcp` 之一，最多 4 个任务。
2. `task_question` 必须自包含（补全省略的主语）；只有指代上游查询结果时（“这些企业”“上述隐患”）才声明依赖。
3. SQL 任务只给出要查询的业务问题，不填写指标名或 SQL；指标和槽位由业务指标 Skill 决定。
4. `depends_on` 只能引用排在前面的任务，不能成环。
5. 追问已经在前置路由时被模型改写成一个自包含的问题（继承来的条件已写在句子里），本阶段按这句改写后的问题正常规划，不再自己改写或继承条件。
6. 前置路由未判定（`frontdoor_fallback`）时不预设“既要数据又要法规”：单一目标只生成一个任务；
   信息不足或超出范围时不生成任务，给出 `clarification_question`。

## 两个阶段共用的部分

- **追问由模型判定**：前置路由的 prompt 带上一轮摘要，模型输出 `is_follow_up` 与 `rewritten_question`（自包含的追问）。
  这份改写问题就是后续直达任务、规划与业务指标 Skill 使用的问题，代码里不再有追问词表或省略式判据。
- **共享词表只有一份**：`references/intent-rules.yaml` 的 `metric_terms` / `regulation_terms` / `domain_terms`
  只用于复杂问题规划的规则拆解（判断每个子句属于数据还是法规），不再用于前置路由分类。
- **能力边界**：能力清单与依赖规则由 `references/routing-rules.yaml` 声明；本 Skill 不直接调用任何能力，
  也不决定指标和 SQL。
