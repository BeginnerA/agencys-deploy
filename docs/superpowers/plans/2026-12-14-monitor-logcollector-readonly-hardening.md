# monitor/log_collector 只读远端命令面盘点与加固

日期：2026-12-14
基线：`7de6759`（工作树干净）
范围：`webapp/monitor.py`、`webapp/log_collector.py` 中所有远端命令构造点，
以及从这两个文件直接调用、会生成远端命令的 helper（`jar_probe.build_probe_cmd`、
`tomcat_instance.read_manifest`、`remote_operation.inspect`）。

## 一、边界与结论

- 本包只处理**只读探测/采集**命令：`docker ps/logs/stats`、`journalctl`、
  `curl`、`/dev/tcp`、`readlink`、`cat`、`systemctl show`、`/proc/*`。
  没有新增删除类命令，没有改轮转、游标推进、重试/跳过、指标口径或命令动词。
- 不适用 `deploy_safety.validate_remote_path`：这些值不是发布写入路径，
  加路径白名单会改变现有探测行为。
- 所有动态值统一走 `shlex.quote`，数值统一 `int()` 收敛；不再手工拼单引号。
- 两处单引号内裸插已修复：`log_collector.py` 的 `docker logs --since '{last_ts}'`
  （二阶通道，见第三节说明）、`monitor.py` 的 TCP 兜底 `hp`（该值已先经 `int()`，
  属规则统一而非可直达入口）。
- `journalctl --since` / `docker logs --since` 的取值格式未变；合法输入下
  `shlex.split` token 序列与加固前完全一致（见第四节）。

## 二、monitor.py 远端命令构造点

| # | 位置 | 命令/片段 | 动态输入 | 输入归属 | 动作 | 加固前 | 处置 |
|---|------|-----------|----------|----------|------|--------|------|
| M1 | `_probe_health_via_ssh` L175 | `N={qn}` | 服务显示名 | DB `services.name`（管理端配置） | 只读探测 | `shlex.quote` | 保持 |
| M2 | `_probe_health_via_ssh` L176 | `hp = int(hp)` | 健康端口 | DB / `runtime_config.port` | 只读探测 | `int()` | 保持，作为类型收敛 |
| M3 | `_probe_health_via_ssh` L179/L185 | `{target}`（curl URL） | `hp` + `health_url` | DB（管理端配置） | 只读探测 | `shlex.quote` | 保持 |
| M4 | `_probe_health_via_ssh` L193 | `timeout 2 bash -c {tcp_payload}` | `hp` | DB，已经 `int()` | 只读探测（TCP connect） | **手工单引号内裸插 `{hp}`** | **改为 `shlex.quote("exec 3<>/dev/tcp/127.0.0.1/"+str(hp))`** |
| M5 | `_probe_health_via_ssh` L196-227 | `( body ) & ... wait` | 上述 body | 内部拼接 | 只读探测 | 拼接 | 保持；body 已在各字段处引用 |
| M6 | `_probe_war_evidence` L243-249 | `readlink -f ...; printf ...; cat ...` | `app_home` | `runtime_config.app_home`（管理端配置） | 只读 | `shlex.quote` | 保持 |
| M7 | `_probe_war_evidence` L236-241 | `read_manifest` / `inspect` 委派 | `app_home` / `instance_id` | 配置 / 远端归属清单 | 只读 | helper 内 `shq`（`shlex.quote`） | 保持 |
| M8 | `_probe_server_full` L316-318 | `grep -xF -e <svc>...` | 服务名集合 | DB `service_name` | 只读 | `shlex.quote` | 保持 |
| M9 | `_probe_server_full` L317-319 | `$PS`、`$N` 变量展开 | `docker ps` 回传容器名 | 远端回传 | 只读 | shell 变量；Docker 名称字符集受限 | 保持 |
| M10 | `_probe_server_full` L322 | `docker ps -a --format ...` | 无 | 内部常量 | 只读 | 常量 | 保持 |
| M11 | `_probe_server_full` L326-330 | 主机指标命令 | 无 | 内部常量 | 只读 | 常量 | 保持 |
| M12 | `_probe_server_full` L331-336 | `build_probe_cmd(units)` | `unit` / `app_home` | DB / `runtime_config` | 只读 | helper 内 `shlex.quote` | 保持 |
| M13 | `_probe_server_full` L368-370 | 4 条扩展指标命令 | 无 | 内部常量 | 只读 | 常量 | 保持 |
| M14 | `_ssh_exec_multi` L129-130 | 执行调用方传入的 `cmds` | 调用方构造 | 本文件内 | 传输层 | 不构造命令 | 保持 |

