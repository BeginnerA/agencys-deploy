# 管理项目服务器服务日志清理实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在「日志中心 → 服务日志」新增“服务器日志清理”能力：对受管服务器上的服务日志做扫描预览、管理员确认后清理，覆盖宿主机应用日志目录、Docker json-file 容器 stdout 与 systemd journal 三类目标；同时提供每日自动清理、Agent 工具与审计闭环，并与现有“平台侧日志存储清理”明确区分。

**Architecture:** 新增 `webapp/server_logs.py` 作为唯一服务层：从 `services/environments/servers/env_servers` 解析目标，复用 `webapp.monitor` 的 SSH 连接池执行只读扫描与受控清理；Web 路由、Agent 工具、`LogCollector` 每日维护都只调用该服务层，不各自实现清理逻辑。服务层内部再分为“纯函数（路径校验/命令构造/输出解析/保留判定）—目标解析—SSH 编排—审计”四层。UI 使用既有 `openDrawer/confirmDialog/toast` 主题组件，入口只在日志中心，不改服务详情/设备页。

**Tech Stack:** Python 3、Flask、SQLite、Paramiko（既有 `webapp.monitor` 连接池）、GNU coreutils（`find/stat/realpath/truncate/sort/head`）、systemd journalctl、Docker CLI、原生 JS（无构建）、pytest/unittest、Node `vm` 无头用例。

**Spec:** 本文件（需求分析阶段产出；本需求无独立 spec 文档）。

## Global Constraints

- 只操作受管服务器上的“服务自身日志”；平台已采集入库的 `data/logs`、`platform.db`、FTS 清理保持原实现不变（`webapp/log_collector.py:833-911`、`919-1028`；`webapp/routes/log_routes.py:360-424`）。
- 只允许清理服务配置或部署派生的路径；不接受前端传入任意路径。宿主机目录只来自 `services.clear_log_dir`，容器日志只来自 `docker inspect .LogPath`，journal 不涉及路径。
- 任何远端命令都必须用 `shlex.quote` 构造；用户输入只允许项目/环境/服务/服务器 ID 与设置值，不拼接路径。
- 目录本身永不删除；只删除普通文件或截断文件；只用 `rm -f --` 与 `truncate -s 0 --`，禁止 `rm -r/-rf`、`find -delete`、`rmdir`。
- 宿主机目录只处理后缀白名单内的普通文件，跳过符号链接、当前写入文件、目录、设备文件、控制字符路径。
- journal 清理是宿主机级 vacuum，不提供按 unit 精确删除；默认关闭，必须显式勾选并二次确认，UI 必须展示影响范围。
- 默认 dry-run：扫描接口不产生任何变更；执行接口必须携带预览返回的 `plan_hash`，服务端重新解析目标并重新计算，不一致返回 409。
- 单主机互斥：扫描与执行都按主机加跨进程非阻塞锁；任一主机忙返回 409，不产生部分执行。
- 权限全部 admin-only（含 Agent 工具）；不把 operator 纳入。理由：本功能可删除宿主机日志、可对整机 journal 做 vacuum，且无法按服务精确回滚；operator 的既有职责是发布/回滚，不含宿主机磁盘治理。
- 所有扫描、执行、设置变更写审计；审计含操作人、环境、服务、主机、清理量；不写 SSH 密码、私钥、env 文件内容。
- 不新增第三方依赖；不执行 `git add/commit/push/tag`；不连接真实服务器做开发验证。
- 目标机按 Linux + systemd/Docker 设计；缺少 `bash`/`realpath`/`truncate` 时安全失败并逐目标回报，不降级为未校验删除。
- SSH 超时与并发固定上限：扫描单命令 30 秒、执行/vacuum 单命令 60 秒；同一请求最多 4 台主机并行（`ThreadPoolExecutor(max_workers=min(4, host_count))`），单主机内部命令串行，避免对目标机叠加压力。
- 本计划为一个交付批次，按 Task 1–11 顺序实施；不把 journal、Agent、自动清理拆成“后续再说”的缩减版，以免范围回退。

## 一、现状核对（代码事实）

| 事实 | 证据 |
| --- | --- |
| 现有“日志清理”只清平台侧：`collect/` 归档、`archive/` 过期删除、FTS/DB 回收 | `webapp/log_collector.py:833-911`、`919-1028`；`webapp/routes/log_routes.py:360-424` |
| 采集器每小时执行一次平台维护；可在此挂接每日服务器日志清理 | `webapp/log_collector.py:216-230` |
| 采集器启动时注入 `monitor._ssh_exec`，可复用同一 SSH 通道 | `webapp/log_collector.py:1039-1057`；`webapp/monitor.py:121-139` |
| SSH 连接池按 `(host,port,user)` 复用并带超时 | `webapp/monitor.py:19-118` |
| 服务器级 SSH 凭据优先、环境级回退 | `webapp/monitor.py:142-153` |
| 服务表有 `clear_log_dir`、`service_name`、`image_name`、`deploy_mode`、`runtime_config` | `webapp/db.py:19-43` |
| 环境/服务器/绑定关系 | `webapp/db.py:44-78`；`webapp/db.py:943-954` |
| 进程族/UNIT 口径统一由 `derive_unit_name` 派生 | `deploy_strategies/base.py:139-145`；`deploy_strategies/process_config.py:222-234` |
| 采集器已按 `systemd:<unit>` 采集 journal | `webapp/log_collector.py:326-354`、`367-520` |
| 容器日志采集走 `docker logs`，监控已有容器列表缓存 | `webapp/log_collector.py:367-520`；`webapp/monitor.py:285-358` |
| 现有发布前清空日志目录的实现在 `deploy.py`，路径已 `shlex.quote` | `deploy.py:746-759`（`find {shlex.quote(log_dir)} -type f -delete`） |
| 服务表单/配置路由已支持 `clear_log_dir` | `webapp/routes/config_routes.py:269-295`；`webapp/static/js/pages/config/config-service-form.js:289-291` |
| Agent 工具注册、admin 校验、审计 | `agent/tools.py:1274-1277`、`2453-2560`、`3321-3329`、`3423-3430` |
| 日志页服务 Tab 与既有保留设置抽屉 | `webapp/static/js/pages/logs.js:193-212`、`425-538` |
| 前端公共组件 | `webapp/static/js/components.js:91-113`、`150-179`；`webapp/static/js/api.js:5-24` |
| 前端无头用例 | `tests/js/logs_tail_race_test.js`；`README.md:393-414` |
| 测试隔离护栏 | `tests/conftest.py:25-48`；`tests/test_log_routes.py:19-43` |

