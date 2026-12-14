# 发布链远端命令加固实施记录

**目标：** 在不改变正常发布语义的前提下，封堵 `deploy.py`、`deploy_strategies/*`、`deploy_pipeline.py`、发布相关脚本与 Web/Agent 入口中「外部字符串进入远端 shell」的注入面；版本号与远端路径在入口和执行器两层校验，所有插值按单个 shell 参数引用。

**范围：** 远端命令构造与远端路径/版本入参；不含前端、告警、日志采集等只读链路的逐点改造。

**结论：** 本轮已完成清单内远端命令构造点的引用与校验；正常输入通过 `shlex.split` 逐 token 对比保持一致；删除动词与执行语义未改；密码仍只走 stdin。

## 一、清单方法

1. 对 `deploy.py`、`deploy_strategies/*.py`、`deploy_pipeline.py`、`scripts/*.py`、`agent/tools.py`、`webapp/routes/*.py` 反向搜索：
   - `server.exec(`、`server.try_exec(`、`client.exec_command(`、`exec_command(`
   - `f"docker `、`f"rm `、`f"mv `、`f"chmod `、`f"mkdir `、`f"tar `、`f"systemctl `
   - `.format(`、`% (`、命令字符串 `+`
2. 逐点标注插值来源（管理端配置 / 操作者或 Webhook 入参 / 远端返回值 / 平台派生 / 常量）与风险（只读探测 / 写入 / 删除 / 启停 / 权限）。
3. 所有动态插值统一走 `shlex.quote`（Tomcat 锁链路既有 `shq` 等价实现）；路径类配置先在 `Deployer` / 静态策略初始化时做边界校验。
4. `RemoteServer.exec`、`try_exec` 是统一执行汇点（`deploy.py:451`、`deploy.py:487-493`），其自身不构造命令；风险由各调用点负责。

## 二、远端命令注入面清单