补充说明：

- M9 的 `$N` 由 `docker ps` 的 `{{.Names}}` 经 `grep -xF` 精确过滤得到，随后作为
  多个参数展开给 `docker stats`。Docker 容器名只允许字母、数字、`_`、`.`、`-`，
  不含空格/通配符；这里保留多参数展开是原命令语义，不做额外引号。
- `_probe_war_health` 使用 paramiko `direct-tcpip`，不生成 shell 命令。
- `_probe_health_via_ssh` 的 `hp` 在 L176 已 `int()`，正常配置下 L193 的裸插
  实际无法带入引号；本次仍按“禁止手工单引号”统一为 `shlex.quote`，作为纵深防御。

## 三、log_collector.py 远端命令构造点

| # | 位置 | 命令/片段 | 动态输入 | 输入归属 | 动作 | 加固前 | 处置 |
|---|------|-----------|----------|----------|------|--------|------|
| L1 | `_build_journal_cmd` L106-113 | `journalctl -u <unit> --since=<arg> ... -n <N>` | `unit`、`since_arg`、`max_lines` | DB 单元 / 内部 `_journal_since` / 配置 | 只读采集 | `unit` 已 quote；`since_arg` **手工拼单引号**；`max_lines` 已 `int()` | `since_arg` 改 `shlex.quote`；其余保持 |
| L2 | `_build_docker_logs_cmd` L182-190 | `docker logs --since <ts> -t <container> 2>&1 \| tail -n <N>` | `last_ts`、`container`、`max_lines` | DB `log_scan_state.last_ts` / `docker ps` 回传 / 配置 | 只读采集 | **`last_ts` 单引号内裸插**；`container` 已 quote；`max_lines` 裸插 | **`last_ts`/`container` 统一 `shlex.quote`，`max_lines` `int()` 收敛** |
| L3 | `_collect_host` L418-419 | `docker ps --format '{{.Names}}\|{{.Image}}'` | 无 | 内部常量 | 只读采集 | 常量 | 保持 |
| L4 | `_collect_host` L449 | `echo <marker>` | `token`、`container` | 内部随机 token / `docker ps` 回传 | 只读采集（stdout 标记） | `shlex.quote(_marker(...))` | 保持 |
| L5 | `_collect_host` L462-464 | `echo <journal marker>` + `_build_journal_cmd` | `unit` | DB 单元 | 只读采集 | `shlex.quote` + helper | 保持 |
| L6 | `_collect_host` L466 | `"; ".join(parts)` | 上述片段 | 内部拼接 | 只读采集 | 拼接 | 保持；片段各自已引用 |
| L7 | `_collect_host` L471 | `self.ssh_func(..., cmd)` | `cmd` | 本函数 | 传输层 | 不构造命令 | 保持 |
| L8 | `_collect_container` L561-563 | `_build_docker_logs_cmd` + `self.ssh_func` | 同上 | 同上 | 只读采集 | 已改 helper | 保持 |

补充说明：

- `token = secrets.token_hex(4)` 为内部随机值；`container` 来自 `docker ps` 回传。
  marker 只通过 `echo` 输出，且整段经 `shlex.quote`，不构成命令注入面。
- `_marker` / `_split_marker_output`（L158-180）是**输出分段协议**，不是命令
  构造点；marker 进入命令的唯一路径是 L449/L462 的 `shlex.quote`。
- `_load_scan_states`（L539-556）是 SQLite 参数化查询；`_build_log_file_path`
  （L79-81）是本地文件路径；`_journal_since`（L87-103）只返回游标字符串，
  不生成命令。
- `log_scan_state.last_ts` 的唯一写入方是 `_update_scan_state`，取值来自
  `_cursor_from_ts`（`datetime.isoformat()`）。正常采集链路下该字段不可能带引号，
  因此加固前的裸插并非当前可直接利用的执行入口；本项关闭的是**二阶通道**——
  数据库被外部改写或将来新增写入方时，游标文本会直接进入远端 shell。
  同一函数里 `container` 与 `max_lines` 的收敛（`shlex.quote` / `int()`）
  把三条动态输入统一到同一条规则上。
- `_archive_and_cleanup_files` / `run_manual_cleanup` 只操作本地文件和 SQLite，
  不在本包远端命令面内。

## 三之二、候选行中“不是远端命令构造点”的说明

monitor.py：

