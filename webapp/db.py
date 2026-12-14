"""SQLite 数据访问（通用部署平台版）：泛型 CRUD + JSON 序列化 + 删除保护 + 审计 + 告警系统"""
import json
import re
import sqlite3
import threading
import time

from . import events

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    code TEXT UNIQUE NOT NULL,
    description TEXT DEFAULT '',
    git_org TEXT DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    name TEXT NOT NULL,
    image_name TEXT NOT NULL,
    service_name TEXT NOT NULL,
    docker_context TEXT DEFAULT '',
    dockerfile TEXT DEFAULT '',
    build_order TEXT DEFAULT '[]',
    nacos_groups TEXT DEFAULT '[]',
    dubbo_services TEXT DEFAULT '[]',
    snailjob_group TEXT DEFAULT '',
    health_url TEXT DEFAULT '',
    health_port INTEGER DEFAULT 0,
    log_error_keywords TEXT DEFAULT '[]',
    clear_log_dir TEXT DEFAULT '',
    git_repo TEXT DEFAULT '',
    git_branch TEXT DEFAULT '',
    git_pull_before_build INTEGER DEFAULT 0,
    git_tag_enabled INTEGER DEFAULT 1,
    -- 运行时专属配置（jar_service 等新策略使用；静态发布的标量列保持原样不做迁移）
    runtime_config TEXT DEFAULT '{}',
    enabled INTEGER DEFAULT 1,
    UNIQUE(project_id, name)
);
CREATE TABLE IF NOT EXISTS environments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    name TEXT NOT NULL,
    is_default INTEGER DEFAULT 0,
    registry TEXT DEFAULT '{}',
    nacos TEXT DEFAULT '{}',
    mysql_snailjob TEXT DEFAULT '{}',
    ssh TEXT DEFAULT '{}',
    build TEXT DEFAULT '{}',
    deploy TEXT DEFAULT '{}',
    docker_compose_path TEXT DEFAULT '',
    maven_profile TEXT DEFAULT '',
    monitor_enabled INTEGER DEFAULT 1,
    UNIQUE(project_id, name)
);
CREATE TABLE IF NOT EXISTS servers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host TEXT NOT NULL,
    -- ssh 系列列 NULL = 未配置（导出时继承环境级 ssh），显式值（含空串）才是覆盖
    ssh_port INTEGER,
    ssh_user TEXT,
    ssh_password TEXT,
    ssh_key_file TEXT,
    nacos_ip TEXT DEFAULT '',
    remark TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    UNIQUE(host)
);
CREATE TABLE IF NOT EXISTS env_servers (
    env_id INTEGER NOT NULL REFERENCES environments(id),
    server_id INTEGER NOT NULL REFERENCES servers(id),
    order_no INTEGER DEFAULT 0,
    PRIMARY KEY (env_id, server_id)
);
CREATE TABLE IF NOT EXISTS pipelines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    name TEXT NOT NULL,
    build_first INTEGER DEFAULT 1,
    stages TEXT DEFAULT '[]',
    UNIQUE(project_id, name)
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    must_change_password INTEGER DEFAULT 0,
    enabled INTEGER DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    type TEXT NOT NULL,
    ref_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    env TEXT DEFAULT '',
    version TEXT DEFAULT '',
    previous_version TEXT DEFAULT '',
    extra TEXT DEFAULT '',
    action TEXT DEFAULT 'deploy',
    status TEXT DEFAULT 'pending',
    log_file TEXT DEFAULT '',
    created_by INTEGER DEFAULT 0,
    started_at INTEGER,
    finished_at INTEGER
);
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER DEFAULT 0,
    username TEXT DEFAULT '',
    action TEXT NOT NULL,
    target_type TEXT DEFAULT '',
    target_id INTEGER DEFAULT 0,
    detail TEXT DEFAULT '{}',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS alert_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    metric_type TEXT NOT NULL DEFAULT 'metric',
    metric TEXT DEFAULT '',
    exclude_keyword TEXT DEFAULT '',
    compare TEXT DEFAULT '>',
    threshold REAL DEFAULT 0,
    duration_seconds INTEGER DEFAULT 0,
    scope TEXT DEFAULT '{"type":"all","ids":[]}',
    severity TEXT DEFAULT 'P2',
    channels TEXT DEFAULT '[]',
    escalation_interval INTEGER DEFAULT 30,
    enabled INTEGER DEFAULT 1,
    remark TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id INTEGER DEFAULT 0,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'firing',
    severity TEXT NOT NULL DEFAULT 'P2',
    subject TEXT NOT NULL,
    description TEXT DEFAULT '',
    target_info TEXT DEFAULT '{}',
    first_seen_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    ack_by TEXT DEFAULT '',
    ack_at INTEGER,
    resolved_by TEXT DEFAULT '',
    resolved_at INTEGER,
    resolved_type TEXT DEFAULT '',
    notify_count INTEGER DEFAULT 0,
    escalation_level INTEGER DEFAULT 0,
    escalation_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_alerts_active
    ON alerts(fingerprint) WHERE status != 'resolved';
CREATE TABLE IF NOT EXISTS alert_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    target TEXT DEFAULT '',
    payload TEXT DEFAULT '',
    ok INTEGER DEFAULT 0,
    detail TEXT DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS silence_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'one_time',
    start_at TEXT DEFAULT '0',
    end_at TEXT DEFAULT '0',
    weekdays TEXT DEFAULT '[]',
    scope TEXT DEFAULT '{"rules":[],"envs":[],"servers":[]}',
    enabled INTEGER DEFAULT 1,
    remark TEXT DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_settings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT UNIQUE NOT NULL,
    value TEXT DEFAULT '',
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS log_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    env TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL DEFAULT '',
    container TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    line_offset INTEGER NOT NULL DEFAULT 0,
    line_count INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL DEFAULT '',
    keywords TEXT DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_log_entries_env_svc_ts
    ON log_entries(env, service, ts, id);