**核对结论与冲突：**

1. **journal 不能按 unit 精确清理。** `journalctl` 的清理能力是整机归档文件的 `--vacuum-time/--vacuum-size`，不提供按 unit 删除。本计划按“宿主机级 vacuum + 默认关闭 + 影响范围提示”实现，不声称按单元清理。
2. **现有 `deploy.py` 的 `clear_log_dir` 不能直接复用。** 它执行 `find -delete` 且没有 realpath/白名单/当前文件保护；本功能另写安全实现，不复用。`deploy.py` 的该处已对路径整体 `shlex.quote`（保持既有 `find -delete` 行为，不改成递归删除）；其余未 quote 插值点不在本功能范围。
3. **容器定位存在歧义。** Compose 容器可能带项目前缀/序号，服务名可能相同而镜像共用。优先用 `com.docker.compose.service` 标签或精确容器名；镜像匹配只在“没有标签/名称匹配且唯一”时使用；否则跳过并提示。
4. **“当前写入文件”无统一可靠标记。** 采用“每个扫描根保留 mtime 最新文件 + 5 分钟活跃窗口保护 + 超阈值只截断”的保守策略；不删除当前文件。
5. **单主机互斥是跨进程文件锁。** 复用 `scripts/resource_locks.py` 的 `flock` / `LockFileEx` 原语（进程退出自动释放），按主机键非阻塞取锁；Windows 下仅 `ERROR_LOCK_VIOLATION(33)` 与 `ERROR_LOCK_FAILED(167)` 归为忙，其他错误码原样上抛；忙返回 409 `host_busy`。webapp 与 `deploy.py` 使用同一模块对象（`scripts/` 置于 `sys.path` 最前，并校验 `try_resource_lock` 符号与文件路径），避免同名旧模块造成两套锁目录。测试把锁目录指向临时目录，不触碰仓库 `data/`。
6. **`services.log_retention_days` / `log_collect_interval` 是历史列。** 仅见迁移（`webapp/db.py:544-547`），无业务消费；本功能不启用它们，统一用 `platform_settings.server_log_*`，避免与平台日志键混淆。
7. **命名未冲突。** 仓库内未发现 `server_logs` 模块、`server_log_bp` 蓝图、`manage_server_logs` 工具或 `server_log_*` 设置键；新命名沿用既有 `log_*` 语义并加 `server_` 前缀。

**接入点汇总：**

| 现有接入点 | 本计划如何接 |
| --- | --- |
| `webapp/log_collector.py` 平台日志清理与小时维护（`216-230`、`833-911`） | 不改平台清理；只在小时块追加 `_server_log_cleanup()`，调用 `server_logs.run_daily` |
| `deploy.py` 的 `clear_log_dir`（`746-759`） | 不复用其 `find -delete`；新功能只把 `services.clear_log_dir` 当目标路径，自行 realpath/白名单/截断 |
| `webapp/monitor.py` SSH 连接池与 `_ssh_exec`（`19-139`） | `server_logs._default_ssh_exec` 惰性委托 `_ssh_exec`；测试 patch 适配器，不 patch paramiko |
| `agent/tools.py` 工具注册与 `_require_admin`（`1274-1277`、`3321-3329`） | 新增 `manage_server_logs`，只做 ID/名称解析与审计，清理逻辑全部委托 `server_logs` |
| 日志中心服务日志 Tab（`webapp/static/js/pages/logs.js:193-212`） | 新增 admin 入口按钮，抽屉逻辑放新 `server_log_cleanup.js`；不改既有保留设置抽屉 |

## 二、目标与清理策略

### 2.1 三类目标

| 类型 | 来源 | 扫描 | 清理动作 | 默认 |
| --- | --- | --- | --- | --- |
| 宿主机应用日志目录 | `services.clear_log_dir` | `find` 普通文件，统计数量/大小/mtime；按后缀白名单过滤 | 超保留天数删除；单文件超阈值截断；当前/最新文件只截断不删除；绝不删目录 | 开启（有配置才出现） |
| Docker 容器 stdout（json-file） | 服务当前容器 `docker inspect .LogPath` | `docker inspect` 驱动/路径 + `stat` 大小/mtime + 首尾行时间 | `truncate -s 0`，保留 inode/fd，不重启容器 | 开启；非 json-file 跳过 |
| systemd journal | 进程族/`war_tomcat` 单元所在宿主机 | `journalctl --disk-usage` + 最新条目/最早 boot | `journalctl --vacuum-time` / `--vacuum-size` 整机 vacuum | 默认关闭；显式勾选 + 二次确认 |

### 2.2 宿主机目录保留判定

对每个文件依次判断（纯函数 `classify_host_dir_entry`）：

1. 不是普通文件、符号链接、目录、设备文件 → 跳过。
2. `realpath -e` 不在允许根目录内 → 跳过（符号链接逃逸）。
3. 文件名不在后缀白名单 → 跳过。白名单：`.log`、`.log.N`（N 为数字）、`.log.gz`、`.log.N.gz`、`.log.YYYY-MM-DD`、`.log.YYYY-MM-DD.gz`，以及 `.out` 的对应形态；不接受裸 `.gz` 或 `.bak`。
4. 是扫描根下 mtime 最新文件，或 mtime 在 5 分钟活跃窗口内 → 保护：
   - 大小 > 单文件阈值 → `truncate`；
   - 否则 `keep`。
5. 否则若大小 > 单文件阈值 → `delete`（完整释放）；
6. 否则若 mtime 早于保留截止时间 → `delete`；
7. 否则 `keep`。

保留截止时间 = `now - server_log_retention_days * 86400`；使用远端 `mtime`，不使用文件名日期，避免日志内容日期与文件系统时间不一致。

### 2.3 可清理量口径

- 宿主机目录：按上述动作，`delete`/`truncate` 文件大小之和。
- 容器日志：`stat` 大小（截断后按 0 计算）；`0` 字节显示“无内容”。
- journal：`journalctl --disk-usage` 当前总量；`reclaimable_bytes` 标记为“预计最多”，实际以 vacuum 输出 `freed` 与执行后 disk-usage 为准。`oldest_ts` 取最早 boot（journal 覆盖起点），不逐行扫描首条；`newest_ts` 取最新条目。vacuum 只处理已归档 journal 文件，活动文件可能保留。
- 所有 preview 明确标注“预计”，执行结果回填实际值。

