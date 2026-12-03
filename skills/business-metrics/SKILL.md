# Business Metrics Skill

把业务数据问题转换为“注册指标 + 槽位参数”，由确定性模板生成只读 SQL 并在 MySQL 执行。模型只选指标、填槽位，不写 SQL。

- 版本：见 `references/metrics.yaml` 的 `version`
- 指标目录：`references/metrics.yaml`；码值：`references/codes.yaml`；表结构：`references/schema.md`（生成文件）
- 运行方式：输入给出 `metric_name` 时直接校验执行；只给 `question` 时先填参（Gateway 环节 `sql_slots`，失败用规则），再执行

## 输入

```json
{"question": "上个月动火作业有多少次"}
{"metric_name": "special_work_count", "filters": {"work_type": "1", "time_range": {"start": "2025-07-01", "end": "2025-08-01"}}, "dimensions": [], "limit": 20}
```

## 输出（Observation.data）

`metric`（名称、标题、口径）、`filters_display`、`dimensions`、`query`（参数化 SQL 与参数）、`rows`、`row_count`、`truncated`、`data_as_of`、`decision_source`、`warnings`。

## 约束

1. 只能使用 `metrics.yaml` 中的指标、槽位和维度；码值必须在 `codes.yaml` 内。
2. SQL 只由模板和参数化占位符生成，只读账号执行，单条查询有超时和行数上限。
3. 企业名称匹配多个或匹配不到、必要信息无法确定时返回 `need_clarify`，不猜测。
4. 相对时间（今年、上个月）以 `data_as_of` 为基准。
