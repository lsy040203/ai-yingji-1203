# 应急问答系统评测工具

独立于被测 Agent 系统的评测工具：只通过被测系统的 HTTP 接口提交问题并读取返回，不导入、不调用被测系统的代码，
不读取被测系统的配置文件。业务库只用只读账号执行参考查询；法规切块只作为冻结语料读取。

## 评测集 v1

100 项用例、110 轮输入、72 个 SQL 目标、43 个可回答 RAG 目标。

| 类别 | 用例 | 输入轮数 | SQL 目标 | RAG 目标 | 内部分配 |
| --- | ---: | ---: | ---: | ---: | --- |
| SQL 单轮（数查01–40） | 40 | 40 | 40 | 0 | 基础计数 8、时间与多条件筛选 12、分组统计 10、排序明细 6、去重与关联统计 4 |
| RAG 单轮（法规01–25） | 25 | 25 | 0 | 25 | 责任与义务 7、流程与实施要求 6、时限与频次 6、适用条件与例外 6 |
| 组合单轮（组合01–15） | 15 | 15 | 20 | 10 | 双 SQL 5、SQL 与 RAG 独立 5、SQL 结果驱动 RAG 5 |
| 多轮对话（多轮01–10） | 10 组 | 20 | 12 | 8 | 区县替换 2、时间替换 2、增加分组 2、同一场景追问 2、同一主题追问条件或期限 2 |
| 路由边界（路由01–10） | 10 | 10 | 0 | 0 | 指代不明 4、超出能力范围 3、法规缺证据 3 |

路由分布：simple_sql 52 / simple_rag 36 / complex 15 / clarify 4 / unsupported 3。

| 路径 | 内容 |
| --- | --- |
| `datasets/v1/dataset.yaml` | 评测集唯一来源：题目原文、路由金标、SQL 参考查询与比对方式、法规必要证据组、答案要点、禁止断言、配额与冻结规则 |
| `datasets/v1/frozen/` | 冻结结果：`cases.jsonl`（含 SQL 标准结果）、`manifest.json`（基准日、数据快照、语料版本、分母）、`readiness.json` |
| `build.py` / `run.py` / `score.py` | 冻结评测集 / 执行批次 / 评分出报告 |
| `show_trace.py` | 查看任意题的完整中文运行轨迹 |
| `dashboard.py` | 重新生成看板（评分时自动生成） |
| `evalkit/common.py` | 公共逻辑：配置、HTTP 客户端、只读查询、结果规范化与比对、证据命中、统计 |
| `evalkit/dashboard.py` | 看板页面生成 |
| `runs/<批次>/` | 批次输出（不入库）；`runs/index.html` 为全部批次汇总 |
| `var/` | 平台运行时数据：SQLite 平台库、运行日志、截图（不入库） |

## 评测平台（网页服务）

除命令行外，评测工具提供本机网页平台：在浏览器里查看结果首页、批次看板、用例详情与运行轨迹、
人工复核、评测集与批次对比，并可直接发起 / 停止 / 取消 / 续跑批次与重新评分。
平台与命令行走同一套 `evals/runs/<批次>/` 产物；平台自己的环境登记、任务队列与复核记录存在
`evals/var/platform.db`。

### 启动

```bash
# 在项目根目录；默认 http://127.0.0.1:8100
python3.12 evals/server.py serve
python3.12 evals/server.py serve --port 8101
# --host 只接受 127.0.0.1（本版固定本机回环地址；其他值直接拒绝启动）
```

启动时幂等初始化 / 迁移 SQLite 存储，并启动持久化任务队列 worker：先把上次残留的“运行中”任务
标记为 interrupted，再继续执行排队任务。运行日志写到 `evals/var/logs/platform.log`（滚动，默认 INFO）。
服务前台运行；Ctrl+C 或 SIGTERM 会停止接收新请求、释放端口并停止 worker（最多等待 5 秒）。

配置来自 `evals/.env` 或进程环境变量，说明见 `evals/.env.example`：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `EVAL_WEB_HOST` | `127.0.0.1` | 监听地址；本版只允许回环地址，其他值拒绝启动 |
| `EVAL_WEB_PORT` | `8100` | 监听端口；命令行 `--port` 优先于该变量 |
| `EVAL_WEB_DB` | `var/platform.db` | 平台 SQLite 位置（相对 `evals/`） |