### 2.4 目标解析与作用域

`scope` 统一使用 ID，且必须带 `project_id`：

```json
{"project_id": 1, "env_id": 2, "service_id": 3, "server_id": 4}
```

- 至少提供 `env_id`、`service_id`、`server_id` 之一；只给项目返回 400，避免误清整个项目。
- `service_id` 可不带 `env_id`：表示该项目下所有环境的该服务；显式服务即使 `enabled=0` 也允许（管理员清理残留），但 preview 标注。
- 不带 `service_id` 时，按项目内 `enabled=1` 的服务展开。
- `server_id` 必须属于所选环境；不带 `env_id` 时按该服务器绑定的环境展开，再按项目过滤。
- 同一主机被多环境绑定时按 `(host, ssh_port)` 去重；同一 `clear_log_dir` 被多服务共用时按 `(host, path)` 去重，合并 `service_ids/env_names`。
- 目标服务/环境存在 `pending/running` 发布任务时，该目标标记 `skipped`（原因“发布进行中，避免与 clear_log_dir 竞争”）；执行时返回 409 `deploy_in_progress`。使用既有 `dbm.find_active_task`（`webapp/db.py:1071-1089`）。
- journal 目标按主机去重，`units` 为该主机上相关 systemd 单元列表，仅用于展示；清理动作仍是整机 vacuum。

## 三、设置（platform_settings）

统一前缀 `server_log_`，只存全局设置，不启用服务级历史列。

| Key | 默认 | 范围 | 说明 |
| --- | --- | --- | --- |
| `server_log_retention_days` | 7 | 1–365 | 宿主机日志文件保留天数 |
| `server_log_max_file_mb` | 100 | 1–10240 | 单文件阈值；超过则截断 |
| `server_log_include_container` | true | bool | 是否扫描/清理容器 json-file |
| `server_log_include_journal` | false | bool | 是否默认包含 journal；执行仍需显式确认 |
| `server_log_journal_max_age_days` | 7 | 1–365 | `--vacuum-time=Nd` |
| `server_log_journal_max_size_mb` | 0 | 0–102400 | `--vacuum-size=NM`；0 表示不用大小条件 |
| `server_log_auto_enabled` | false | bool | 每日自动清理总开关；默认关闭 |
| `server_log_auto_last_date` | （空） | 内部 | 最近一次自动清理的 UTC 日期，防同日重复 |

规则：

- 若 `include_journal=true` 且 age/size 都为 0，设置接口返回 400；UI 提示至少保留一个 vacuum 条件。
- 自动清理只读这些设置；默认 `auto_enabled=false`，管理员手动验证后再开启。
- 自动清理包含 journal 的条件是 `include_journal=true` 且 `auto_enabled=true`；UI 必须再次提示整机影响。
- 设置读取失败或类型损坏时回退默认值，不抛 500。

## 四、接口设计

新增蓝图 `webapp/routes/server_log_routes.py`，在 `webapp/__init__.py:140-153` 注册；所有接口 `@require_auth` + `@require_role("admin")`。

### 4.1 目标目录（不连 SSH）

`GET /api/logs/server-cleanup/targets?project_id=1`

返回项目、环境、服务器、服务的可选目录：

```json
{
  "project": {"id": 1, "name": "hqb"},
  "environments": [
    {"id": 2, "name": "prod", "servers": [
      {"id": 4, "host": "10.0.0.8", "ssh_port": 22}
    ]}
  ],
  "services": [
    {"id": 3, "name": "hqb-auth", "deploy_mode": "container",
     "clear_log_dir_set": true, "container_target": true,
     "systemd_target": false}
  ]
}
```

### 4.2 设置

`GET /api/logs/server-cleanup/settings`

```json
{
  "server_log_retention_days": 7,
  "server_log_max_file_mb": 100,
  "server_log_include_container": true,
  "server_log_include_journal": false,
  "server_log_journal_max_age_days": 7,
  "server_log_journal_max_size_mb": 0,
  "server_log_auto_enabled": false,
  "server_log_auto_last_date": ""
}
```

`PUT /api/logs/server-cleanup/settings`：部分更新；校验失败 400；写审计 `update_server_log_settings`（只记 keys）。

### 4.3 扫描预览（默认 dry-run）

`POST /api/logs/server-cleanup/scan`

```json
{
  "project_id": 1, "env_id": 2, "service_id": 3, "server_id": 4,
  "options": {"include_container": true, "include_journal": false}
}
```

`options` 可省略，默认取设置；它只覆盖本次的容器/journal 开关，保留天数/阈值仍取设置。

返回：

```json
{
  "dry_run": true,
  "plan_hash": "sha256:...",
  "generated_at": 1765500000,
  "settings": {"server_log_retention_days": 7, "...": "..."},
  "options": {"include_container": true, "include_journal": false},
  "summary": {"targets": 2, "files": 21, "bytes": 629145600,
              "reclaimable_bytes": 534773760, "skipped": 0},
  "hosts": [
    {
      "host": "10.0.0.8", "ssh_port": 22, "ssh_ok": true,
      "targets": [
        {"id": "host_dir:10.0.0.8:22:/data/docker/hqb-auth/logs",
         "type": "host_dir", "status": "ok",
         "service_ids": [3], "services": ["hqb-auth"], "envs": ["prod"],
         "path": "/data/docker/hqb-auth/logs",
         "files": 20, "bytes": 104857600, "reclaimable_bytes": 10485760,
         "oldest_ts": 1764900000, "newest_ts": 1765499000,
         "delete_files": 3, "truncate_files": 1, "kept_files": 16,
         "skipped": []},
        {"id": "container:10.0.0.8:22:abc123",
         "type": "container", "status": "ok",
         "service_ids": [3], "services": ["hqb-auth"], "envs": ["prod"],
         "container_id": "abc123", "container_name": "hqb-auth",
         "image": "registry/hqb-auth:1.2.3", "driver": "json-file",
         "log_path": "/var/lib/docker/containers/abc123/abc123-json.log",
         "bytes": 524288000, "reclaimable_bytes": 524288000,
         "oldest_ts": 1765000000, "newest_ts": 1765500000}
      ],
      "errors": []
    }
  ],
  "skipped": [
    {"service": "hqb-gateway", "type": "host_dir", "reason": "未配置 clear_log_dir"}
  ]
}
```

