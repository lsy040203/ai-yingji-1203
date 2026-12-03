# 应急问答系统：学习与运行包

本包包含应用源码、独立评测工具、业务数据库快照、法规检索数据，以及一份正式评测结果（看板可离线打开）。运行密钥、数据库密码和模型服务由接收方自行配置。

## 阅读入口

- `app/api.py`、`app/request_gateway.py`：HTTP 接口、鉴权与限流。
- `app/agent/service.py`：会话上下文装配、运行登记与持久化。
- `app/agent/harness.py`：默认的 AgentHarness 单循环；`app/agent/tools.py`：工具定义与参数校验。
- `app/rag/`：法规向量/BM25 召回、重排、选证与引用回答。
- `app/skills/metrics/`：业务指标填槽、条件校验、只读 SQL。
- `skills/`：运行时使用的指标目录、码值、模式目录与路由规则，属于程序依赖。
- `evals/evalkit/`、`evals/evalweb/`：通过 HTTP 调用被测服务并评分的命令行工具与网页平台。
- `evals/datasets/v1/`：评测用例与冻结金标。
- `evals/runs/formal-harness-20261103-r3/`：一次正式评测的原始回答、评分、复核样本、报告与看板。
- `database/snapshot.json`：数据库快照范围；`db/`：业务与运维建表定义。

## 运行主线

默认使用 **AgentHarness 单循环**：同一个 Agent 读取会话上下文、选择工具、观察结果，并在循环内生成最终答案。

```
HTTP API
  └─ Request Gateway（鉴权 → 权限 → 限流；放行和拒绝均写审计）
  └─ AgentService（持久会话、运行登记、配置快照、上下文组装、取消与原子保存）
       上下文 = 当前原句 + 上一轮完成摘要 + 待澄清问题（均由服务端读取）
  └─ AgentHarness（最多 8 轮模型决策，单次运行最多 60 秒）
       模型读取上下文与工具清单，选择下一步
         ├─ catalog_search     查询指标、过滤槽位与法规目录
         ├─ query_metrics      业务指标 Skill → 参数填槽 → 只读 SQL → MySQL
         ├─ regulation.search  检索法规证据，由当前 Agent 组织答案
         └─ regulation.ask     既有法规问答能力，返回带引用的法规回答
       工具结果回到同一个循环，继续处理尚未完成的诉求
       直接输出答案正文，或通过 finish 提交状态、追问/澄清和完整问题
  └─ 组装响应字段与引用元数据 → 保存会话和 Trace → 返回
```

模型输出正文后直接结束本轮，不再进入独立的答案整合、数字/引用校验或修复阶段。预算耗尽时返回基于已有结果的模板答案。`frontdoor`、`intent`、`plan`、`results` 是根据本轮已调用工具生成的兼容响应字段，不代表执行了前置路由或任务规划。legacy 兼容引擎（分流 / 规划 / 整合）仅在显式设置 `AGENT_ENGINE=legacy` 时使用。

## 环境准备