CREATE TABLE IF NOT EXISTS log_scan_state (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    env TEXT NOT NULL DEFAULT '',
    server TEXT NOT NULL DEFAULT '',
    container TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL DEFAULT '',
    last_ts TEXT DEFAULT '',
    last_line INTEGER DEFAULT 0,
    file_date TEXT DEFAULT '',
    updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_log_scan_state_key
    ON log_scan_state(env, server, container);
CREATE VIRTUAL TABLE IF NOT EXISTS log_fts USING fts5(
    ts, env, service, content, content='log_entries', content_rowid='id'
);
CREATE TABLE IF NOT EXISTS scheduler_locks (
    name TEXT PRIMARY KEY,
    owner TEXT NOT NULL DEFAULT '',
    acquired_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS deploy_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    type TEXT NOT NULL DEFAULT 'once',
    name TEXT NOT NULL,
    ref_type TEXT DEFAULT 'project',
    ref_id INTEGER DEFAULT 0,
    env TEXT DEFAULT '',
    version TEXT DEFAULT '',
    previous_version TEXT DEFAULT '',
    extra TEXT DEFAULT '[]',
    schedule_at INTEGER DEFAULT 0,
    cron_expr TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    last_run_at INTEGER DEFAULT 0,
    next_run_at INTEGER DEFAULT 0,
    created_by INTEGER DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS release_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    start_at INTEGER NOT NULL,
    end_at INTEGER NOT NULL,
    block_level TEXT NOT NULL DEFAULT 'warn',
    scope TEXT DEFAULT '{"type":"all","ids":[]}',
    repeat_yearly INTEGER DEFAULT 0,
    created_by INTEGER DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS service_dependencies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    source_service TEXT NOT NULL,
    target_service TEXT NOT NULL,
    dep_type TEXT NOT NULL DEFAULT 'manual',
    created_at INTEGER NOT NULL,
    UNIQUE(project_id, source_service, target_service)
);
CREATE TABLE IF NOT EXISTS deployment_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    env TEXT NOT NULL DEFAULT '',
    task_id INTEGER DEFAULT 0,
    version TEXT DEFAULT '',
    image_versions TEXT DEFAULT '{}',
    nacos_config_hash TEXT DEFAULT '',
    env_vars_hash TEXT DEFAULT '',
    deployed_at INTEGER NOT NULL
);
-- 每主机当前版本缓存：权威状态在目标机的 CURRENT 链接与 .deploy_version，
-- 本表只用于页面展示与回滚目标选择，不作为发布决策的唯一依据
CREATE TABLE IF NOT EXISTS service_host_state (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    env TEXT NOT NULL DEFAULT '',
    service TEXT NOT NULL,
    host TEXT NOT NULL,
    current_version TEXT DEFAULT '',
    previous_version TEXT DEFAULT '',
    last_task_id INTEGER DEFAULT 0,
    updated_at INTEGER NOT NULL,
    UNIQUE(project_id, env, service, host)
);
CREATE TABLE IF NOT EXISTS canary_configs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    name TEXT NOT NULL,
    steps TEXT NOT NULL DEFAULT '[]',
    is_default INTEGER DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS response_time_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    env_id INTEGER NOT NULL DEFAULT 0,
    service TEXT NOT NULL DEFAULT '',
    host TEXT NOT NULL DEFAULT '',
    response_ms REAL NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rth_env_svc_ts
    ON response_time_history(env_id, service, created_at);
CREATE TABLE IF NOT EXISTS monitor_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    env_id INTEGER NOT NULL DEFAULT 0,
    host TEXT NOT NULL DEFAULT '',
    swap REAL,
    net_rx REAL,
    net_tx REAL,
    disk_read REAL,
    disk_write REAL,
    tcp_established INTEGER,
    tcp_time_wait INTEGER,
    tcp_close_wait INTEGER,
    restart_count INTEGER DEFAULT 0,
    uptime_hours REAL,
    docker_images_bytes INTEGER,
    docker_containers_bytes INTEGER,
    docker_volumes_bytes INTEGER,
    ssl_days REAL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ms_env_host_ts
    ON monitor_snapshots(env_id, host, created_at);
CREATE TABLE IF NOT EXISTS custom_monitors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    target TEXT NOT NULL,
    port INTEGER DEFAULT 443,
    expiry_at INTEGER,
    days_left REAL,
    warn_days INTEGER DEFAULT 0,
    severity TEXT DEFAULT '',
    channels TEXT DEFAULT '[]',
    enabled INTEGER DEFAULT 1,
    last_checked INTEGER,
    detail TEXT DEFAULT '{}',
    error TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    owner TEXT DEFAULT '',
    renewal_status TEXT DEFAULT '',
    tiered_thresholds TEXT DEFAULT '',
    probe_fail_count INTEGER DEFAULT 0,
    cert_fingerprint TEXT DEFAULT '',
    san_domains TEXT DEFAULT '[]',
    UNIQUE(type, target, port)
);
CREATE TABLE IF NOT EXISTS renewal_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    monitor_id INTEGER NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    operator TEXT DEFAULT '',
    detail TEXT DEFAULT '{}',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_renewal_logs_monitor
    ON renewal_logs(monitor_id, created_at);
CREATE TABLE IF NOT EXISTS agent_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'operation',
    project_id INTEGER DEFAULT 0,
    ref_type TEXT DEFAULT '',
    ref_id INTEGER DEFAULT 0,
    name TEXT DEFAULT '',
    env TEXT DEFAULT '',
    version TEXT DEFAULT '',
    previous_version TEXT DEFAULT '',
    intent TEXT DEFAULT '',
    plan TEXT DEFAULT '{}',
    session_id TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'awaiting_approval',
    task_id INTEGER DEFAULT 0,
    force_window INTEGER DEFAULT 0,
    created_by INTEGER DEFAULT 0,
    created_by_name TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    decided_by INTEGER DEFAULT 0,
    decided_by_name TEXT DEFAULT '',
    decided_at INTEGER,
    decision_note TEXT DEFAULT '',
    executed_at INTEGER,
    summary TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_status
    ON agent_runs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_agent_runs_task
    ON agent_runs(task_id);
CREATE TABLE IF NOT EXISTS agent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL DEFAULT 'default',
    role TEXT NOT NULL,
    content TEXT DEFAULT '',
    created_by INTEGER DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_messages_session
    ON agent_messages(session_id, id);
CREATE TABLE IF NOT EXISTS agent_advice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL DEFAULT '',
    ref_id INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    body TEXT DEFAULT '',
    evidence TEXT DEFAULT '{}',
    model TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    created_by INTEGER DEFAULT 0,
    created_by_name TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    status_at INTEGER,
    status_by TEXT DEFAULT '',
    action_ref TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_agent_advice_ref
    ON agent_advice(scope, ref_id, id);
CREATE TABLE IF NOT EXISTS agent_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    service TEXT DEFAULT '',
    env TEXT DEFAULT '',
    version TEXT DEFAULT '',
    symptom TEXT DEFAULT '',
    root_cause TEXT DEFAULT '',
    action TEXT DEFAULT '',
    result TEXT DEFAULT '',
    lesson TEXT DEFAULT '',
    tags TEXT DEFAULT '[]',
    source TEXT DEFAULT 'manual',
    advice_id INTEGER DEFAULT 0,
    created_by INTEGER DEFAULT 0,
    created_by_name TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_cases_svc
    ON agent_cases(service, created_at);