`include_journal=false` 时不生成 journal 目标，也不会执行 `journalctl --disk-usage` 探测；只有显式勾选后才出现整机 journal 目标。

宿主机目录扫描解析遇到坏行（无法识别的输出、`FILE` 字段不足或 mtime/size 非数值）时，目标 `status=error` 并带 `warnings`；预览与执行共用该判定，执行阶段拒绝下发 `rm/truncate`。阻断信号由解析器结构化输出（`warning_items[].blocking`），不依赖告警文案前缀；告警按 ROOT/目标归属，同主机一个根目录坏行不会连坐另一个干净目录。`FILE` 路径必须位于对应 `ROOT` realpath 之下（词法归一后前缀校验）；`ROOT` 缺失、realpath 与输出不同源或 `FILE` 越界同样 `status=error` 并阻断，不下发任何 `rm -f`/`truncate -s 0 --`。

### 4.4 执行清理

`POST /api/logs/server-cleanup/run`

```json
{
  "project_id": 1, "env_id": 2, "service_id": 3, "server_id": 4,
  "options": {"include_container": true, "include_journal": false},
  "plan_hash": "sha256:...",
  "confirm": true,
  "confirm_journal_scope": false,
  "dry_run": false
}
```

- `dry_run` 缺省为 `true`：只重新扫描并返回 preview，不执行。
- `dry_run=false` 时必须 `confirm=true` 且 `plan_hash` 非空；否则 400。
- `include_journal=true` 时必须 `confirm_journal_scope=true`；否则 400 `journal_confirmation_required`。
- 服务端重新解析目标、重新计算 `plan_hash`；与请求不一致返回 409 `plan_changed`，不执行。
- 任一主机锁被占用返回 409 `host_busy`（附 `hosts`）；不执行任何主机。
- 执行结果按目标返回 `deleted_files/truncated_files/freed_bytes/journal_freed_bytes/status/errors`；HTTP 200 表示请求已处理，单目标失败在 `errors` 中逐项回报。

### 4.5 错误码

| HTTP | code | 场景 |
| --- | --- | --- |
| 400 | `bad_request` / `invalid_settings` / `scope_required` / `confirm_required` / `plan_hash_required` / `journal_confirmation_required` | 参数/设置/确认缺失 |
| 401 | `unauthorized` | 未登录/登录过期 |
| 403 | `forbidden` | 非 admin |
| 404 | `not_found` | 项目/环境/服务/服务器不存在或不属于范围 |
| 409 | `host_busy` | 单主机锁占用 |
| 409 | `plan_changed` | 目标或设置相对预览变化 |
| 409 | `deploy_in_progress` | 目标服务/环境有活动发布任务 |
| 500 | `internal_error` | 未预期异常（不泄露凭据） |

鉴权层 401 与 403 响应统一包含 `error` / `code` / `message` 三个字段（`error` 保留既有文案以兼容前端，HTTP 状态码不变）：未登录/过期 `code=unauthorized`，首次登录未改密 `code=password_change_required`，角色不足 `code=forbidden`。前端 `api.js` 仍优先读取 `error` 并只按状态码分流，Agent 也只按 401/403 状态分流。

错误体统一：

```json
{"error": "host_busy", "code": "host_busy",
 "message": "主机 10.0.0.8 正在执行日志清理，请稍后重试", "hosts": ["10.0.0.8"]}
```

前端从 `e.data.message` 取中文；Agent 抛 `ToolError(message)`。

## 五、Agent 工具

在 `agent/tools.py` 的 `build_tools()` 中、`manage_log_storage` 之后注册：

```python
_spec("manage_server_logs",
      "服务器服务日志清理（仅 admin，与 Web 日志中心同等效力）："
      "action=scan 先预览（返回 plan_hash）/ cleanup 执行（必须带 plan_hash 且 "
      "confirm=true；journal 需 confirm_journal_scope=true）/ settings 读写设置。"
      "只处理 clear_log_dir、容器 json-file、systemd journal；journal 为整机 vacuum，"
      "默认关闭，不能按 unit 精确删除。",
      {"action": str_req, "project": str_opt, "env": str_opt,
       "service": str_opt, "server": str_opt, "scan_hash": str_opt,
       "confirm": bool_opt, "confirm_journal_scope": bool_opt,
       "include_container": bool_opt, "include_journal": bool_opt,
       "server_log_retention_days": num_opt, "server_log_max_file_mb": num_opt,
       "server_log_include_container": bool_opt,
       "server_log_include_journal": bool_opt,
       "server_log_journal_max_age_days": num_opt,
       "server_log_journal_max_size_mb": num_opt,
       "server_log_auto_enabled": bool_opt},
      "write", _manage_server_logs),
```

实现 `_manage_server_logs(ctx, action=None, ...)`：

1. `_require_admin(ctx, "服务器日志清理")`（复用 `agent/tools.py:1274-1277`）。
2. 用既有 `_resolve_project` / `_find_service` 解析名称到 ID；环境按 `project_id+name`，服务器按 host 或 ID；解析失败抛 `ToolError`。
3. `scan` 调 `server_logs.scan(...)`；`cleanup` 调 `server_logs.cleanup(...)`，必须带 `scan_hash`/`confirm`；`settings` 调 `server_logs.load_settings/save_settings`。
4. 审计动作：`agent_server_log_scan`、`agent_server_log_cleanup`、`agent_update_server_log_settings`，detail 加 `"via": "agent"`。
5. 不直接构造 shell、不直接调用 `_ssh_exec`；只通过服务层。

参数口径：`include_container` / `include_journal` 是本次 scan/cleanup 的覆盖；`server_log_include_container` / `server_log_include_journal` 只在 `action=settings` 时保存为全局默认。避免把“本次勾选”误写成全局策略。

测试：admin 成功；operator 返回“仅 admin”；cleanup 缺 `scan_hash` 返回错误；settings 越界；扫描/执行均调用同一服务层 mock。

## 六、每日自动清理

在 `LogCollector._run_loop` 的小时维护块（`webapp/log_collector.py:223-227`）追加：

```python
self._server_log_cleanup()
```

新增方法：

```python
def _server_log_cleanup(self):
    from .server_logs import run_daily
    try:
        run_daily(self.db_path, self.ssh_func)
    except Exception as e:
        print(f"[log-collector] 服务器日志清理失败: {e!r}", file=sys.stderr)
```

`server_logs.run_daily(db_path, ssh_func)`：

