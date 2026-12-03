-- Operations database schema (MySQL 8.0, database `yingji_ops`).
--
-- API keys, traces and audit events live in a
-- separate operations database written by `yingji_ops_rw`, so the business database
-- account (`yingji_ro`) stays SELECT-only.
--
-- Applied by `scripts/init_ops_db.py` and by `app.ops_store.OpsStore.ensure_schema()`.
-- Every statement is idempotent (`CREATE TABLE IF NOT EXISTS`); the file is split on
-- `;` by the applier, so keep one statement per table and do not add stored routines.
-- This file does NOT create the database or the account: both are provisioned by the
-- operator (see db/bootstrap.sql comments).

-- API keys. `secret_hash` is the sha256 hex of the secret
-- (app/auth.py::APIKey.verify_secret). `county_scope` is a JSON array of 行政区划
-- values used for data scoping; SQL NULL means 不限（全量）.
CREATE TABLE IF NOT EXISTS api_keys (
    key_id       VARCHAR(64)  NOT NULL,
    secret_hash  CHAR(64)     NOT NULL,
    tenant_id    VARCHAR(64)  NOT NULL,
    role         VARCHAR(16)  NOT NULL,
    description  VARCHAR(255) NOT NULL DEFAULT '',
    county_scope JSON         NULL,
    created_at   DOUBLE       NOT NULL,
    expires_at   DOUBLE       NULL,
    enabled      TINYINT      NOT NULL DEFAULT 1,
    PRIMARY KEY (key_id),
    KEY idx_api_keys_tenant (tenant_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One row per Agent Run.
--
-- 试运行周报需要的统计字段直接落在 run 行上。
-- 全部由 app/agent/trace_sink.py 在运行过程中从已有事件汇总（intent.completed /
-- routing.completed / agent.observation.received / skill.fallback / llm.called /
-- answer.completed），不改 Agent 的对外契约：
--   intent / intent_source / route_type / task_count  意图与路由
--   insufficient                                      法规任务证据不足（拒答）次数是否 >0
--   clarify                                           本次运行是否以澄清结束
--   fallback_count                                    skill.fallback 次数（规则兜底）
--   prompt_tokens / completion_tokens                 llm.called 的 token 累计
--   answer                                            最终回答原文（截断 4000 字，供周报看差评原文）
-- `column_migrations()` in app/ops_store.py adds these columns to databases created
-- before these columns existed (MySQL 8 has no ADD COLUMN IF NOT EXISTS, so the migration checks
-- information_schema first).
CREATE TABLE IF NOT EXISTS trace_runs (
    run_id            VARCHAR(64) NOT NULL,
    trace_id          VARCHAR(64) NOT NULL,
    tenant_id         VARCHAR(64) NULL,
    caller            VARCHAR(128) NULL,
    question          TEXT        NOT NULL,
    status            VARCHAR(32) NOT NULL,
    result_summary    TEXT        NULL,
    started_at        DOUBLE      NOT NULL,
    completed_at      DOUBLE      NULL,
    duration_ms       DOUBLE      NULL,
    error             TEXT        NULL,
    intent            VARCHAR(32) NULL,
    intent_source     VARCHAR(16) NULL,
    route_type        VARCHAR(32) NULL,
    task_count        INT         NULL,
    insufficient      TINYINT     NULL,
    clarify           TINYINT     NULL,
    fallback_count    INT         NULL,
    prompt_tokens     INT         NULL,
    completion_tokens INT         NULL,
    answer            TEXT        NULL,
    created_at        TIMESTAMP   DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (run_id),
    KEY idx_runs_trace_id (trace_id),
    KEY idx_runs_tenant_id (tenant_id),
    KEY idx_runs_started_at (started_at),
    KEY idx_runs_status (status),
    KEY idx_runs_tenant_started (tenant_id, started_at),
    KEY idx_runs_intent (intent)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- tasks inside a Run (intent, routing, sql, rag, ...).
CREATE TABLE IF NOT EXISTS trace_tasks (
    task_id      VARCHAR(64) NOT NULL,
    run_id       VARCHAR(64) NOT NULL,
    trace_id     VARCHAR(64) NOT NULL,
    task_type    VARCHAR(64) NOT NULL,
    status       VARCHAR(32) NOT NULL,
    started_at   DOUBLE      NULL,
    completed_at DOUBLE      NULL,
    duration_ms  DOUBLE      NULL,
    dependencies TEXT        NULL,
    error        TEXT        NULL,
    created_at   TIMESTAMP   DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (task_id),
    KEY idx_tasks_run_id (run_id),
    KEY idx_tasks_trace_id (trace_id),
    KEY idx_tasks_type (task_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- tool / capability calls made by a task.
CREATE TABLE IF NOT EXISTS trace_tool_calls (
    call_id        VARCHAR(64)  NOT NULL,
    task_id        VARCHAR(64)  NOT NULL,
    run_id         VARCHAR(64)  NOT NULL,
    trace_id       VARCHAR(64)  NOT NULL,
    tool_name      VARCHAR(128) NOT NULL,
    input_summary  TEXT         NOT NULL,
    output_summary TEXT         NULL,
    started_at     DOUBLE       NOT NULL,
    completed_at   DOUBLE       NULL,
    duration_ms    DOUBLE       NULL,
    success        TINYINT      NOT NULL,
    error          TEXT         NULL,
    created_at     TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (call_id),
    KEY idx_calls_task_id (task_id),
    KEY idx_calls_run_id (run_id),
    KEY idx_calls_tool_name (tool_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- observations recorded while a task ran.
CREATE TABLE IF NOT EXISTS trace_observations (
    observation_id   VARCHAR(64) NOT NULL,
    task_id          VARCHAR(64) NOT NULL,
    run_id           VARCHAR(64) NOT NULL,
    trace_id         VARCHAR(64) NOT NULL,
    observation_type VARCHAR(64) NOT NULL,
    content_summary  TEXT        NOT NULL,
    timestamp        DOUBLE      NOT NULL,
    created_at       TIMESTAMP   DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (observation_id),
    KEY idx_observations_task_id (task_id),
    KEY idx_observations_run_id (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- audit events (one row per API request), written by app/audit.py.
CREATE TABLE IF NOT EXISTS audit_events (
    event_id   BIGINT       NOT NULL AUTO_INCREMENT,
    ts         DOUBLE       NOT NULL,
    request_id VARCHAR(64)  NULL,
    key_id     VARCHAR(64)  NULL,
    tenant_id  VARCHAR(64)  NULL,
    caller     VARCHAR(128) NULL,
    method     VARCHAR(8)   NOT NULL,
    endpoint   VARCHAR(128) NOT NULL,
    status     VARCHAR(32)  NOT NULL,
    status_code INT         NOT NULL,
    latency_ms INT          NULL,
    decision   VARCHAR(32)  NULL,
    reason     VARCHAR(255) NULL,
    client_ip  VARCHAR(64)  NULL,
    detail     JSON         NULL,
    PRIMARY KEY (event_id),
    KEY idx_audit_tenant_ts (tenant_id, ts),
    KEY idx_audit_endpoint (endpoint),
    KEY idx_audit_ts (ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 用户反馈“有用 / 没用”。
-- 一个 run 只能有一条反馈：同一 run 重复提交按 `ON DUPLICATE KEY UPDATE` 覆盖
-- （以最后一次为准），所以 run_id 上建唯一键。
-- `tenant_id` / `key_id` 由服务端从认证上下文写入，请求体无法指定；按认证租户校验
-- run 归属（别的租户的 run 一律 404），readonly 角色也可以反馈。
CREATE TABLE IF NOT EXISTS feedback (
    feedback_id BIGINT       NOT NULL AUTO_INCREMENT,
    run_id      VARCHAR(64)  NOT NULL,
    tenant_id   VARCHAR(64)  NOT NULL,
    key_id      VARCHAR(64)  NULL,
    rating      VARCHAR(16)  NOT NULL,
    comment     VARCHAR(1000) NULL,
    ts          DOUBLE       NOT NULL,
    created_at  TIMESTAMP    DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (feedback_id),
    UNIQUE KEY uniq_feedback_run (run_id),
    KEY idx_feedback_tenant_ts (tenant_id, ts),
    KEY idx_feedback_rating (rating)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