CREATE TABLE IF NOT EXISTS agent_digest_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sent_at INTEGER NOT NULL,
    ok_count INTEGER NOT NULL DEFAULT 0,
    total_count INTEGER NOT NULL DEFAULT 0,
    channels TEXT DEFAULT '',
    detail TEXT DEFAULT '',
    summary TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS agent_session_meta (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 0,
    title TEXT DEFAULT '',
    pinned INTEGER DEFAULT 0,
    updated_at INTEGER NOT NULL,
    UNIQUE(session_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_agent_session_meta_user
    ON agent_session_meta(user_id, session_id);
"""


# JSON 字段（读写时自动序列化/反序列化）
JSON_FIELDS = {
    "services": {"build_order", "nacos_groups", "dubbo_services",
                 "log_error_keywords", "runtime_config"},
    "environments": {"registry", "nacos", "mysql_snailjob", "ssh", "build", "deploy"},
    "pipelines": {"stages"},
    "alert_rules": {"scope", "channels"},
    "alerts": {"target_info"},
    "silence_windows": {"weekdays", "scope"},
    "tasks": {"extra"},
    "log_entries": {"keywords"},
    "deploy_schedules": {"extra"},
    "deployment_snapshots": {"image_versions"},
    "canary_configs": {"steps"},
    "custom_monitors": {"channels", "detail", "san_domains"},
    "release_windows": {"scope"},
    "renewal_logs": {"detail"},
    "agent_runs": {"plan"},
    "agent_advice": {"evidence"},
    "agent_cases": {"tags"},
}

# 表名白名单（泛型 CRUD 的标识符护栏，防 SQL 注入）
TABLES = frozenset(("projects", "services", "environments", "servers",
                    "env_servers", "pipelines", "users", "tasks", "audit_logs",
                    "alert_rules", "alerts", "alert_events",
                    "silence_windows", "platform_settings",
                    "log_entries", "log_scan_state", "scheduler_locks",
                    "deploy_schedules", "release_windows",
                    "service_dependencies", "deployment_snapshots",
                    "service_host_state",
                    "canary_configs",
                    "response_time_history", "monitor_snapshots",
                    "custom_monitors", "renewal_logs",
                    "agent_runs", "agent_messages", "agent_advice",
                    "agent_cases", "agent_digest_logs",
                    "agent_session_meta"))


def _check_table(table: str):
    if table not in TABLES:
        raise ValueError(f"非法表名: {table}")


def get_conn(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL 下并发读写（采集线程写 + 前端查询读）互不阻塞；
    # busy_timeout 避免多线程瞬时写冲突直接抛 SQLITE_BUSY
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(db_path: str):
    conn = get_conn(db_path)
    try:
        # auto_vacuum 仅能在建表前开启（对存量库无效，需 scripts/db_vacuum.py
        # 重建生效）：新库直接启用增量回收，配合 FTS 维护控制膨胀
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        # WAL 为数据库级持久设置（写入库文件头），初始化时开启一次即可
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


def _migrate(conn):
    """存量库结构迁移（幂等）：services 补日志相关列，tasks 补列，log_entries 补 content 列等。
    services 加列先于其余迁移执行，避免提前 return 跳过加列。"""
    srv_cols = {r["name"] for r in conn.execute("PRAGMA table_info(services)")}
    if "log_retention_days" not in srv_cols:
        conn.execute("ALTER TABLE services ADD COLUMN log_retention_days INTEGER")
    if "log_collect_interval" not in srv_cols:
        conn.execute("ALTER TABLE services ADD COLUMN log_collect_interval INTEGER")
    task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
    # tasks 补列顺序：先加被引用列（extra/action 的 UPDATE 依赖 extra），再加其余列
    if "project_id" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN project_id INTEGER DEFAULT 0")
    if "ref_id" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN ref_id INTEGER DEFAULT 0")
    if "created_by" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN created_by INTEGER DEFAULT 0")
    if "extra" not in task_cols:
        # 任务运行参数（--skip-build/--rollback/--auto-version）持久化，供重新运行恢复
        conn.execute("ALTER TABLE tasks ADD COLUMN extra TEXT DEFAULT ''")
    if "action" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN action TEXT DEFAULT 'deploy'")
        # 存量数据：extra 含 --rollback 的记录回填为 rollback（extra 列必须先加好）
        conn.execute("UPDATE tasks SET action='rollback' WHERE extra LIKE '%--rollback%'")
    # log_entries 补 content 列（FTS5 外部内容模式要求内容表有 content 列）
    log_cols = {r["name"] for r in conn.execute("PRAGMA table_info(log_entries)")}
    if "content" not in log_cols:
        conn.execute("ALTER TABLE log_entries ADD COLUMN content TEXT NOT NULL DEFAULT ''")
    # alert_rules 补 exclude_keyword 列（日志关键词排除规则）
    ar_cols = {r["name"] for r in conn.execute("PRAGMA table_info(alert_rules)")}
    if "exclude_keyword" not in ar_cols:
        conn.execute("ALTER TABLE alert_rules ADD COLUMN exclude_keyword TEXT DEFAULT ''")
    # services 表新增 git_branch / git_pull_before_build 列（构建前 Git 操作）
    srv_cols_now = {r["name"] for r in conn.execute("PRAGMA table_info(services)")}
    if "git_branch" not in srv_cols_now:
        conn.execute("ALTER TABLE services ADD COLUMN git_branch TEXT DEFAULT ''")
    if "git_pull_before_build" not in srv_cols_now:
        conn.execute("ALTER TABLE services ADD COLUMN git_pull_before_build INTEGER DEFAULT 0")
    # services 表新增 git_tag_enabled 列（发布成功后是否打 Git Tag，默认开启）
    if "git_tag_enabled" not in srv_cols_now:
        conn.execute("ALTER TABLE services ADD COLUMN git_tag_enabled INTEGER DEFAULT 1")
    # servers 表 role 列已废弃（发布顺序由 env_servers.order_no 决定），存量库删除该列
    srv_cols_now2 = {r["name"] for r in conn.execute("PRAGMA table_info(servers)")}
    if "role" in srv_cols_now2:
        conn.execute("ALTER TABLE servers DROP COLUMN role")
    # services 表新增 build_type 列（构建类型：maven / frontend）
    srv_cols_now3 = {r["name"] for r in conn.execute("PRAGMA table_info(services)")}
    if "build_type" not in srv_cols_now3:
        conn.execute("ALTER TABLE services ADD COLUMN build_type TEXT DEFAULT 'maven'")
    # services 表补静态发布列（deploy_mode=static_archive 专属；存量库幂等加列）：
    # 发布方式路由 + 1Panel 站点目录约定（策略层字段名与 projects.yaml 保持一致）
    if "deploy_mode" not in srv_cols_now3:
        conn.execute("ALTER TABLE services ADD COLUMN deploy_mode TEXT DEFAULT 'container'")
    for col, default in (("site_root", "''"), ("backup_dir", "''"), ("static_dist_dir", "''"),
                         ("zip_prefix", "''"), ("entry_file", "''"), ("file_mode", "''")):
        # 逐列实时复查：存量库可能已含部分新列（半升级状态），重复 ALTER 会报错
        live_cols = {r["name"] for r in conn.execute("PRAGMA table_info(services)")}
        if col not in live_cols:
            conn.execute(f"ALTER TABLE services ADD COLUMN {col} TEXT DEFAULT {default}")
    # release_windows 补 scope 列（作用域配置，与 alert_rules.scope 同构）
    rw_cols = {r["name"] for r in conn.execute("PRAGMA table_info(release_windows)")}
    if "scope" not in rw_cols:
        conn.execute("ALTER TABLE release_windows ADD COLUMN scope TEXT DEFAULT '{\"type\":\"all\",\"ids\":[]}'")
        # 存量数据迁移：project_id > 0 的记录转为 project 作用域
        for row in conn.execute("SELECT id, project_id FROM release_windows").fetchall():
            if row["project_id"] > 0:
                s = json.dumps({"type": "project", "ids": [row["project_id"]]})
            else:
                s = json.dumps({"type": "all", "ids": []})
            conn.execute("UPDATE release_windows SET scope=? WHERE id=?", (s, row["id"]))
    # agent_session_meta 补 pinned 列（会话置顶；存量库幂等加列）
    asm_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_session_meta)")}
    if "pinned" not in asm_cols:
        conn.execute("ALTER TABLE agent_session_meta ADD COLUMN pinned INTEGER DEFAULT 0")
    # custom_monitors 补列（owner / renewal_status / tiered_thresholds / probe_fail_count / cert_fingerprint / san_domains）
    cm_cols = {r["name"] for r in conn.execute("PRAGMA table_info(custom_monitors)")}
    if "owner" not in cm_cols:
        conn.execute("ALTER TABLE custom_monitors ADD COLUMN owner TEXT DEFAULT ''")
    if "renewal_status" not in cm_cols:
        conn.execute("ALTER TABLE custom_monitors ADD COLUMN renewal_status TEXT DEFAULT ''")
    if "tiered_thresholds" not in cm_cols:
        conn.execute("ALTER TABLE custom_monitors ADD COLUMN tiered_thresholds TEXT DEFAULT ''")
    if "probe_fail_count" not in cm_cols:
        conn.execute("ALTER TABLE custom_monitors ADD COLUMN probe_fail_count INTEGER DEFAULT 0")
    if "cert_fingerprint" not in cm_cols:
        conn.execute("ALTER TABLE custom_monitors ADD COLUMN cert_fingerprint TEXT DEFAULT ''")
    if "san_domains" not in cm_cols:
        conn.execute("ALTER TABLE custom_monitors ADD COLUMN san_domains TEXT DEFAULT '[]'")
    # renewal_logs 表（新建库已在 SCHEMA 创建，存量库需补建）
    tbl_exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='renewal_logs'"
    ).fetchone()
    if not tbl_exists:
        conn.execute("""CREATE TABLE renewal_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            monitor_id INTEGER NOT NULL,
            action TEXT NOT NULL DEFAULT '',
            operator TEXT DEFAULT '',
            detail TEXT DEFAULT '{}',
            created_at INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX idx_renewal_logs_monitor ON renewal_logs(monitor_id, created_at)")
    # log_scan_state 补 file_date 列（日志采集跨日重置文件级行偏移基准）
    lsc_cols = {r["name"] for r in conn.execute("PRAGMA table_info(log_scan_state)")}
    if "file_date" not in lsc_cols:
        conn.execute("ALTER TABLE log_scan_state ADD COLUMN file_date TEXT DEFAULT ''")
    # agent_advice 补生命周期列（pending/adopted/dismissed 状态机，采纳关联对象）
    adv_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_advice)")}
    if "status" not in adv_cols:
        conn.execute("ALTER TABLE agent_advice ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
    if "status_at" not in adv_cols:
        conn.execute("ALTER TABLE agent_advice ADD COLUMN status_at INTEGER")
    if "status_by" not in adv_cols:
        conn.execute("ALTER TABLE agent_advice ADD COLUMN status_by TEXT DEFAULT ''")
    if "action_ref" not in adv_cols:
        conn.execute("ALTER TABLE agent_advice ADD COLUMN action_ref TEXT DEFAULT ''")
    # agent_digest_logs 表（新建库已在 SCHEMA 创建，存量库需补建）
    dlog_exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='agent_digest_logs'"
    ).fetchone()
    if not dlog_exists:
        conn.execute("""CREATE TABLE agent_digest_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sent_at INTEGER NOT NULL,
            ok_count INTEGER NOT NULL DEFAULT 0,
            total_count INTEGER NOT NULL DEFAULT 0,
            channels TEXT DEFAULT '',
            detail TEXT DEFAULT '',
            summary TEXT DEFAULT ''
        )""")
    # agent_session_meta 表（会话重命名元数据，存量库需补建）
    smeta_exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='agent_session_meta'"
    ).fetchone()
    if not smeta_exists:
        conn.execute("""CREATE TABLE agent_session_meta (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            user_id INTEGER NOT NULL DEFAULT 0,
            title TEXT DEFAULT '',
            updated_at INTEGER NOT NULL,
            UNIQUE(session_id, user_id)
        )""")
        conn.execute("CREATE INDEX idx_agent_session_meta_user "
                     "ON agent_session_meta(user_id, session_id)")
    # agent_runs 补 session_id 列（发起审批单的对话会话，供执行终态回写会话消息）
    run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_runs)")}
    if "session_id" not in run_cols:
        conn.execute("ALTER TABLE agent_runs ADD COLUMN session_id TEXT DEFAULT ''")
    # services 补 runtime_config 列：新发布方式（jar_service）的策略专属配置收敛为一个
    # JSON 列，避免继续为每种方式加标量列；存量行补默认空对象，策略侧按缺省值兜底
    srv_cols_now = {r["name"] for r in conn.execute("PRAGMA table_info(services)")}
    if "runtime_config" not in srv_cols_now:
        conn.execute("ALTER TABLE services ADD COLUMN runtime_config TEXT DEFAULT '{}'")