1. 读设置；`server_log_auto_enabled != true` → `{"ran": False, "reason": "disabled"}`。
2. 读 `server_log_auto_last_date`；等于 UTC 今日 → `{"ran": False, "reason": "already_today"}`。
3. 解析全部启用项目/服务/环境/服务器目标；`ssh_func` 为空 → 跳过。
4. 逐主机非阻塞加锁；忙的主机跳过并记录；其余执行 scan + cleanup（内部调用，不经过 HTTP）。
5. 写审计 `auto_server_log_cleanup`，`user_id=0, username="system"`，detail 含 scope、`hosts`（主机名列表）、`hosts_count`（主机数）、`targets`/`skipped_targets`（均为目标数）、实际清理量与失败项；同条审计不混用主机数与目标数。
6. 仅当至少一台主机成功时写 `server_log_auto_last_date`；全部失败则下一小时重试。任何异常在方法内吞掉，不冒泡到采集主循环。
7. journal 只在 `include_journal=true` 时包含；自动执行也必须遵守整机影响，但无需人工二次确认（设置即授权），UI/文档必须写清。

## 七、UI 设计

入口：`webapp/static/js/pages/logs.js:193-212` 的服务日志面板标题栏，在既有“保留设置”旁新增 admin 按钮“服务器日志清理”。不改「保留设置」抽屉，二者并列并在文案中区分。

新增 `webapp/static/js/pages/server_log_cleanup.js`（IIFE，暴露 `window.serverLogCleanup`），在 `webapp/templates/screen.html:56` 之前加载；`logs.js` 按钮调用 `window.serverLogCleanup.open({projects, projectId})`。`logs.js?v=3` 升为 `v=4`，`logs.css?v=2` 升为 `v=3`（若新增样式）。

抽屉结构：

1. 标题“服务器日志清理”；说明：“直接操作受管服务器磁盘上的服务日志；平台已采集入库的日志请用「保留设置」清理。”
2. 作用域选择：项目（必选）、环境（全部/具体）、服务（全部/具体）、服务器（全部/具体）；“扫描预览”按钮。默认沿用当前服务日志页选中的项目。
3. 预览摘要：目标数、文件数、总大小、可清理量、跳过数；表格列为类型/主机/服务/环境/路径或容器/文件数/总大小/可清理/最旧/最新/状态。
4. journal 区域：若目标存在，显示“整机级 vacuum，影响该主机所有服务与系统日志，不能按 unit 精确删除”；复选框“我了解影响范围，本次包含 journal”（默认不勾）；勾选后执行按钮文案变为“执行清理（含 journal）”。
5. 设置折叠区：保留天数、单文件阈值 MB、包含容器日志、默认包含 journal、journal 保留天数/大小、每日自动清理开关；“保存设置”。容器日志区域固定提示：“截断只释放当前文件，长期方案是 Docker 日志轮转（`max-size`/`max-file`）。”
6. 底部“执行清理”：扫描前禁用；扫描后启用。点击调用 `confirmDialog`，文案包含目标数、可清理量、是否含 journal；取消不执行。执行成功 toast 实际清理量；失败按 `e.data.message` toast；409 `plan_changed` 提示“目标或设置已变化，请重新扫描”，不自动执行。

约束：只用主题按钮/表格/抽屉/确认框；所有文案中文；不使用原生 `alert/confirm`；不新增第三方组件。服务详情页/设备页默认不加入口：日志中心已具备项目/环境/服务筛选，设备页是主机监控视图，重复入口会放大权限与范围歧义；如后续需要，仅做“跳到日志中心并预选主机”的链接，不在本次范围。

前端纯函数（放 `server_log_cleanup.js`，便于 Node 无头测试）：

- `buildScope(form)`：把表单值转成数字 ID 或省略，空字符串不发送。
- `buildScanPayload(scope, options)`。
- `summarize(preview)`：汇总目标/文件/字节/可清理/跳过。
- `renderTargetRows(preview)`：生成表格 HTML，所有字段 `esc()`。
- `journalImpactText(hosts)`：固定完整影响说明。
- `canRun(preview)`：有 `plan_hash` 且非 dry-run 预览。

## 八、File Structure

| 文件 | 职责 |
| --- | --- |
| `webapp/server_logs.py`（新建） | 设置读写、作用域解析、路径/后缀安全、三类目标命令构造与解析、扫描/执行编排、plan hash、主机锁、审计、每日入口 |
| `webapp/routes/server_log_routes.py`（新建） | `/api/logs/server-cleanup/*` 蓝图；参数校验、权限、审计、错误码 |
| `webapp/__init__.py` | 注册新蓝图（`140-153` 附近） |
| `agent/tools.py` | `_manage_server_logs` + `manage_server_logs` 注册（`3321-3329` 附近） |
| `webapp/log_collector.py` | `_server_log_cleanup` 方法 + `_run_loop` 小时维护调用（`223-227`） |
| `webapp/static/js/pages/server_log_cleanup.js`（新建） | 抽屉、预览表、确认、设置、纯函数 |
| `webapp/static/js/pages/logs.js` | 服务日志面板新增入口按钮；调用新模块 |
| `webapp/static/css/pages/logs.css` | 预览表/摘要/journal 警告样式（复用现有 token） |
| `webapp/templates/screen.html` | 加载新 JS、升级 `logs.js`/`logs.css` 版本号 |
| `tests/test_server_logs.py`（新建） | 纯函数/命令/解析/策略/作用域/设置 |
| `tests/test_server_log_routes.py`（新建） | 路由、权限、409、审计、mock SSH |
| `tests/test_server_log_agent.py`（新建） | Agent 工具 admin/settings/scan/cleanup |
| `tests/test_server_log_daily.py`（新建） | 每日守卫、失败隔离 |
| `tests/js/server_log_cleanup_test.js`（新建） | 前端纯函数无头用例 |
| `README.md`、`docs/usage.md` | 使用说明与与平台日志清理的区分 |

---

### Task 1: 服务层骨架、设置与路径/后缀纯函数

**Files:**
- Create: `webapp/server_logs.py`
- Test: `tests/test_server_logs.py`

**Interfaces:**
- `SETTINGS_DEFAULTS: dict`
- `load_settings(db_path) -> dict`
- `save_settings(db_path, patch: dict) -> dict`（返回完整设置；非法抛 `ServerLogError(400, "invalid_settings", msg)`）
- `validate_log_root(path: str) -> str`（返回归一化绝对路径；非法抛 `ServerLogError`）
- `is_allowed_log_name(name: str) -> bool`
- `classify_host_dir_entry(entry: dict, *, cutoff_ts: int, max_bytes: int, newest_path: str, active_since: int) -> dict`