| 位置 | 内容 | 为什么不是命令构造点 |
|------|------|----------------------|
| L376、L858、L942、L1110 | `print(..., file=sys.stderr)` | 本机日志输出，不下发远端 |
| L404、L418 | `requests.post/get(f"{base}/nacos/...")` | HTTP 客户端请求，不经过 shell |
| L489 | `full_url = f"http://{host}:{port}{url}"` | 本机 HTTP 探活 URL |
| L1131 | `"instance_home": f"{cfg['app_home']}/instance"` | 返回给前端的展示字段 |
| L1241 | `url.format(ip="")` | 静态托管服务的 HTTP GET URL |
| `_probe_war_health` | paramiko `direct-tcpip` | 直接 TCP 通道，无 shell 命令 |
| `_SSHConnectionPool.get_client` | paramiko `connect(...)` | SSH 连接参数，不拼 shell |
| `_ssh_exec_multi` / `_ssh_exec` | `exec_command(cmd)` | 传输层，只执行调用方已构造的命令 |

log_collector.py：

| 位置 | 内容 | 为什么不是命令构造点 |
|------|------|----------------------|
| L79-81 | `_build_log_file_path` | 本地归档文件路径 |
| L87-103 | `_journal_since` | 仅生成 `@epoch` 游标字符串 |
| L158-180 | `_marker` / `_split_marker_output` | 输出分段协议，不拼接命令 |
| L230、L243、L251、L799、L815、L1065 | `print(..., file=sys.stderr)` | 本机日志输出 |
| L350-351 | `SELECT ... IN ({placeholders})` | SQL 参数占位符，不是远端命令 |
| L539-556 | `SELECT ... FROM log_scan_state` | SQLite 参数化查询 |
| L625 | `f"{env_name}/{service}"` | 事件/展示字符串 |
| L758-761、L841-919、L927-1036 | 归档、压缩、清理本地文件与 SQLite | 本地存储维护，不连远端 |

## 四、时间格式兼容性（token 对账）

对账方法：同一份合法输入分别构造“加固前命令文本”和“加固后命令文本”，
用 `shlex.split` 比较 token 序列。结果：

| 输入 | 加固前 token 数 | 加固后 token 数 | 是否一致 |
|------|-----------------|-----------------|----------|
| `docker logs --since '2026-12-14T10:30:45.123457+00:00' -t hqb-auth ...` | 11 | 11 | 一致 |
| `docker logs --since 5m -t hqb-auth ...`（无游标） | 11 | 11 | 一致 |
| `journalctl ... --since='@123' ...` | 10 | 10 | 一致 |
| monitor TCP 兜底 `timeout 2 bash -c 'exec 3<>/dev/tcp/127.0.0.1/9210'` | 5 | 5 | 一致；脚本体始终是单个参数 |

恶意/含元字符值的变化（预期，不是回退）：

| 值 | 加固前 | 加固后 |
|----|--------|--------|
| `last_ts = 2026-01-01T00:00:00+00:00'; touch /tmp/p; echo '` | 15 token，`touch` 成为独立命令词 | 11 token，整段是一个 `--since` 参数 |
| `container = svc; touch /tmp/p; echo done`（裸插场景） | 多 token，`touch` 独立 | 一个 `-t` 参数 |
| `journal since = @123; touch /tmp/p; echo done` | 旧实现手工转义单引号，本身安全（10 token） | 10 token，整段一个 `--since` 参数 |

`docker logs --since` 仍使用原有 ISO 游标文本，`journalctl --since` 仍使用
`@<epoch>`；没有改格式、没有改边界语义。`_journal_since` 的 `-1s` 与客户端
`min_us` 去重逻辑未动。

## 五、用例与变异自证

新增 `tests/test_monitor_logcollector_hardening.py`（14 条）：

- `MonitorHealthCommandTest::test_tcp_fallback_payload_is_single_quoted_token`
  —— TCP 兜底脚本体是单个 token，真实 `bash` 执行输出 `down`。
- `MonitorHealthCommandTest::test_hostile_service_name_and_url_do_not_execute`
  —— 恶意服务名/健康 URL 不产生 `touch` 动作。
- `MonitorHealthCommandTest::test_hostile_port_is_rejected_before_command`
  —— 非数字端口在 `int()` 处拒绝，未发起 SSH。
- `DockerLogsCommandTest::test_legal_timestamp_tokens_unchanged`
- `DockerLogsCommandTest::test_legal_no_cursor_tokens_unchanged`
- `DockerLogsCommandTest::test_hostile_timestamp_cannot_execute`
- `DockerLogsCommandTest::test_hostile_container_cannot_execute`
- `DockerLogsCommandTest::test_non_numeric_max_lines_is_rejected`
- `DockerLogsCommandTest::test_collect_container_call_site_uses_hardened_command`
- `DockerLogsCommandTest::test_collect_host_call_site_uses_hardened_command`
- `JournalCommandTest::test_legal_since_tokens_unchanged`
- `JournalCommandTest::test_hostile_since_cannot_execute`
- `JournalCommandTest::test_hostile_unit_cannot_execute`
- `JournalCommandTest::test_collect_host_journal_call_site_uses_hardened_command`