def _serialize(table: str, fields: dict) -> dict:
    out = dict(fields)
    for k in JSON_FIELDS.get(table, set()):
        if k in out and not isinstance(out[k], str):
            out[k] = json.dumps(out[k], ensure_ascii=False)
    return out


def _deserialize(table: str, row: dict) -> dict:
    out = dict(row)
    for k in JSON_FIELDS.get(table, set()):
        if k in out and out[k]:
            try:
                out[k] = json.loads(out[k])
            except (TypeError, ValueError):
                pass
    return out


# ---------- 泛型 CRUD ----------

def get_record(db_path: str, table: str, record_id: int):
    _check_table(table)
    conn = get_conn(db_path)
    try:
        row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (record_id,)).fetchone()
        return _deserialize(table, dict(row)) if row else None
    finally:
        conn.close()


_ORDER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\s+(?:ASC|DESC))?$")


def list_records(db_path: str, table: str, where: str = "", params: tuple = (),
                 order: str = "id"):
    _check_table(table)
    # order 拼接前白名单校验：仅允许单列名 + 可选 ASC/DESC，防 SQL 注入
    if not _ORDER_RE.match(order or ""):
        order = "id"
    conn = get_conn(db_path)
    try:
        sql = f"SELECT * FROM {table}"
        if where:
            sql += f" WHERE {where}"
        sql += f" ORDER BY {order}"
        rows = conn.execute(sql, params).fetchall()
        return [_deserialize(table, dict(r)) for r in rows]
    finally:
        conn.close()