| 位置（file:line） | 插值来源 | 风险 | 处置 |
| --- | --- | --- | --- |
| `deploy.py:122-125`（`get_current_remote_version`） | `services.service_name`（管理端配置） | 只读探测 | `name=^/...$` 整体 `shlex.quote`；`--format` 常量引用 |
| `deploy.py:723`、`deploy.py:795` | 镜像名 = registry 配置 + 已校验版本 | 拉取（写本地镜像） | `shlex.quote` |
| `deploy.py:728-742`、`deploy.py:797-807` | `docker_compose_path`（管理端配置）、`service_name` | 停/删/启容器 | 路径初始化校验 + `shlex.quote`；删除动词保持 `stop/rm -f/up -d` 原语义 |
| `deploy.py:752-767`（`remove_orphan_container`） | `service_name`；`cid` 为远端返回 | 查询、`docker rm -f` | filter 整体引用；`cid` 与 format 引用 |
| `deploy.py:779-783`（`clear_project_logs`） | `clear_log_dir`（管理端配置） | 删除普通文件（`find -delete`） | `validate_remote_path` + `shlex.quote`；未改删除动词 |
| `deploy.py:821-828`（登录检查） | `registry.host`（管理端配置） | 只读检查 | host 以 Python 字面量 `!r` 传入 `-c` 程序，整个程序 `shlex.quote` |
| `deploy.py:842-846`（`docker login`） | host / username（管理端配置） | 认证 | 参数引用；密码仅 `stdin_data`，未进入命令行 |
| `deploy.py:944-950`（镜像传输） | `remote_tmp_dir`（校验后）、平台派生 tar 名 | `mkdir`、`docker load` | 路径引用；SFTP 路径非 shell |
| `deploy_strategies/process_service.py:124` | `app_home`（运行时配置） | 只读查询版本 | `shlex.quote` |
| `deploy_strategies/process_service.py:140-178` | `jars_dir`、`app_home`、`unit`（运行时配置） | 预检、启停前检查 | 引用；`command -v systemctl` 为常量 |
| `deploy_strategies/process_service.py:198-211` | `jars_dir` + 已校验版本、远端 sha | 写上传目录、只读校验 | 引用 |
| `deploy_strategies/process_service.py:230-257` | `jars_dir` + 版本、平台派生 tmp/tar、远端 sha | 解压、`rm -rf` 暂存、原子 `mv` | 引用；删除/移动语义未改 |
| `deploy_strategies/process_service.py:307-325` | `unit`、`jars_dir` + 版本、`app_home` | 停/启、切 CURRENT、写版本 | 引用 |
| `deploy_strategies/process_service.py:364` | `unit` | 只读 journal | 引用；行数为内部整数 |
| `deploy_strategies/process_service.py:389-420` | `previous_version`（已校验）、`jars_dir`、`unit` | 回滚切换、启停 | 引用 |
| `deploy_strategies/python_process.py:31-32` | 常量 | 预检 | 无插值 |
| `deploy_strategies/python_process.py:51-114` | `jars_dir`/`app_home` + 已校验版本、requirements 配置、远端 sha | 建 venv、装依赖、`rm -rf` 损坏 venv、写标记 | 引用；删除范围仍仅 venv/标记 |
| `deploy_strategies/remote_operation.py:104` | 调用方命令 + 令牌/stdin | 统一受锁执行 | 调用方负责引用；令牌只走 stdin |
| `deploy_strategies/remote_operation.py:124` | 锁目录（由实例标识派生） | `mkdir` | `shq` |
| `deploy_strategies/remote_operation.py:273` | 锁 owner/phase/result 路径 | 只读检查 | `shq` |
| `deploy_strategies/remote_operation.py:319` | gate 路径、脚本内容（含校验摘要） | `flock` 内恢复 | 路径与整段脚本均 `shq`；摘要先做十六进制白名单 |
| `deploy_strategies/static_archive.py:98-107` | `site_root`、`backup_dir`、`zip_prefix`（管理端配置） | 只读查询版本 | 初始化校验 + 引用；正则模式整体引用 |
| `deploy_strategies/static_archive.py:134-157` | `site_root`、`backup_dir`、`tmp_dir`、平台派生 zip | 预检、上传前测尺寸 | 引用 |
| `deploy_strategies/static_archive.py:205-215` | staging 路径、zip、`entry_file`（管理端配置） | 解压、定位入口 | 引用；远端返回入口后续再引用 |
| `deploy_strategies/static_archive.py:232-243` | 远端入口、staging/prev/site_root、`file_mode`、已校验版本 | `rm -rf`、`mv`、`chown/chmod`、写版本 | 引用；`rm -rf/mv` 语义与顺序未改 |
| `deploy_strategies/static_archive.py:272` | `site_root`、`entry_file`、已校验版本 | 只读验证 | 引用 |
| `deploy_strategies/static_archive.py:285-310` | `site_root`、prev/staging、backup zip、已校验版本 | 快照还原 / 重解压回滚 | 引用；删除动词未改 |
| `deploy_strategies/tomcat_instance.py:25-38` | `tomcat_home`、`app_home`（运行时配置） | 只读模板/归属清单 | `shq` |
| `deploy_strategies/tomcat_instance.py:93-107` | 归属清单内相对路径、`unit`（配置） | 只读漂移核对 | `shq` |
| `deploy_strategies/tomcat_instance.py:156` | `app_home` 派生维护文件 | 只读 | `shq` |
| `deploy_strategies/tomcat_lifecycle.py:78` | `app_home` | 只读快照 | `shq` |
| `deploy_strategies/tomcat_lifecycle.py:135-156` | `app_home` + 已校验版本、operation id、sha | 存在性检查、暂存上传、校验 | `shq`；operation id/摘要由平台生成 |
| `deploy_strategies/war_tomcat.py:95-100` | `app_home` | 只读 CURRENT/版本 | `shlex.quote` |
| `deploy_strategies/go_binary.py:24`、`rust_binary.py:25` | 远端产物路径（`jars_dir` + 已校验版本） | `chmod` | `shlex.quote` |
| `deploy_strategies/jar_service.py:29`、`node_process.py:25,30` | `java_bin`/`node_bin`、解压目录（配置/平台派生） | 预检、`chmod -R` | `shlex.quote` |
| `scripts/health_check.py:65` | 端口（整数）、SSH 配置 | 只读 TCP 探测 | 端口 `int()`；命令常量 |
| `scripts/health_check.py:102,117` | `services.service_name` | 只读容器状态/日志 | filter 整体与容器名 `shlex.quote` |
| `webapp/routes/tomcat_routes.py:73` | 实例标识派生的锁路径 | 只读 owner 摘要 | `shq` |
| `webapp/routes/deploy_routes.py:59-101` | 任务 `version`/`previous_version`（操作者入参） | 进入发布链 | 入口 `validate_version` + 中文 400；命令层仍引用 |
| `webapp/routes/deploy_enhance_routes.py:88-95` | 定时任务 `version`/`previous_version` | 排队后进入发布链 | `validate_version` + 400 |
| `webapp/routes/deploy_enhance_routes.py:148-155` | 定时任务更新字段 | 同上 | 字段存在即校验 + 400 |
| `webapp/routes/deploy_enhance_routes.py:800-812` | Webhook `version` | 外部 CI 直接创建任务 | `validate_version` + 400 |
| `webapp/routes/deploy_enhance_routes.py:221-265` | 历史计划 `version`/`previous_version` | 手动执行建任务 | 同一 `validate_version` + 400 `invalid_version`，不建任务 |
| `webapp/deploy_scheduler.py:310-360` | 历史计划 `version`/`previous_version` | 定时 tick 建任务 | 复用 `validate_version`，校验失败不建任务 |
| `scripts/build.py:455,614-618` | 流水线/CLI `version` 替换进 `${VERSION}` | 本机 shell 注入 | `build_project` 入口单点 `validate_version`，在任何命令前拦截 |
| `webapp/log_collector.py:111,440-444,559-561` | 容器名、unit、时间游标 | 只读采集 | 现状已对容器/unit/游标引用；本轮未纳入逐点回归（见第八节） |
| `webapp/monitor.py:130` 及探测命令 | 服务名、路径、端口 | 只读监控 | 本轮未纳入逐点改造（见第八节） |
| `scripts/build.py:455` | 构建命令（管理端配置） | 本机构建，非远端 shell | 仅记录；`shell=True` 属构建配置能力，不在远端加固范围 |