真实执行方式：命令写入仓库外临时目录的 `remote.sh`，前置 fake
`docker`/`journalctl`/`curl`/`timeout` 函数，再 `bash remote.sh`；断言探针文件
`pwned` 未创建。临时目录在用例 `addCleanup` 中删除。
`bash` 缺失时 `setUp` 用 `assertIsNotNone(BASH, ...)` 直接判失败，不做静默跳过。

变异自证（临时改坏 → 定向用例转红 → 同脚本恢复，均 `restored=True`）。
下表「转红用例数」为按整个测试类跑出的实测失败条数：

| 变异 | 转红用例数 | 真实失败输出 |
|------|-----------|--------------|
| 去掉 `bash -c` 脚本体 `shlex.quote` | 1 | `'exec 3<>/dev/tcp/...' not found`，token 被拆成 `exec`/`3<>...` |
| `last_ts` 改回手工单引号 | 3 | `touch` 出现在 token 列表 + 两处「恶意值产生了额外 shell 动作」 |
| 去掉容器名 `shlex.quote` | 2 | `True is not false : 恶意值产生了额外 shell 动作`（探针文件被创建） |
| 去掉 `journal since` `shlex.quote` | 1 | `touch` 出现在 `--since=@123;` 之后的 token 列表 |
| 去掉 `max_lines` `int()` | 1 | `AssertionError: ValueError not raised` |
| `_collect_host` 调用点绕开 helper | 1 | `test_collect_host_call_site_uses_hardened_command` 转红 |
| `_collect_container` 调用点绕开 helper | 1 | `test_collect_container_call_site_uses_hardened_command` 转红 |

首轮回修记录：最初两版用例把 payload 自身含单引号的值直接塞进裸插位置，反而
替旧实现闭合了引号，去掉 `shlex.quote` 仍然全绿；改为裸插场景用 `_hostile_raw`
（不预设引号上下文）、既有单引号场景用 `_hostile`（先闭合再执行）后全部转红。
两个调用点变异证明用例检查的是**最终下发的命令文本**，而不只是 helper 返回值。

## 六、未验证面

- 未连接真实服务器、未执行真实 `ssh`/`docker`/`journalctl`；所有执行均为本地
  fake 命令 + RFC5737/`127.0.0.1` 替身。
- `docker logs --since` 对 Docker 各版本时间解析差异未做端到端验证；本包只保证
  传给远端的时间文本与旧实现一致。
- `$N` 多容器展开依赖 Docker 容器名字符集；若未来允许自定义容器名含空白，
  需要另做 shell 数组化处理（当前 Docker 命名规则不允许）。

## 七、执行记录

- 新增用例：`tests/test_monitor_logcollector_hardening.py` → `14 passed`
- 相关既有用例（monitor/log/health/war/realtime）→ `134 passed`
- 全量门禁：`.venv/Scripts/python.exe scripts/quality_gate.py` → `rc=0`；
  `1396 passed, 1 skipped, 99 subtests passed`；Python 语法 172 文件、
  ruff 无告警、前端 31 个 JS 语法 + 13 个用例通过。
- 变异自证 7 项全部转红并恢复（`restored=True`），未留下临时文件。
- 独立复核（工作树静止、无并发 python 进程下重跑）：
  `tests/test_monitor_logcollector_hardening.py + tests/test_log_journal.py`
  → `26 passed in 3.51s`；全量门禁 → `rc=0`、
  `1396 passed, 1 skipped, 99 subtests passed in 142.17s`、Python 语法 172 文件、
  ruff 无告警、前端 31 个 JS 语法 + 13 个用例。计数与本文一致。
- 穷尽性对账：本文件内所有 f-string 插值点已逐条归类为「远端命令构造」或
  「本机输出 / HTTP 客户端 / 本地路径 / 参数化 SQL / 展示字段」，
  后者清单见第三节之二。
- 远端命令构造点的实际入口只有 4 个执行函数：`monitor._ssh_exec`、
  `monitor._ssh_exec_multi`、`LogCollector.ssh_func`（生产注入
  `monitor._ssh_exec`）、`_probe_war_evidence` 里的 `_ExecAdapter.exec`；
  这 4 个调用点收到的命令文本已全部由表内构造点产出。