def create_record(db_path: str, table: str, fields: dict) -> int:
    _check_table(table)
    fields = _serialize(table, fields)
    cols = ", ".join(fields.keys())
    marks = ", ".join("?" * len(fields))
    conn = get_conn(db_path)
    try:
        cur = conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                           tuple(fields.values()))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


# 状态流转 → 实时主题映射：凡经 update_record 写 status 且前端需即时感知的表都在此登记。
# 单一漏斗的目的在于：Web route / Agent 工具 / 后台引擎 / 调度器四类写通道共用
# 同一处埋点，既不会漏埋（如在 5 个 route 处理器各自 publish）也不会双发。
_STATUS_TOPICS = {"alerts": "alerts", "agent_runs": "agent", "agent_advice": "agent"}


def update_record(db_path: str, table: str, record_id: int, fields: dict) -> bool:
    _check_table(table)
    fields = _serialize(table, fields)
    if not fields:
        return False
    sets = ", ".join(f"{k}=?" for k in fields)
    conn = get_conn(db_path)
    try:
        cur = conn.execute(f"UPDATE {table} SET {sets} WHERE id=?",
                           tuple(fields.values()) + (record_id,))
        conn.commit()
        ok = cur.rowcount > 0
    finally:
        conn.close()
    # 状态变更事件（见 _STATUS_TOPICS）：只在 status 字段写入且确实更新成功时推，
    # 避开同指纹告警每轮只刷 last_seen_at 造成的事件风暴
    topic = _STATUS_TOPICS.get(table)
    if ok and topic and "status" in fields:
        events.publish(topic, {"table": table, "id": record_id,
                               "status": fields["status"]})
    return ok


# ---------- 删除保护 ----------

def delete_project(db_path: str, project_id: int) -> tuple:
    """返回 (ok, message)；项目下有服务/流水线/环境时禁止删除"""
    conn = get_conn(db_path)
    try:
        for table in ("services", "pipelines", "environments"):
            n = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE project_id=?",
                             (project_id,)).fetchone()[0]
            if n:
                return False, f"项目下仍有 {n} 个{table}，请先删除"
        conn.execute("DELETE FROM tasks WHERE project_id=?", (project_id,))
        conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
        conn.commit()
        return True, ""
    finally:
        conn.close()


def delete_environment(db_path: str, env_id: int) -> tuple:
    conn = get_conn(db_path)
    try:
        n = conn.execute("SELECT COUNT(*) FROM env_servers WHERE env_id=?",
                         (env_id,)).fetchone()[0]
        if n:
            return False, f"环境仍绑定 {n} 台服务器，请先解绑"
        # 注：tasks.env 存环境名而非环境 id，历史任务不阻止环境删除
        conn.execute("DELETE FROM environments WHERE id=?", (env_id,))
        conn.commit()
        return True, ""
    finally:
        conn.close()


def delete_server(db_path: str, server_id: int) -> tuple:
    conn = get_conn(db_path)
    try:
        n = conn.execute("SELECT COUNT(*) FROM env_servers WHERE server_id=?",
                         (server_id,)).fetchone()[0]
        if n:
            return False, f"服务器被 {n} 个环境引用，请先解绑"
        conn.execute("DELETE FROM servers WHERE id=?", (server_id,))
        conn.commit()
        return True, ""
    finally:
        conn.close()