**结论：** 清单内会进入远端 shell 的动态插值均已引用；删除类命令只改变引号形式，未新增/替换删除动词，也未引入 `eval`。

## 三、版本号白名单

### 3.1 真实来源与格式

| 来源 | 证据 |
| --- | --- |
| CLI 手动输入 | `deploy.py:1564-1565`（示例 `1.0.29` / `1.0.28`） |
| 流水线全局/服务级覆盖 | `deploy_pipeline.py:441-442`；`docs/usage.md` 4.4 |
| Web 创建任务 | `webapp/routes/deploy_routes.py:59-60` |
| 定时发布 | `webapp/routes/deploy_enhance_routes.py:88-90, 148-155` |
| Webhook 外部 CI | `webapp/routes/deploy_enhance_routes.py:800-812` |
| 自动版本 | `deploy.py:1609`、`deploy_pipeline.py:124`；自动生成 patch+1 数字版本 |
| 真实测试/文档样例 | `1.0.29`、`20261012`、`20261012-2`、`v1.0.0`、`1.0.0+build.1`、`release-1` |

### 3.2 规则

`deploy_safety.validate_version`：

```text
^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$
```

- 允许：字母、数字、`.`、`_`、`-`、`+`；必须以字母或数字开头；最长 128。
- 拒绝：空白、`/`、单双引号、`;`、`$`、反引号、`&`、`|`、`(`、`)`、`<`、`>`、`\`、换行、以 `-` 开头等。
- 空值/`None` 原样放行（兼容首次发布与可选字段）；不做截断、不做静默清洗。

### 3.3 校验位置

1. `Deployer.__init__`：所有发布执行路径的最终闸门（`deploy.py:543-544`）；路径校验前置到 Nacos 客户端初始化之前。
2. Web 创建任务：`webapp/routes/deploy_routes.py:97-101`，返回中文 400 + `code=invalid_version`。
3. 定时任务创建/更新：`webapp/routes/deploy_enhance_routes.py:90-95, 151-155`。
4. Webhook：`webapp/routes/deploy_enhance_routes.py:807-812`。
5. 历史计划手动执行：`webapp/routes/deploy_enhance_routes.py:221-232`，任务表不新增。
6. 调度器 tick：`webapp/deploy_scheduler.py:310-360` 复用同一 `validate_version`。
7. 本机构建：`scripts/build.py:984-990` 的 `build_project` 入口在任何配置读取/取锁/命令之前校验。
8. 命令层仍使用 `shlex.quote`，即使绕过入口也不能产生第二个动作。

## 四、远端路径边界

`deploy_safety.validate_remote_path` 对以下配置执行：

- `deploy.remote_tmp_dir`（`deploy.py:563`）
- `clear_log_dir`（`deploy.py:567-568`，执行前再次校验 `deploy.py:779`）
- `deploy.docker_compose_path`（仅容器模式，`deploy.py:570-571`）
- `site_root`、`backup_dir`、静态发布 `remote_tmp_dir`（`deploy_strategies/static_archive.py:51-64`）

规则：

1. 空值：必填项拒绝；`clear_log_dir` 可空（空表示不清理）。
2. 首尾空白显式拒绝（错误文案点名「首尾空白」），不做静默裁剪；返回值始终是入参原值。
3. 拒绝控制字符（`\x00`、`\n`、`\r`）。
4. 必须为绝对路径（`/` 开头）；相对路径、`~/` 拒绝。
5. `posixpath.normpath` 后先把恰好两个前导斜杠折叠为单斜杠（Linux 上 `//etc` 等价 `/etc`），再判定根目录与关键前缀；判定副本不回写入参。
6. 规范化后等于 `/` 拒绝。
7. 规范化后命中系统关键前缀拒绝：`/bin`、`/sbin`、`/usr`、`/boot`、`/dev`、`/proc`、`/sys`、`/etc`、`/root`、`/run`、`/var/run`、`/lib`、`/lib64`、`/var/lib/docker`（含其子路径）；不拦 `/var` 本身。
8. 其余绝对路径保持可用；`..` 只有在规范化后落入上述禁用范围时才拒绝，避免误伤既有目录名。