### 页面

| 页面 | 路径 |
| --- | --- |
| 结果首页（按评测集版本切换、批次列表、指标趋势） | `/results`（`/` 重定向到此） |
| 被测环境（登记 / 编辑 / 删除、连通性检查） | `/environments` |
| 发起批次（环境、模式、用例范围、参数、前置检查） | `/batches/new` |
| 批次详情（进度、参数、检查结果、执行日志、停止 / 取消 / 续跑 / 重新评分） | `/batches/{批次}` |
| 批次看板（指标、分类型、混淆矩阵、满意度、时延、tokens、逐题明细） | `/batches/{批次}/dashboard` |
| 用例详情（系统回答、标准答案与要点、证据、评分理由、运行轨迹） | `/batches/{批次}/cases/{用例}` |
| 人工复核清单 / 复核详情（随机与定向样本、提交后自动重新评分） | `/batches/{批次}/reviews`、`/batches/{批次}/reviews/{目标}` |
| 评测集概览（版本、冻结时间、指纹、配额核对、历史、冻结任务） | `/dataset` |
| 评测集用例浏览 / 用例详情 | `/dataset/cases`、`/dataset/cases/{用例}` |
| 批次对比（2–6 个批次并排、可比性检查） | `/compare` |

### 接口

| 接口 | 方法 | 说明 |
| --- | --- | --- |
| `/api/health` | GET | 服务 / 数据库 / 评测引擎 / 任务 worker 健康检查 |
| `/api/environments` | GET / POST | 环境列表（Key 只返回掩码）/ 登记环境 |
| `/api/environments/{id}` | PUT / DELETE | 修改（`api_key` 留空表示不改）/ 删除环境 |
| `/api/environments/{id}/check` | POST | 连通性检查（读取被测系统 `/v1/status`） |
| `/api/batches` | GET / POST | 批次列表 / 发起批次（前置检查不通过时记 refused，不提交问题） |
| `/api/batches/precheck` | POST | 只执行前置检查，不创建批次 |
| `/api/batches/{批次}` | GET | 批次详情（状态、进度、参数、检查结果、任务、最近日志） |
| `/api/batches/{批次}/{stop,cancel,resume,score}` | POST | 停止 / 取消 / 续跑 / 重新评分 |
| `/api/batches/{批次}/report` | GET | 看板结构化数据 |
| `/api/batches/{批次}/cases/{用例}` | GET | 用例详情（`?repeat=`） |
| `/api/batches/{批次}/cases/{用例}/trace` | GET | 运行轨迹（`?repeat=`、`?turn=`） |
| `/api/batches/{批次}/reviews` | GET / POST | 复核清单与进度 / 保存复核并自动重新评分 |
| `/api/batches/{批次}/reviews/{目标}` | GET | 复核详情（历史复核、证据、金标） |
| `/api/results` | GET | 结果首页数据（`?version=`） |
| `/api/compare`、`/api/compare/latest-formal` | GET | 批次对比 / 各环境最近正式批次 |
| `/api/dataset`、`/api/dataset/history` | GET | 评测集概览 / 历史版本 |
| `/api/dataset/cases`、`/api/dataset/cases/{用例}` | GET | 用例浏览（筛选 / 搜索 / 分页）/ 用例详情 |
| `/api/dataset/freeze` | POST | 提交冻结任务（有排队 / 执行中批次或任务时 409） |

错误统一为 `{"error": {"code", "message"}}`：400 校验失败、403 写保护拦截、404 不存在、
405 方法不允许、409 冲突、413 请求体过大（写接口 64KB）、500 内部错误。
未知 `/api/*` 返回 JSON 404，未知页面返回 HTML 404。

### 单机使用（本版无账号）

- 本版没有登录、账号与权限，平台只监听 `127.0.0.1`，供**本机单人**使用；不要通过端口转发、
  反向代理或改监听地址暴露到网络（多人访问需后续版本提供账号与 HTTPS）。
- 所有写操作都可在页面完成；本机命令行 / 脚本也可直接调用接口，但写请求必须带
  `X-Evalweb: 1`（见下）。先 `GET /api/health` 确认服务可用。
- 页面与命令行的批次产物互通：命令行跑出的批次可在平台查看、复核与重新评分；平台发起的
  批次产物同样落在 `evals/runs/<批次>/`。