**Steps:**
- [ ] 写失败测试：默认值/范围；布尔不按整数接受；`/`、相对路径、`..`、控制字符、深度 <2 拒绝；`/data/app/logs`、`/var/log/app` 接受；`.log`、`.log.1`、`.log.gz`、`.log.2026-01-01.gz`、`.out` 接受，`.txt`、`.log.bak`、裸 `.gz` 拒绝；最新/活跃文件超阈值只 truncate，旧文件 delete，保留期内 keep，reclaimable 正确。
- [ ] 运行 `python -m pytest tests/test_server_logs.py -v`，确认失败在导入/断言。
- [ ] 实现纯函数；不导入 Flask、不连 SSH。
- [ ] 再跑该测试至绿。

### Task 2: 目标解析、plan hash 与活动发布预检

**Files:**
- Modify: `webapp/server_logs.py`
- Test: `tests/test_server_logs.py`

**Interfaces:**
- `resolve_targets(db_path, scope: dict, options: dict, settings: dict) -> dict`：返回 `{"hosts": [...], "skipped": [...]}`，不含 SSH 结果。
- `plan_hash(scope, options, settings, targets) -> str`：`sha256:` + 规范 JSON 的 sha256；只含目标身份（type/host/port/path/container_id/units）与生效设置，不含文件大小/mtime。
- `validate_scope(db_path, raw) -> dict`：项目/环境/服务/服务器归属校验，404/400。
- `_active_deploy(db_path, project_id, service_id, env_name) -> bool`：调用 `dbm.find_active_task`。

**Steps:**
- [ ] 测试：项目必填；至少一个维度；服务跨环境展开；环境展开全部启用服务；服务器只在其绑定环境内；共享 `clear_log_dir` 去重并合并服务；空 `clear_log_dir` 进 skipped；进程族生成 journal host target；`war_tomcat` 也生成；活动任务目标 skipped；plan hash 对设置/目标变化敏感、对文件 mtime 不敏感。
- [ ] 运行测试确认失败。
- [ ] 实现解析与 hash；不连接 SSH。
- [ ] 测试转绿。

### Task 3: 宿主机目录扫描/清理命令与解析

**Files:**
- Modify: `webapp/server_logs.py`
- Test: `tests/test_server_logs.py`

**Interfaces:**
- `build_host_dir_scan_cmd(roots: list[str], now_ts: int) -> str`
- `parse_host_dir_scan(raw: str) -> dict`
- `build_host_dir_cleanup_cmd(root: str, retention_days: int, max_mb: int, now_ts: int) -> str`
- `parse_host_dir_cleanup(raw: str) -> dict`

**Steps:**
- [ ] 测试命令：每个 root 用 `shlex.quote`；包含 `realpath -e`、`find -P`、`-xdev`、`-type f`；不含 `-delete`、`rm -rf`、`rmdir`；root 为符号链接/不存在时输出 `ERR|` 不执行；后缀白名单在远端与本地一致。
- [ ] 测试解析：`ROOT|path|ok`、`FILE|mtime|size|path`、`ACT|delete/truncate/keep/skip|...`、`DONE|deleted|truncated|freed`；坏行/字段非法标记为阻断且不连坐同主机其他根；路径含 `|`/控制字符跳过并告警；`FILE` 越出 `ROOT` realpath 标记为阻断。
- [ ] 测试清理：只对 `delete` 调 `rm -f --`，对 `truncate` 调 `truncate -s 0 --`；不删除目录；失败逐文件 `ERR`；`freed_bytes` 只统计成功动作。
- [ ] 运行测试确认失败；实现；转绿。

### Task 4: Docker 容器定位与 json-file 截断

**Files:**
- Modify: `webapp/server_logs.py`
- Test: `tests/test_server_logs.py`

**Interfaces:**
- `build_container_candidates_cmd() -> str`：`docker ps -a --format '{{.ID}}|{{.Names}}|{{.Image}}|{{.Label "com.docker.compose.service"}}'`
- `select_containers(raw, service_name, image_name) -> dict`：精确 label/名称优先；镜像仅在唯一时回退；歧义返回 `ambiguous`。
- `build_container_inspect_cmd(ids: list[str]) -> str`
- `parse_container_inspect(raw) -> list[dict]`
- `build_container_log_scan_cmd(log_path, docker_root) -> str`
- `parse_container_log_scan(raw) -> dict`
- `build_container_truncate_cmd(log_path, docker_root) -> str`

**Steps:**
- [ ] 测试：label 匹配优先；名称 `svc`、`svc-1`、`svc_1`；镜像共用多候选时 `ambiguous` 跳过；`docker inspect` 解析 `Driver/LogPath/Name/Image/StartedAt`；`driver != json-file` 跳过；`LogPath` 不在 `<DockerRootDir>/containers` 下跳过；`stat` 大小/首尾时间解析；`truncate` 命令只含 `truncate -s 0 --` 与 quote 路径。
- [ ] 测试不执行真实 docker；只测纯函数。
- [ ] 实现；转绿。

### Task 5: journal 扫描/vacuum 与安全默认

**Files:**
- Modify: `webapp/server_logs.py`
- Test: `tests/test_server_logs.py`

**Interfaces:**
- `build_journal_scan_cmd(units: list[str]) -> str`
- `parse_journal_scan(raw) -> dict`：`disk_usage_bytes`、`oldest_ts`（最早 boot）、`newest_ts`（最新条目）、`available`
- `build_journal_vacuum_cmd(age_days: int, size_mb: int) -> str`
- `parse_journal_vacuum(raw) -> dict`：`freed_bytes`、`after_bytes`、`errors`

**Steps:**
- [ ] 测试：`journalctl --disk-usage` 的 B/K/M/G/T 解析；`--list-boots` 最早记录；`-n 1 -o short-unix` 最新；权限错误 `ERR`；默认 `include_journal=false` 时目标为 `disabled`；启用但 age/size 都为 0 时设置拒绝；vacuum 命令分别包含 `--vacuum-time=Nd`/`--vacuum-size=NM`，不包含 `--unit`、不声称按 unit 删除；输出 `freed` 解析。
- [ ] 实现；转绿。

### Task 6: 扫描/执行编排、主机锁、审计与服务层 API

**Files:**
- Modify: `webapp/server_logs.py`
- Test: `tests/test_server_logs.py`