真实样例通过：`/data/docker/docker-compose.yml`、`/tmp/platform-deploy`、`/data/1panel/www/sites/example.com/index`、`/srv/site/index`、`/opt/apps/app-api`、`/data/logs`、`/data/docker/app-api/logs`、`/data/site dir/index`、`/data//site`、`/var/lib/docker/../data`、`/var/log/app`。

拒绝样例：空、`data/logs`、`./data/logs`、`~/.docker`、`/`、`//etc`、`//root/x`、`//bin`、`//var/lib/docker/y`、`/bin`、`/etc/passwd`、`/root/.ssh`、`/lib`、`/lib64`、`/run`、`/var/run/app`、`/var/lib/docker/overlay2`、`/data/../etc`、`/data/../../root`、带换行路径、带首尾空白的路径。

## 五、引号策略

- 统一使用 `shlex.quote`（Tomcat 锁链路使用既有 `shq`）；一个动态值对应一个完整 shell 参数。
- 既有单引号上下文（`--filter 'name=^/...$'`、`--format '{{...}}'`）不再手工嵌套单引号，而是先拼出完整参数值，再整体 `shlex.quote`。
- `--filter` 的空格、单引号、分号、`$( )`、反引号、`&` 均被包在同一 token 内；`--format` 的 Go 模板花括号不受影响。
- 密码/私钥/环境变量内容不进入命令行：`docker login` 保持 `--password-stdin`，密码经 `stdin_data`。
- 只读探测与写入/删除命令采用同一引用规则；未引入 `eval`。