### 安全约束

- **仅监听本机**：`server.py` 强制绑定回环地址，`--host` / `EVAL_WEB_HOST` 传入其他地址会被拒绝。
- **写保护（CSRF）**：`/api/*` 的 POST / PUT / PATCH / DELETE 必须携带请求头 `X-Evalweb: 1`，
  否则返回 403 `csrf_blocked`；若请求带 `Origin` / `Referer`，其 host:port 还必须与请求 `Host`
  一致，否则同样 403。GET / HEAD 不受影响。页面内所有修改类 fetch 均带该头与
  `credentials: 'same-origin'`。
- **CSP 与响应头**：页面 `default-src 'none'`，内联 `<style>` / `<script>` 使用每次响应生成的
  nonce（无 `unsafe-inline`，无外部资源，无内联 `style` 属性）；所有页面与接口（含 400 / 403 /
  404 / 405 / 413 / 500）带 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、
  `Referrer-Policy: no-referrer`、`Cache-Control: no-store`。
- **Key 掩码**：环境页面与接口只返回 `api_key` 掩码；完整 Key 只在服务端用于向被测系统发送
  `Authorization: Bearer`，不写入页面、接口响应与批次产物。
- **日志脱敏**：运行日志只记录来源地址、方法、路径、状态码、耗时，不记录请求头与请求体；
  校验错误不回显 Key。

### 数据目录

| 路径 | 内容 | 版本库 |
| --- | --- | --- |
| `evals/var/` | 平台 SQLite（`platform.db`）、运行日志（`logs/`）、截图等本机数据 | 不入库（`.gitignore`） |
| `evals/runs/` | 批次产物（命令行与平台共用，含被测系统完整返回） | 不入库（`.gitignore`） |
| `evals/datasets/` | 评测集源文件与冻结结果 | 入库 |

## 准备

```bash
python3.12 -m pip install -r evals/requirements.txt
cp evals/.env.example evals/.env        # 填写被测系统地址、评测账号、业务库只读账号、评分模型
```

评分模型由 `EVAL_JUDGE_MODEL` 指定（当前 `qwen3.8-max`，百炼 OpenAI 兼容接口）。模型名会写入批次报告与看板；
更换模型后历史批次分数不可直接比较，正式批次前应固定模型（必要时锁定快照，如 `qwen3.8-max-0902`）。
单次评分调用超时默认 300 秒（`EVAL_JUDGE_TIMEOUT`），超时记“待评分”，可重新评分补跑。
评分调用默认 8 路并发（`EVAL_JUDGE_CONCURRENCY`）；结果按原顺序写回，与串行评分一致。

评测账号需在被测系统中创建，角色为 `developer`（或 `admin`），数据范围为全市：

```bash
python3.12 scripts/manage_api_keys.py create --tenant yangzhou --role developer --description "评测客户端"
```

## 运行

```bash
# 0) 被测系统服务已用当前代码启动：python3.12 -m app.cli serve --port 8000

# 1) 冻结评测集（修改 dataset.yaml，或业务数据、法规切块变化后重跑）
python3.12 evals/build.py                       # 末行“正式批次可以执行”

# 2) 执行正式批次：全部 100 项顺序执行，按每分钟提问上限自动控速
python3.12 evals/run.py --batch 20261102-formal
#    中断后续跑加 --resume；重复次数 --repeat N（执行前确定，报告全部运行）
#    跨用例并发 --concurrency N（默认 1；多轮组内始终顺序执行）

# 3) 评分与报告
python3.12 evals/score.py --batch 20261102-formal

# 查看某几题的完整中文运行轨迹
python3.12 evals/show_trace.py --batch 20261102-formal 数查06 法规07

# 看板：评分后直接用浏览器打开（单文件、可离线、可转发）
open evals/runs/20261102-formal/dashboard.html
open evals/runs/index.html                       # 全部批次汇总与指标变化
python3.12 evals/dashboard.py --all            # 人工复核后重新生成全部看板
```

调试批次：`python3.12 evals/run.py --batch dbg --mode debug --only 数查01,多轮01`；评分加 `--skip-judge` 可只算确定性指标。