**Interfaces:**
- `scan(db_path, scope, options=None, ssh_exec=None) -> dict`
- `cleanup(db_path, scope, plan_hash_value, options=None, confirm=False, confirm_journal_scope=False, ssh_exec=None) -> dict`
- `run_daily(db_path, ssh_exec) -> dict`
- `_default_ssh_exec(host, port, ssh_cfg, cmd, timeout=30) -> str`：惰性导入并调用 `webapp.monitor._ssh_exec`，供 Web/Agent 默认注入；测试只 patch 此适配器。
- `audit_operation(db_path, user_id, username, action, scope, result, via="web")`
- 模块级 `ServerLogError(status, code, message, details=None)`、`HostBusy`。

**Steps:**
- [ ] 测试：扫描先解析再按主机 `ThreadPoolExecutor(max_workers=min(4, n))`；单主机 SSH 异常只影响该主机；`ssh_ok=false` + errors；扫描不发任何删除/截断命令（fake ssh 断言命令文本不含 `rm -f`/`truncate -s`/`--vacuum`）；执行必须重新扫描并比较 hash；hash 不符 `plan_changed`；锁占用 `host_busy` 且不执行；`dry_run` 默认 true；`confirm=false` 400；journal 需 `confirm_journal_scope`；执行后实际统计；审计一次成功/失败都写。
- [ ] 测试 `run_daily`：关闭/同日/忙碌/全失败/部分成功；至少一台成功才写日期；异常不外抛。
- [ ] 实现；转绿。

### Task 7: Web 路由

**Files:**
- Create: `webapp/routes/server_log_routes.py`
- Modify: `webapp/__init__.py:140-153`
- Test: `tests/test_server_log_routes.py`

**Interfaces:**
- `server_log_bp = Blueprint("server_log", __name__)`
- `GET /logs/server-cleanup/targets`
- `GET/PUT /logs/server-cleanup/settings`
- `POST /logs/server-cleanup/scan`
- `POST /logs/server-cleanup/run`

**Steps:**
- [ ] 测试用 `create_app(data_dir=tmp)` + `dbm.init_db` + admin/operator 登录；插入项目/服务/环境/服务器；`mock.patch("webapp.server_logs._default_ssh_exec")` 返回固定扫描文本；断言 401/403/400/404/409/200；错误体含 `code/message`；审计表出现 `server_log_scan`/`server_log_cleanup`/`update_server_log_settings`，detail 不含密码/私钥；无真实网络。
- [ ] 测试 `run` 缺 `plan_hash`/`confirm`；`plan_changed`；`host_busy`；journal 确认；`dry_run=true` 不执行。
- [ ] 实现蓝图；注册；转绿。

### Task 8: Agent 工具

**Files:**
- Modify: `agent/tools.py`
- Test: `tests/test_server_log_agent.py`

**Interfaces:**
- `_manage_server_logs(ctx, action=None, project="", env="", service="", server="", scan_hash="", confirm=False, confirm_journal_scope=False, include_container=None, include_journal=None, **settings) -> dict`
- `manage_server_logs` ToolSpec。

**Steps:**
- [ ] 测试：`TOOLS["manage_server_logs"]` 存在且 permission=write；admin scan 调服务层；operator 返回仅 admin；cleanup 缺 hash 报错；settings 越界；审计 `via=agent`；不直接调用 `webapp.monitor._ssh_exec`（mock 服务层即可）。
- [ ] 实现；转绿。

### Task 9: 前端抽屉、入口与无头用例

**Files:**
- Create: `webapp/static/js/pages/server_log_cleanup.js`
- Modify: `webapp/static/js/pages/logs.js`、`webapp/static/css/pages/logs.css`、`webapp/templates/screen.html`
- Test: `tests/js/server_log_cleanup_test.js`

**Steps:**
- [ ] 先写 Node 用例：`buildScope` 空值省略/数字转换；`summarize` 中文单位；`renderTargetRows` 转义 `<script>`；journal 默认关闭文案；`canRun` 无 hash 为 false；payload 不含任意路径字段。
- [ ] 运行 `node tests/js/server_log_cleanup_test.js` 确认失败。
- [ ] 实现 IIFE 与抽屉；`logs.js` 增加 admin 按钮；`screen.html` 加载新脚本并升级版本号；CSS 复用 token。
- [ ] 运行 `node tests/js/server_log_cleanup_test.js` 与 `node --check` 两个 JS 文件；转绿。

### Task 10: 采集器自动清理接线

**Files:**
- Modify: `webapp/log_collector.py`
- Test: `tests/test_server_log_daily.py`

**Steps:**
- [ ] 测试：`LogCollector._server_log_cleanup` 调用 `run_daily`；`run_daily` 抛异常时方法不抛；`_run_loop` 小时块仍能继续（用 fake `_collect_round`/`run_daily` 断言）；关闭开关不调用。
- [ ] 在 `223-227` 增加调用；实现方法。
- [ ] 转绿。

### Task 11: 文档与最终验证

**Files:**
- Modify: `README.md`、`docs/usage.md`

**Steps:**
- [ ] README 的 Web Dashboard 段（`140-153` 附近）新增一条：服务器日志清理入口、三类目标、admin、默认 dry-run、journal 默认关闭、自动清理默认关闭、与平台日志保留设置的区别。
- [ ] `docs/usage.md` 的日志维护段（`707-709` 附近）新增同内容；在 `clear_log_dir` 说明（`198`）补一句“发布前清空与新日志清理是两套行为”；在常见问题新增“如何清理服务器上的服务日志”。
- [ ] 运行最终验证：
  ```bash
  python -m pytest tests/test_server_logs.py tests/test_server_log_routes.py \
    tests/test_server_log_agent.py tests/test_server_log_daily.py -v
  python scripts/quality_gate.py --only js
  python scripts/quality_gate.py
  ```
  预期：目标用例全绿；质量门禁 PASS（pytest 通过数不低于 `scripts/quality_gate.py` 的 `MIN_PASSED_TESTS`）。

## 九、测试与验收

### 9.1 纯函数单测（必须覆盖）