## 六、兼容性守卫

### 6.1 方法

- 基线是加固前工作树的人工快照（`tests/fixtures/deploy_command_baseline.json`），没有自动生成入口；可信度由用例里的逐命令 `shlex.split` token 对账保证，不是由生成脚本保证。
- 覆盖：容器 update/rollback/orphan/login/镜像传输/has_image/image_id、静态 check/transfer/switch/verify/rollback/版本查询、进程族 transfer、健康检查、版本查询。
- 正常输入：`app.api-1`、`registry.example.com/ns/app-api:1.0.29`、`/data/docker/docker-compose.yml`、`/data/1panel/www/sites/example.com/index`、`20261012`、`达人端-20261012.zip`、`/opt/apps/app-api`。
- 断言方式：每类命令数量一致，逐条 `shlex.split` 后 token 列表完全一致。

### 6.2 结论

- 正常输入加固前后 token 一致；仅引号形式变化。
- 唯一有意差异：含空格路径 `/data/site dir/index` 在加固前被拆成多个 token，加固后为单个 token（修复项，不是回退）。
- `static_archive` 的 `rm -rf`、`mv`、`chmod/chown`、`find -delete` 语义未改；未把 `find -type f -delete` 改成 `rm -rf`；未增加删除范围。
- 镜像 pull、compose `stop/rm -f/up -d`、systemd `stop/start/restart`、`docker load` 等动作与顺序未改。

## 七、验收与变异实验

新增 `tests/test_deploy_command_hardening.py`，共 27 个用例、93 个子用例：

- 单引号上下文：6 组恶意 `service_name`（分号、`$( )`、反引号、单引号、空格、`&`）在真实 Git Bash 中执行生成的 `.sh`，断言只有一个 filter token 且未创建标记文件。
- 绕过入口：直接设置恶意 `service_name` 调用 `update_container`，执行捕获的 compose 命令，断言未产生额外动作。
- 进程传输探针：`ProcessServiceStrategy.transfer` 的 `test -f` 路径含 `; touch <探针>`，真实执行远端脚本，断言探针文件未创建且路径为单 token。
- 密码：断言 `S3cr3t!` 不在命令行，且 stdin 恰为密码 + 换行。
- 版本白名单：真实格式全部通过；危险格式全部拒绝。
- 路径边界：真实路径全部通过；根/相对/关键前缀/双斜杠前缀全部拒绝；首尾空白显式拒绝且不静默裁剪。
- 初始化顺序：脏版本/脏路径在 `NacosClient` 初始化之前抛错。
- 构建前拦截：`build_project` / `deploy_pipeline.build_services` 收到脏版本时零命令调用。
- token 兼容性：容器、静态、进程、健康检查、版本查询逐 token 对比基线。
- 服务端入口：任务、定时任务创建/更新、Webhook、历史计划手动执行、调度器 tick 均对恶意版本返回中文 400（或跳过 tick），且任务表不新增。

变异实验（改坏后恢复）：