执行前检查（任一不满足，正式批次拒绝执行）：评测集冻结后未被修改；业务数据快照与冻结时一致；被测系统使用的法规切块与冻结语料一致；
评测账号可读取运行轨迹且数据范围为全市；被测系统模型环节均已配置；运行中若发现被测系统处于规则测试或非生产模式则中止批次。
批次开始和结束各读取一次被测系统配置（模型、技能参考、检索、预算），期间有变化会在报告中标注。

## 输出（`runs/<批次>/`）

| 文件 | 内容 |
| --- | --- |
| `batch.json` | 批次参数（并发数、客户端超时、重复次数、限速）、被测系统配置指纹、冻结清单摘要、数据快照、起止时间 |
| `runs.jsonl` | 每轮一行：用例、轮次、会话/运行/Trace 编号、客户端计时、限流等待、终态、完整返回（含中文运行轨迹） |
| `report.md` / `report.json` | 结果表、五类路由混淆表、SQL 分类型、成本分题型、失败记录（含中文节点、运行与 Trace 编号） |
| `scores.jsonl` | 逐轮、逐目标评分明细（含原始模型分） |
| `judgments.jsonl` | 满意度评分模型原始输出（缓存；`--rejudge` 重评） |
| `dashboard.html` | 看板：指标总览、分类型结果、路由混淆矩阵、满意度分布、各轮时延分布、tokens、逐题明细（问题、标准答案、系统返回、评分理由、带时间轴的中文运行轨迹） |
| `review_sample.jsonl` | 人工抽查清单：随机样本与定向样本（低分、边界分、疑似引用错误）分别标注 |
| `manual_reviews.jsonl` | 人工填写，每行 `{"target_key": "法规07|r1|t1|法规07-R1", "score": 4, "reviewer": "张三", "note": "..."}`；重新评分即覆盖该项 |

## 执行前需确定

上线合格线、人工抽查数量与负责人（`--review-random`，默认 10）、重复次数（`--repeat`，默认 1）、客户端超时（`--case-timeout`，默认 180 秒）。
跨用例并发默认 1；显式指定 `--concurrency N` 时请求相互排队，时延为并发负载下的计时，报告会标注且不能与串行批次直接比较。
冻结规则（业务基准日 2026-10-08、统计口径、并列规则）见 `dataset.yaml` 的 `freeze` 一节。

## 计分口径

| 指标 | 分母 | 判定 |
| --- | --- | --- |
| 路由准确率（工具路径） | 每轮输入 | 按实际执行的工具调用事后推断工具路径（SQL / RAG / SQL+RAG / 澄清 / 直接回答 / 无有效输出），与金标路径一致才记 1；无有效输出计错 |
| SQL 准确率 | 预期 SQL 目标 | 比较最终采用查询的执行结果（不比较 SQL 字符串）；无序结果按行多重集合，排序题比较顺序，排序键相同的行可互换，边界并列行任选；失败、漏答、未执行记 0 |
| RAG 证据召回 | 预期 RAG 目标 | 送入答案生成的前 5 条证据，按截断到 `EVAL_EVIDENCE_CHARS` 字的正文判定必要证据组是否命中，单目标得分 = 命中组数 ÷ 必要组数，批次取平均；无证据记 0 |
| RAG 答案满意度 | 预期 RAG 目标 | 评分模型只看问题、上下文、金标原文与要点、被测答案及其证据，按 1–5 分锚点打分；重要事实错误最高 2 分，编造或错误拒答 1 分；评分失败记“待评分”，补评前不发布最终均值 |
| 平均 tokens | 每轮运行 | 业务 LLM 的 input + output tokens；任一调用缺少 usage 即该运行计量缺失，只报已观测下界与覆盖率 |
| 平均模型调用次数 | 每轮运行 | 实际出站请求按调用编号去重，含重试与备用模型，分列 LLM / Embedding / 重排 |
| 时延 | 单轮 / 多轮每轮 / 多轮整组 | 客户端计时，均值、P50 与 P95（最近秩法：排序后取第 ceil(pn) 个，P50 即 ceil(0.5n)、P95 即 ceil(0.95n)）；失败、超时的终止耗时另列；限流等待不计入 |

各指标分开报告，不合成总分。误路由、漏任务、执行失败或超时的目标仍保留在对应分母中；
批次不完整或有待评分项时，报告标注为部分报告。