- 路径安全：绝对路径、`..`、根目录、深度、控制字符、符号链接根、realpath 逃逸。
- 后缀白名单：`.log/.out/.log.N/.log.gz/.log.N.gz/.log.YYYY-MM-DD(.gz)`；拒绝 `.txt/.bak/裸 .gz`。
- 保留判定：截止边界、最新/活跃保护、阈值截断、删除优先、reclaimable。
- 命令构造：`shlex.quote`、无 `-delete`/`rm -rf`/`rmdir`、只 `rm -f --`/`truncate -s 0 --`。
- 输出解析：正常/坏行/错误行/空输出/权限错误。
- Docker：label/名称/镜像唯一回退/歧义/driver/LogPath 越界。
- journal：disk-usage 单位、vacuum 参数、默认关闭、不能按 unit。
- 作用域：项目/环境/服务/服务器归属、去重、活动发布跳过。
- 设置：默认/范围/布尔/损坏回退。
- plan hash：对目标/设置敏感，对文件 mtime 不敏感。

### 9.2 路由与 Agent

- `tests/test_server_log_routes.py`：mock `_default_ssh_exec`，临时库；admin 200、operator 403、未登录 401；400/404/409；审计内容；无真实网络。
- `tests/test_server_log_agent.py`：admin/operator；scan/cleanup/settings；审计 `via=agent`；不重复实现清理。
- `tests/test_server_log_daily.py`：每日守卫、失败隔离、关闭开关。

### 9.3 前端验证

- `node --check webapp/static/js/pages/server_log_cleanup.js` 与 `logs.js`。
- `node tests/js/server_log_cleanup_test.js`。
- `python scripts/quality_gate.py --only js`（自动收集 `tests/js/*_test.js`）。
- UI 交互（抽屉、确认框）不做浏览器截图验收；用路由/纯函数测试保证数据与安全，人工在临时实例（`python webapp/app.py --data-dir <tmp>`）以 admin 登录做一次目视检查，禁止连真实服务器。

### 9.4 验收清单（对应需求 1-8）

| 需求 | 验收 |
| --- | --- |
| 1 三类目标 | 宿主机目录只删文件/截断；容器 json-file truncate；journal 整机 vacuum 默认关闭；非 json-file/无容器/无配置逐项 skipped |
| 2 预览/确认/409/审计 | 扫描无变更；执行必须 `plan_hash`+`confirm` 并重算；单主机忙 409；审计含人/环境/服务/主机/清理量 |
| 3 触发 | 服务/环境/主机手动；每日自动接入小时维护且失败隔离；平台日志清理不变 |
| 4 安全 | 路径仅配置/部署派生；realpath/根目录/后缀/符号链接/目录删除全拒绝；shlex.quote；超时/并发/逐目标回报；凭据不入日志；admin-only |
| 5 Agent | `manage_server_logs` 注册，admin，复用服务层 |
| 6 API/UI | 路由/JSON/错误码/角色齐全；日志中心服务日志页抽屉；中文文案；服务详情/设备页不做 |
| 7 测试 | 纯函数/路由/Agent/每日/JS 用例；临时库；无真实网络；门禁命令 |
| 8 文档 | README、usage 更新；无新依赖；不 commit/push |

## 十、风险与回滚

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| 删除日志不可恢复 | 事故取证能力下降 | 默认 dry-run、admin、预览、保留天数、最新/活跃文件保护、审计；首次在测试环境验证；不自动备份（可能很大） |
| journal vacuum 影响整机 | 其它服务/系统日志被删 | 默认关闭、显式勾选、二次确认、影响范围文案、审计；不声称按 unit |
| 容器日志截断 | 极少数非 json-file/自定义驱动异常 | 只处理 `json-file`；`LogPath` 必须在 DockerRootDir/containers 内；truncate 保留 inode/fd；提示长期用 docker 日志轮转 |
| SSH 权限不足 | 清理失败 | 逐主机/逐目标错误；不 sudo；不吞失败 |
| 并发发布 `clear_log_dir` | 与部署删除竞争 | 目标有活动发布任务时 skip/409；`deploy.py` 的 `clear_log_dir` 已整体 `shlex.quote`；其余插值点另立工作包 |
| 路径/命令注入 | 任意文件删除 | 路径只来自 DB/部署派生；realpath；根目录/符号链接拒绝；后缀白名单；`shlex.quote`；无前端路径 |
| 容器匹配歧义 | 清到别的服务日志 | label/精确名优先；镜像仅唯一回退；歧义 skipped |
| 主机锁错误映射 | 真实故障被误报为 409 | 仅非阻塞下 33/167 映射为忙，其他错误码原样上抛；跨进程 `flock`/`LockFileEx`，进程退出自动释放 |
| 自动清理误开 | 每日删除 | 默认关闭；开启前必须手动预览；设置审计 |
| 平台日志混淆 | 用户误以为清理了平台库 | UI/文档明确区分；不改平台清理实现 |

**回滚：**

- 本计划不新增数据库表/列，只写 `platform_settings` 键与 `audit_logs` 行；代码回滚即可。
- 紧急停用：`PUT /api/logs/server-cleanup/settings` 设 `server_log_auto_enabled=false`；删除路由/按钮不影响平台启动。
- 已删除的宿主机/容器日志无法恢复；回滚只恢复功能，不恢复数据。
- 若新蓝图导致启动失败：移除 `server_log_bp` 注册即可；服务层无启动副作用。
- 若自动清理异常：`run_daily` 已吞异常；仍可在 `_run_loop` 中移除调用作为兜底。

## 十一、假设与未决项

- 主机互斥使用跨进程文件锁（`fcntl.flock` / Windows `LockFileEx`），不依赖单进程假设：同一主机键在多个 worker/进程间同样互斥，进程退出自动释放。webapp 与 `deploy.py` 共享同一 `resource_locks` 模块（`scripts/` 置于 `sys.path` 最前，并校验符号与文件路径）。
- 假设目标机为 GNU coreutils + bash；缺失时安全失败，不降级。
- 假设 `clear_log_dir` 是服务自身日志目录；共享目录按主机+路径去重，清理会影响共用该目录的所有服务（preview 显示 services 列表）。
- 未决：是否为 `clear_log_dir` 在服务表单增加路径合法性即时校验。建议后续单独做，避免本次改动部署语义；本功能在扫描时拒绝非法路径并显示原因。
- 已收敛：`deploy.py` 的 `clear_log_dir` 路径已 `shlex.quote`；其余插值点（`version`/`previous_version`、`compose_path`、`image_name`、`remote_tmp_dir`、静态归档的 `rm -rf`/`mv`）仍待独立安全加固，本计划不混入。
- 未决：是否需要“设备页跳到日志中心并预选主机”。默认不做；如做，仅传 `server_id` 查询参数，不复制抽屉。