使用 Python 3.12、MySQL 8 和 Docker。以下命令在解压后的项目根目录执行：

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -r evals/requirements.txt
cp .env.example .env
cp evals/.env.example evals/.env
```

填写模型接口及密钥、业务库与运维库连接信息。密码不得使用建表模板中的 `change_me_*` 占位值。

## 业务库与空运维库

1. 编辑 `db/bootstrap.sql`，将三个占位密码改为自己的密码，然后以数据库管理员执行。
2. 导入业务库快照，并初始化空运维表：

```bash
mysql -uroot -p < db/bootstrap.sql
gzip -dc database/yingji.sql.gz | mysql -uyingji_admin -p yingji
.venv/bin/python scripts/init_ops_db.py
```

应用启动时会创建自己的 `runtime_*` 会话表。运维库从空库开始，运行后生成本机自己的会话、Trace 和账号记录。

`data/cache/local_mirror.sqlite` 只包含业务表，供离线阅读与核查。可以显式配置 `SQL_EXECUTOR=local_mirror` 使用它；正式服务的持久会话仍使用 MySQL。

## 法规库

`data/raw/rag_documents/` 是法规原文；`data/regulations_service_20261101/` 是与快照匹配的分块、BM25、目录和版本文件。

```bash
cp deploy/milvus/.env.milvus.example deploy/milvus/.env.milvus
# 编辑上述文件，设置自己的 MinIO 账号和密码
docker compose --env-file deploy/milvus/.env.milvus -f deploy/milvus/compose.yaml up -d
```

在 `.env` 配置可用的 Milvus 访问凭据。模板已保持 `RAG_COLLECTION=regulations_service_20261101`、`RAG_DATA_DIR=./data/regulations_service_20261101`、`EMBEDDING_MODEL=text-embedding-v3`、`EMBEDDING_DIMENSION=1024`，请使用与索引一致的向量接口。

将包内已有向量导入新的空集合，无需重新生成 embedding：

```bash
.venv/bin/python scripts/restore_regulation_snapshot.py
```

导入脚本遇到已有集合会拒绝覆盖。若自行更换模型或语料，应按 `scripts/ingest_regulations.py` 重建索引。也可以显式设 `RAG_VECTOR_ENABLED=0` 使用 BM25，回答质量可能与混合检索不同。

## 启动与验证

```bash
.venv/bin/python scripts/check_references.py
.venv/bin/python scripts/manage_api_keys.py create --tenant learning --role developer --description learning
.venv/bin/python -m app.cli serve --host 127.0.0.1 --port 8000
```

在浏览器打开 `http://127.0.0.1:8000`，填写刚创建的 API Key。模型环节需要可用模型和凭据；没有模型不会自动当作成功回答。

## 独立评测

填写 `evals/.env` 中的被测服务地址、刚创建的开发者 Key、业务库只读账号及评分模型凭据。冻结金标的业务基准日为 2026-10-08；若更换数据，应重新冻结。

```bash
.venv/bin/python evals/server.py serve --port 8100
# 或命令行：
.venv/bin/python evals/run.py --batch learning-001
.venv/bin/python evals/score.py --batch learning-001
```

评测平台默认 `http://127.0.0.1:8100`。调试部分用例可使用 `--mode debug --only 数查01`。离线回归测试：

```bash
YINGJI_PATH_MONITOR=0 .venv/bin/python -m unittest discover -s tests -v
```

原生源码位置监控默认关闭，本包也不含对应清单。如需使用，先执行 `.venv/bin/pip install -r requirements-observability.txt`，在项目根目录执行 `YINGJI_PATH_MONITOR=0 .venv/bin/python -m app.observability.manifest build` 生成清单，再设 `YINGJI_PATH_MONITOR=1`。

## 包内附带的评测结果

`evals/runs/formal-harness-20261103-r3/` 是交付方在本机评测环境中完成的一次正式评测（评测集 v1，100 个用例、110 轮输入，2026-11-03），包含原始回答、评分结果、复核样本、报告与看板。结果页只保留这一份批次。

- 工具路径准确率 102 / 110（92.73%）：按实际执行的工具调用事后推断路径（SQL / RAG / SQL+RAG / 澄清 / 直接回答），与金标路径一致才计正确。
- SQL 准确率 60 / 72（83.33%）；RAG 证据召回 0.9884；RAG 答案满意度 3.86 / 5。
- 单轮时延均值 11.71 秒，P50 10.33 秒，P95 24.64 秒。
- 离线查看：直接打开 `evals/runs/index.html`（批次汇总）或 `evals/runs/formal-harness-20261103-r3/dashboard.html`（单批次看板）。页面自包含、不加载外部资源。
- 在评测平台查看：先启动 `evals/server.py serve --port 8100`，打开 `http://127.0.0.1:8100`。平台数据库 `evals/var/platform.db` 为空库，只含表结构。
- 该批次是历史记录，执行环境为交付方本机，不代表在接收方环境重新运行的结果；需要新结果时，按上一节配置 `evals/.env` 后执行 `evals/run.py` 与 `evals/score.py`。

## 数据范围

业务快照包含 17 张表、676,772 行；法规快照包含 601 条向量、对应分块和 10 份法规原文。`MANIFEST.json` 提供实际文件路径、大小与 SHA-256，可用于验证交付完整性。