def delete_record(db_path: str, table: str, record_id: int) -> bool:
    """泛型删除（users/services/pipelines 等无删除保护的简单表）；返回是否删除了记录"""
    _check_table(table)
    conn = get_conn(db_path)
    try:
        cur = conn.execute(f"DELETE FROM {table} WHERE id=?", (record_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------- 域查询 ----------

def list_services(db_path: str, project_id: int, enabled_only: bool = False) -> list:
    where = "project_id=?"
    params = [project_id]
    if enabled_only:
        where += " AND enabled=1"
    return list_records(db_path, "services", where, tuple(params), "id")


def list_environments(db_path: str, project_id: int) -> list:
    return list_records(db_path, "environments", "project_id=?", (project_id,), "id")


def list_pipelines(db_path: str, project_id: int) -> list:
    return list_records(db_path, "pipelines", "project_id=?", (project_id,), "id")


def get_service_by_name(db_path: str, project_id: int, name: str):
    rows = list_records(db_path, "services", "project_id=? AND name=?",
                        (project_id, name))
    return rows[0] if rows else None


def get_pipeline_by_name(db_path: str, project_id: int, name: str):
    rows = list_records(db_path, "pipelines", "project_id=? AND name=?",
                        (project_id, name))
    return rows[0] if rows else None


def save_environment(db_path: str, project_id: int, fields: dict,
                     env_id: int = None, make_default: bool = False) -> int:
    """新建/更新环境，并在同一事务内切换「默认环境」标记。

    env_id=None 表示新建，否则更新（须属于 project_id）。
    make_default=True 时清除同项目其它默认并置目标为默认。
    任一步失败整体回滚，避免出现「旧默认已取消、新默认未写入」的中间态。
    """
    fields = _serialize("environments", dict(fields or {}))
    conn = get_conn(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if env_id is None:
            fields.setdefault("project_id", project_id)
            fields.setdefault("is_default", 1 if make_default else 0)
            cols = ", ".join(fields.keys())
            marks = ", ".join("?" * len(fields))
            cur = conn.execute(
                f"INSERT INTO environments ({cols}) VALUES ({marks})",
                tuple(fields.values()))
            eid = cur.lastrowid
        else:
            row = conn.execute(
                "SELECT id FROM environments WHERE id=? AND project_id=?",
                (env_id, project_id)).fetchone()
            if not row:
                raise ValueError("环境不存在或不属于该项目")
            if fields:
                sets = ", ".join(f"{k}=?" for k in fields)
                conn.execute(f"UPDATE environments SET {sets} WHERE id=?",
                             tuple(fields.values()) + (env_id,))
            eid = env_id
        if make_default:
            conn.execute(
                "UPDATE environments SET is_default=0 "
                "WHERE project_id=? AND id<>?", (project_id, eid))
            conn.execute("UPDATE environments SET is_default=1 WHERE id=?",
                         (eid,))
        conn.commit()
        return eid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_env_by_name(db_path: str, project_id: int, name: str):
    rows = list_records(db_path, "environments", "project_id=? AND name=?",
                        (project_id, name))
    return rows[0] if rows else None


def get_default_env(db_path: str, project_id: int):
    rows = list_records(db_path, "environments",
                        "project_id=? AND is_default=1", (project_id,))
    if rows:
        return rows[0]
    rows = list_records(db_path, "environments", "project_id=?", (project_id,))
    return rows[0] if rows else None


def list_env_servers(db_path: str, env_id: int) -> list:
    """环境绑定的服务器（按 order_no 排序），每个元素含 server 字段 + order_no"""
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT s.*, es.order_no FROM servers s "
            "JOIN env_servers es ON es.server_id=s.id "
            "WHERE es.env_id=? AND s.enabled=1 ORDER BY es.order_no",
            (env_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_server_envs(db_path: str, server_id: int) -> list:
    """服务器绑定的环境（按 order_no 排序）；供连接测试回退环境级 ssh 配置"""
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT e.* FROM environments e "
            "JOIN env_servers es ON es.env_id=e.id "
            "WHERE es.server_id=? ORDER BY es.order_no",
            (server_id,)).fetchall()
        return [_deserialize("environments", dict(r)) for r in rows]
    finally:
        conn.close()


def bind_server(db_path: str, env_id: int, server_id: int, order_no: int = 0):
    conn = get_conn(db_path)
    try:
        conn.execute("INSERT OR REPLACE INTO env_servers (env_id,server_id,order_no) "
                     "VALUES (?,?,?)", (env_id, server_id, order_no))
        conn.commit()
    finally:
        conn.close()


def unbind_server(db_path: str, env_id: int, server_id: int):
    conn = get_conn(db_path)
    try:
        conn.execute("DELETE FROM env_servers WHERE env_id=? AND server_id=?",
                     (env_id, server_id))
        conn.commit()
    finally:
        conn.close()


def reorder_env_servers(db_path: str, env_id: int, server_ids: list) -> None:
    """批量重排环境绑定顺序，单事务提交（避免逐条 commit 的部分重排）"""
    conn = get_conn(db_path)
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO env_servers (env_id,server_id,order_no) "
            "VALUES (?,?,?)",
            [(env_id, sid, idx) for idx, sid in enumerate(server_ids)])
        conn.commit()
    finally:
        conn.close()


# ---------- 任务 ----------

# 活动状态：处于队列或执行中，占用其发布目标
_ACTIVE_TASK_STATUSES = ("pending", "running")
# 检查与插入必须同进程原子：提交方既有 Web 多线程也有调度/Agent 后台线程，
# 分开读写会让"连点两次"的两个请求同时通过检查。平台按单实例部署
# （日志目录、调度锁都以此为前提），进程内互斥量即足够，不必引入库级锁表。
_create_task_lock = threading.Lock()


class ActiveTaskConflict(Exception):
    """目标已有活动任务时拒绝再建任务；conflict 为占用方任务摘要，供入口回显"""

    def __init__(self, conflict: dict):
        self.conflict = conflict
        super().__init__(describe_active_task(conflict))


def describe_active_task(conflict: dict) -> str:
    """占用方的一句话说明：各入口（409 / 调度日志 / Agent 拒单）共用同一措辞"""
    return (f"「{conflict.get('name', '')}」已有活动任务 "
            f"#{conflict.get('task_id')}（状态 {conflict.get('status')}），"
            f"请等其结束或先终止该任务")


# 任务 type 中以单个服务为目标的取值：定时计划的 ref_type=service
# 会原样写入任务 type，与手工发布/重启指向同一个目标
_SERVICE_LEVEL_TYPES = ("project", "restart", "service")


def task_service_ids(db_path: str, type_: str, ref_id: int) -> list:
    """任务涉及的服务 ID（去重保序）：单服务类型取自身，流水线取全部成员。

    非服务级 type 返回空表——调用方据此判断"不知道它动了谁"，不得当成"没动任何人"。
    """
    if type_ in _SERVICE_LEVEL_TYPES:
        return [ref_id]
    if type_ == "pipeline":
        ids = []
        pl = get_record(db_path, "pipelines", ref_id)
        for stage in (pl.get("stages") if pl else None) or []:
            if not isinstance(stage, dict):
                continue
            for svc in stage.get("services") or []:
                sid = svc.get("service_id") if isinstance(svc, dict) else None
                if sid and sid not in ids:
                    ids.append(sid)
        return ids
    return []


def task_target_keys(db_path: str, type_: str, ref_id: int) -> set:
    """任务的目标互斥键：发布(project)/重启(restart)/计划发布(service) 占用其服务，
    流水线(pipeline) 占用自身及其成员服务（含同一服务的两条流水线不得并发）。

    其余取值（历史遗留 type、测试构造）落在 "{type}:{ref_id}" 自有命名空间：
    同 type 同目标之间互斥，但不与服务/流水线键空间相互占用。
    """
    if type_ in _SERVICE_LEVEL_TYPES:
        return {f"service:{ref_id}"}
    if type_ == "pipeline":
        keys = {f"pipeline:{ref_id}"}
        keys.update(f"service:{sid}" for sid in task_service_ids(db_path, type_, ref_id))
        return keys
    return {f"{type_}:{ref_id}"}


def find_active_task(db_path: str, project_id: int, type_: str, ref_id: int,
                     env: str):
    """返回与目标冲突的活动任务摘要（dict），无冲突返回 None"""
    keys = task_target_keys(db_path, type_, ref_id)
    marks = ",".join("?" * len(_ACTIVE_TASK_STATUSES))
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            f"SELECT id, type, ref_id, name, env, status FROM tasks "
            f"WHERE project_id=? AND env=? AND status IN ({marks}) ORDER BY id",
            (project_id, env or "", *_ACTIVE_TASK_STATUSES)).fetchall()
    finally:
        conn.close()
    for row in rows:
        r = dict(row)
        if keys & task_target_keys(db_path, r["type"], r["ref_id"]):
            return {"task_id": r["id"], "type": r["type"], "ref_id": r["ref_id"],
                    "name": r["name"], "env": r["env"], "status": r["status"]}
    return None


def list_server_active_tasks(db_path: str, server_id: int) -> list:
    """服务器绑定环境内的全部活动任务；整机级操作（如 journal vacuum）判定用"""
    envs = list_server_envs(db_path, server_id)
    if not envs:
        return []
    marks = ",".join("?" * len(_ACTIVE_TASK_STATUSES))
    out = []
    conn = get_conn(db_path)
    try:
        for env in envs:
            rows = conn.execute(
                f"SELECT id, project_id, type, ref_id, name, env, status "
                f"FROM tasks WHERE project_id=? AND env=? "
                f"AND status IN ({marks}) ORDER BY id",
                (env["project_id"], env["name"],
                 *_ACTIVE_TASK_STATUSES)).fetchall()
            out.extend(dict(r) for r in rows)
    finally:
        conn.close()
    return out


def create_task(db_path: str, project_id: int, type_: str, ref_id: int, name: str,
                env: str, version: str, previous_version: str, created_by: int,
                extra: list = None, action: str = 'deploy') -> int:
    # started_at 不在此处写入：pending 即计时会把排队时长计入执行耗时，
    # 统计失真；由 task_manager 在任务真正启动（status=running）时落库
    fields = dict(project_id=project_id, type=type_, ref_id=ref_id, name=name,
                  env=env, version=version, previous_version=previous_version,
                  extra=extra or [], action=action, status="pending",
                  created_by=created_by)
    with _create_task_lock:
        conflict = find_active_task(db_path, project_id, type_, ref_id, env)
        if conflict:
            raise ActiveTaskConflict(conflict)
        task_id = create_record(db_path, "tasks", fields)
    # 新建任务也推 events：列表页靠它即时看到排队项（状态流转只覆盖已有任务）；
    # 全部创建入口（Web/CLI/Agent/调度/webhook）均经本函数，一处即收口
    events.publish("tasks", {"task_id": task_id, "status": "pending",
                             "event": "created"})
    return task_id


def update_task(db_path: str, task_id: int, **fields) -> bool:
    """白名单字段更新；返回是否更新成功"""
    allowed = {"status", "log_file", "started_at", "finished_at", "version", "previous_version"}
    ok = update_record(db_path, "tasks", task_id, {k: v for k, v in fields.items()
                                                   if k in allowed})
    if ok and "status" in fields:
        # 任务状态流转是发布/重启进度的唯一信号源（所有写路径都过本函数），
        # 只推状态变更不推日志追加，避开高频写放大
        events.publish("tasks", {"task_id": task_id, "status": fields["status"]})
    return ok


def list_tasks(db_path: str, project_id: int = None, limit: int = 100) -> list:
    conn = get_conn(db_path)
    try:
        if project_id:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE project_id=? ORDER BY id DESC LIMIT ?",
                (project_id, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT ?",
                                (limit,)).fetchall()
        return [_deserialize("tasks", dict(r)) for r in rows]
    finally:
        conn.close()


def get_task(db_path: str, task_id: int):
    return get_record(db_path, "tasks", task_id)


def delete_task(db_path: str, task_id: int) -> tuple:
    """删除已完成的任务及其日志文件；返回 (ok, message)"""
    conn = get_conn(db_path)
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return False, "任务不存在"
        if dict(row)["status"] in ("running", "pending"):
            return False, "运行中或等待中的任务不能删除"
        log_file = dict(row).get("log_file", "")
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        conn.commit()
    finally:
        conn.close()
    import os
    if log_file:
        try:
            os.remove(log_file)
        except OSError:
            pass
    return True, ""


# ---------- 审计 ----------

def create_audit(db_path: str, user_id: int, username: str, action: str,
                 target_type: str = "", target_id: int = 0, detail: dict = None):
    create_record(db_path, "audit_logs", dict(
        user_id=user_id, username=username, action=action,
        target_type=target_type, target_id=target_id,
        detail=json.dumps(detail or {}, ensure_ascii=False),
        created_at=int(time.time())))


def list_audit_logs(db_path: str, limit: int = 100) -> list:
    conn = get_conn(db_path)
    try:
        rows = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?",
                            (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_audit_logs_paged(db_path: str, page: int = 1, page_size: int = 20) -> tuple:
    """返回 (rows, total)；page 从 1 开始"""
    conn = get_conn(db_path)
    try:
        total = conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0]
        offset = (page - 1) * page_size
        rows = conn.execute(
            "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ? OFFSET ?",
            (page_size, offset)).fetchall()
        return [dict(r) for r in rows], total
    finally:
        conn.close()


# ---------- 用户 ----------

def get_user_by_name(db_path: str, username: str):
    rows = list_records(db_path, "users", "username=?", (username,))
    return rows[0] if rows else None


def list_users(db_path: str) -> list:
    return list_records(db_path, "users", "", (), "id")


def project_count(db_path: str) -> int:
    conn = get_conn(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]
    finally:
        conn.close()


# ---------- 监控时序数据 ----------

_rth_last_cleanup = 0.0  # response_time 过期清理上次执行时间（节流用）


def save_response_time(db_path: str, env_id: int, service: str,
                       host: str, response_ms: float, ok: bool):
    """持久化健康检查响应时间（保留 7 天，过期清理每 10 分钟至多一次）

    原实现每次写入都执行全表 DELETE（健康检查每 30s × 服务数 × 环境
    → 高频扫描写放大）；改为每次插入 + 至多每 600s 清理一次过期行。
    """
    global _rth_last_cleanup
    now = int(time.time())
    conn = get_conn(db_path)
    try:
        conn.execute(
            "INSERT INTO response_time_history"
            " (env_id, service, host, response_ms, ok, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (env_id, service, host, response_ms, int(ok), now))
        if now - _rth_last_cleanup >= 600:
            conn.execute(
                "DELETE FROM response_time_history WHERE created_at < ?",
                (now - 7 * 86400,))
            _rth_last_cleanup = now
        conn.commit()
    finally:
        conn.close()


def get_response_time_history(db_path: str, env_id: int = None,
                            service: str = None, hours: int = 24) -> list:
    """查询响应时间历史（默认最近 24h）"""
    since = int(time.time()) - hours * 3600
    where_parts = ["created_at >= ?"]
    params = [since]
    if env_id:
        where_parts.append("env_id = ?")
        params.append(env_id)
    if service:
        where_parts.append("service = ?")
        params.append(service)
    where = " AND ".join(where_parts)
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            f"SELECT * FROM response_time_history WHERE {where}"
            " ORDER BY created_at DESC LIMIT 500", params).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def save_monitor_snapshot(db_path: str, env_id: int, host: str, data: dict):
    """保存一轮监控快照（新指标：swap/network/diskio/tcp/restart/docker_df/ssl）"""
    now = int(time.time())
    # 从嵌套的 container_status 中聚合 restart_count（总和）和 uptime_hours（最小值）
    cs = data.get("container_status") or {}
    total_restarts = sum(c.get("restart_count", 0) for c in cs.values())
    uptimes = [c.get("uptime_hours", -1) for c in cs.values() if c.get("uptime_hours", -1) >= 0]
    min_uptime = min(uptimes) if uptimes else None
    conn = get_conn(db_path)
    try:
        conn.execute(
            "INSERT INTO monitor_snapshots"
            " (env_id, host, swap, net_rx, net_tx, disk_read, disk_write,"
            " tcp_established, tcp_time_wait, tcp_close_wait,"
            " restart_count, uptime_hours,"
            " docker_images_bytes, docker_containers_bytes, docker_volumes_bytes,"
            " ssl_days, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (env_id, host,
             data.get("swap"), data.get("net_rx"), data.get("net_tx"),
             data.get("disk_read"), data.get("disk_write"),
             data.get("tcp", {}).get("ESTABLISHED"),
             data.get("tcp", {}).get("TIME_WAIT"),
             data.get("tcp", {}).get("CLOSE_WAIT"),
             total_restarts, min_uptime,
             data.get("docker_df", {}).get("images"),
             data.get("docker_df", {}).get("containers"),
             data.get("docker_df", {}).get("volumes"),
             data.get("ssl_days"), now))
        # 保留 3 天
        conn.execute(
            "DELETE FROM monitor_snapshots WHERE created_at < ?",
            (now - 3 * 86400,))
        conn.commit()
    finally:
        conn.close()