| 变异 | 预期 | 实际 |
| --- | --- | --- |
| `deploy.py` filter 去掉 `shlex.quote` | 注入用例转红 | `6 failed, 1 passed`，filter 被拆成 `[name=^/x]` |
| `health_check.py` filter 去掉 `shlex.quote` | 健康检查注入用例转红 | `6 failed, 1 passed`，filter 被拆成 `[name=^x]` |
| 版本正则改为 `^.+$` | 拒绝用例转红 | `17 failed, 3 passed, 1 subtest passed` |
| 清空关键路径前缀表 | 路径拒绝用例转红 | `17 failed, 3 passed, 16 subtests passed` |
| 关闭 `//` 前导斜杠折叠 | 双斜杠拒绝用例转红 | `4 failed, 4 passed, 46 subtests passed`；`//etc`、`//root/x`、`//var/lib/docker/y`、`//bin` 均 `ValueError not raised` |
| 去掉 `process_service.py` 的 `test -f` 路径引用 | 进程探针用例转红 | `1 failed`；探针文件 `pwned-probe` 被真实创建，探针命令拆成 `test -f /tmp/x; touch ... #/releases/...` |
| compose `up -d` 加 `--remove-orphans` | token 兼容用例转红 | `1 failed, 5 passed, 12 subtests passed` |
| 移除 Web 任务入口版本校验 | 入口用例转红 | `201 != 400`，`test_deploy_task_rejects_payload_version` 失败 |
| `process_service` 的 `ln -sfn` 去掉版本引用 | 绕过入口版本用例转红 | `1 failed`，`pwned-version` 被创建 |
| 密码改到命令行 | 密码用例转红 | `S3cret!` 出现在 `docker login ... --password 'S3cret!'` |

### 门禁结果

- 定向回归口径（可复现）：`python -m pytest -q -p no:cacheprovider $(ls tests/test_*.py | grep -E "deploy|static_archive|tomcat|health_check|portable|resource_lock")` → `274 passed, 97 subtests passed`。
- `scripts/quality_gate.py`：`QUALITY_GATE_RC=0`；Python 语法编译 8 个目标 / 171 个文件通过；ruff 无告警；Python 单元测试 `1382 passed, 1 skipped, 99 subtests passed`；前端 31 个 JS 语法检查 + 13 个用例通过。

## 八、本轮未修复面

1. `webapp/monitor.py` 的只读监控命令构造未逐点改造；现有实现已有部分 `shlex.quote`，但不在本轮清单与回归范围。
2. `webapp/log_collector.py` 的只读采集命令未逐点改造；现有容器/unit/游标已引用，本轮未新增专项用例。
3. 4 个无鉴权 401/403 响应体未调整（不属于命令注入面）。
4. 便携版重建/打包未执行（环境与发布动作，不在本轮代码加固范围）。
5. `scripts/build.py:455` 的本机 `shell=True` 构建命令属管理端构建配置能力，不是远端 shell 注入面；本轮只在 `build_project` 入口校验版本，未改构建命令语义。
6. 真实远端服务器、真实 ssh/docker 未执行；所有远端行为由 fake server 与本地 Git Bash 执行生成脚本验证。
7. 仓库 `data/locks/` 下历史 25 个 0 字节锁文件为既有残留（`data/` 已在 `.gitignore` 中）；本次全量门禁运行期间未观察到新增写入，历史写入路径未复现，残留文件未删除。

## 九、后续建议

- 将 `webapp/monitor.py`、`webapp/log_collector.py` 的只读命令构造纳入下一轮同类清单和 token 基线。
- 为 `service_name`、`unit`、`app_home` 等运行时配置补充与路径/版本同级的配置校验（当前依赖引用即可阻断注入，但边界错误发现较晚）。
- 在 CI 中固定运行 `tests/test_deploy_command_hardening.py` 与 `scripts/quality_gate.py`，防止后续新增命令构造点时绕过引用规范。
- 如需支持带空格的版本号或路径，应先扩展白名单/边界规则与兼容性基线，不要在各调用点局部放宽。

## 十、变更文件

- 新增：`deploy_safety.py`、`tests/test_deploy_command_hardening.py`、`tests/fixtures/deploy_command_baseline.json`、本文件。
- 修改：`deploy.py`、`deploy_strategies/process_service.py`、`deploy_strategies/static_archive.py`、`deploy_strategies/tomcat_instance.py`、`scripts/build.py`、`scripts/health_check.py`、`scripts/package_portable.py`、`webapp/deploy_scheduler.py`、`webapp/routes/deploy_routes.py`、`webapp/routes/deploy_enhance_routes.py`、`tests/test_static_archive.py`、`tests/test_cli_data_dir.py`、`docs/usage.md`。