def get_monitor_latest(db_path: str, env_id: int = None,
                       hours: int = 24) -> list:
    """查询最新监控快照（每个 host 取最新一条）"""
    since = int(time.time()) - hours * 3600
    conn = get_conn(db_path)
    try:
        if env_id:
            rows = conn.execute(
                "SELECT m.* FROM monitor_snapshots m"
                " INNER JOIN ("
                "   SELECT host, MAX(created_at) AS max_ts"
                "   FROM monitor_snapshots WHERE created_at >= ? AND env_id = ?"
                "   GROUP BY host"
                ") t ON m.host = t.host AND m.created_at = t.max_ts"
                " ORDER BY m.host", (since, env_id)).fetchall()
        else:
            rows = conn.execute(
                "SELECT m.* FROM monitor_snapshots m"
                " INNER JOIN ("
                "   SELECT host, MAX(created_at) AS max_ts"
                "   FROM monitor_snapshots WHERE created_at >= ?"
                "   GROUP BY host"
                ") t ON m.host = t.host AND m.created_at = t.max_ts"
                " ORDER BY m.host", (since,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------- 续期日志 ----------

def create_renewal_log(db_path: str, monitor_id: int, action: str,
                       operator: str = "", detail: dict = None) -> int:
    return create_record(db_path, "renewal_logs", dict(
        monitor_id=monitor_id, action=action, operator=operator,
        detail=json.dumps(detail or {}, ensure_ascii=False),
        created_at=int(time.time())))


def list_renewal_logs(db_path: str, monitor_id: int = None,
                      limit: int = 50) -> list:
    where = ""
    params = ()
    if monitor_id:
        where = "monitor_id=?"
        params = (monitor_id,)
    return list_records(db_path, "renewal_logs", where, params, "id DESC")[:limit]


# ---------- 批量操作 ----------

def batch_update_monitors(db_path: str, ids: list, fields: dict) -> int:
    """批量更新监控项字段，返回受影响行数"""
    if not ids or not fields:
        return 0
    fields = {k: v for k, v in fields.items()
              if k in ("enabled", "warn_days", "severity", "owner",
                       "renewal_status")}
    if not fields:
        return 0
    fields["updated_at"] = int(time.time())
    fields = _serialize("custom_monitors", fields)
    sets = ", ".join(f"{k}=?" for k in fields)
    vals = tuple(fields.values())
    conn = get_conn(db_path)
    try:
        placeholders = ",".join("?" * len(ids))
        cur = conn.execute(
            f"UPDATE custom_monitors SET {sets} WHERE id IN ({placeholders})",
            vals + tuple(ids))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def upsert_host_state(db_path: str, project_id: int, env: str, service: str,
                      host: str, current_version: str,
                      previous_version: str, last_task_id: int = 0) -> None:
    """回写单台主机的当前/上一版本（发布或回滚成功后调用，失败不抛给调用方）"""
    conn = get_conn(db_path)
    try:
        conn.execute(
            "INSERT INTO service_host_state "
            "(project_id, env, service, host, current_version, previous_version, "
            " last_task_id, updated_at) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(project_id, env, service, host) DO UPDATE SET "
            "current_version=excluded.current_version, "
            "previous_version=excluded.previous_version, "
            "last_task_id=excluded.last_task_id, updated_at=excluded.updated_at",
            (project_id, env or "", service, host, current_version or "",
             previous_version or "", int(last_task_id or 0), int(time.time())))
        conn.commit()
    finally:
        conn.close()


def record_host_state_live(db_path: str, project_id: int, env: str, service: str,
                           host: str, current_version: str) -> None:
    """监控轮询写穿当前版本：只更新 current_version，保留回滚基线与任务号"""
    conn = get_conn(db_path)
    try:
        conn.execute(
            "INSERT INTO service_host_state "
            "(project_id, env, service, host, current_version, previous_version, "
            " last_task_id, updated_at) VALUES (?,?,?,?,?, '', 0, ?) "
            "ON CONFLICT(project_id, env, service, host) DO UPDATE SET "
            "current_version=excluded.current_version, updated_at=excluded.updated_at",
            (project_id, env or "", service, host, current_version or "",
             int(time.time())))
        conn.commit()
    finally:
        conn.close()


def list_host_state(db_path: str, project_id: int, env: str = None,
                    service: str = None) -> list:
    """按项目/环境/服务查询主机版本缓存（参数为空表示不过滤）"""
    sql = "SELECT * FROM service_host_state WHERE project_id=?"
    params = [project_id]
    if env is not None:
        sql += " AND env=?"
        params.append(env)
    if service is not None:
        sql += " AND service=?"
        params.append(service)
    sql += " ORDER BY host"
    conn = get_conn(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()
