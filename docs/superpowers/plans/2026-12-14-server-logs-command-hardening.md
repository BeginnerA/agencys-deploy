# server_logs 远端命令面盘点与加固

日期：2026-12-14
基线：`86baf75`（工作树干净）
范围：`webapp/server_logs.py` 全部 8 个 `build_*_cmd` 远端命令构造点，
`deploy_strategies/process_config.py` / `tomcat_config.py` 的单元名派生出口，
以及预览/接入/主机视图三个读侧消费点。

本包同时处理三块：破坏性命令面加固、`build_journal_scan_cmd` 双引号内裸插、
配置面服务名到目标机 shell 的跨特权边界。三块都已落代码和用例，未 commit / push。

---

## 一、执行入口与穷尽性

远端命令的唯一实际执行链：

```
server_logs._exec(ssh_exec, ...)
  └─ ssh_exec 省缺 → server_logs._default_ssh_exec
       └─ webapp.monitor._ssh_exec
            └─ monitor._ssh_exec_multi
                 └─ paramiko client.exec_command(cmd)
```

`_exec` 的调用点即 8 个 builder 的 8 个下发点：
`_scan_one_host` L1345/L1377/L1390/L1430/L1451，
`_execute_one_host` L1732/L1752/L1764。
`_ssh_exec_multi` 不构造命令，只执行调用方已构造的字符串；
远端 shell 仍会解析该字符串，所以命令文本内的引号上下文必须由 builder 自己闭合。

穷尽性从执行入口反查：本文件内所有 `_exec` 调用都已归入下表；没有第二个
远端执行适配器。`run_daily` / `cleanup` / `_execute_locked` 只编排，不新增命令文本。

---

## 二、8 个 builder 盘点

| # | 位置 | 命令/片段 | 动态输入 | 输入归属 | 动作 | 路径进入 shell 的通道 | 加固前实际 | 处置 |
|---|------|-----------|----------|----------|------|------------------------|------------|------|
| S1 | `build_host_dir_scan_cmd` L325 | `realpath -e -- <root>`；`find -P "$rp" -xdev -type f -printf 'FILE\|%T@\|%s\|%p\n'` | `roots[]` | `services.clear_log_dir`，解析时过 `validate_log_root`（绝对路径、无 `\|`/控制字符、无 `..`、层级≥2） | 只读扫描 | **单参数**：root 经 `shlex.quote` 传给 `realpath`；之后只用变量 `$rp`，不再把路径拼回命令文本 | 已 quote；合法/恶意目录元字符均不执行 | 保持 |
| S2 | `build_host_dir_cleanup_cmd` L414 | `realpath` + `find ... -printf > $TMPL` + 两遍 `awk` + `rm -f -- "$p"` / `truncate -s 0 -- "$p"` | `root`；`retention_days`/`max_mb`（设置表，已 `int()`）；`now_ts` | root 同 S1；保留天数/单文件上限来自 `server_log_settings`，保存时按整数区间校验 | **写/删除** | **单参数 + 文件**：root 只作为 `realpath` 单参数；文件名只存在 `$TMPL` 文件里，由 `while read` 读出后作为**单个参数**交给 `rm`/`truncate`，从不进入 `awk` 程序文本或 `eval` | 文件名含 `\|` 会被 `NF==4` 静默跳过；含换行会把一条 find 记录拆成两条，续行若 `NF==3` 且命中白名单，可让 `rm/truncate` 作用到一个**不在扫描输出里的相对路径**（已用真实文件复现，见第五节） | 主 `find` 排除 `*\|*` 与 `*[[:cntrl:]]*`；另跑一次计数输出 `UNSAFE\|N`；解析器生成可见 warning；结果 JSON 增加 `warnings` 并在清理页表格展示。删除/截断动词、顺序、`--` 均未改 |
| S3 | `build_container_candidates_cmd` L525 | `docker ps -a --format '<常量>'` | 无 | 内部常量 | 只读 | 无路径 | 常量 | 保持 |
| S4 | `build_container_inspect_cmd` L582 | `docker info --format ...`；`docker inspect --format '<常量>' <id...>` | `ids[]` | `docker ps` 回传的容器 ID 列表（远端输出，属不可信输入） | 只读 | **单参数**：每个 id 经 `shlex.quote` 作为独立参数 | 已 quote；容器 ID 不进入命令语法 | 保持 |
| S5 | `build_container_log_scan_cmd` L625 | `realpath -e -- <log>`；`case "$lp" in <root>/containers/*)`；`stat/head/tail` | `log_path`、`docker_root` | `docker inspect` 的 `.LogPath` / `DockerRootDir`（远端输出） | 只读 | **单参数**：两个值都经 `shlex.quote`；`realpath` 后只用 `$lp` | 已 quote，且客户端先过 `container_log_path_allowed`（必须在 `<root>/containers/` 下、以 `-json.log` 结尾），远端再 realpath + 前缀校验 | 保持 |
| S6 | `build_container_truncate_cmd` L676 | 同 S5 的校验；`truncate -s 0 -- "$lp"` | 同上 | 同上 | **写/截断** | **单参数**：路径经 quote 后只作为 `realpath` 参数，动作对 `$lp` 执行 | 已 quote + 双重前缀校验；路径不进入命令文本 | 保持 |
| S7 | `build_journal_scan_cmd` L715 | `echo "UNIT\|<unit>\|$(systemctl is-active --quiet <unit> ...)"`；`journalctl --disk-usage/-n/-list-boots` | `units[]` | `derive_unit_name(runtime_config, image_name, name, deploy_mode)` 的派生命中；服务名来自 `services.name`（创建接口只校验非空/项目内唯一，**不限字符集**） | 只读 | **命令文本**（单元名必须出现在 `echo` 文本与 `systemctl` 参数里）；systemctl 参数走 `shlex.quote` | `systemctl` 参数已 quote；**`echo "UNIT\|{u}\|"` 在双引号内裸插 `u`**，`$( )`/反引号会被远端 shell 执行，属配置写入 → 目标机 shell 的跨特权边界 | `UNIT` 文本改用 `_dq_escape`（只转义双引号上下文：反斜杠、双引号、美元符、反引号）；systemctl 参数保持 `shlex.quote`；派生出口再加单点形状守卫（第三节），本处保留为第二层 |
| S8 | `build_journal_vacuum_cmd` L764 | `journalctl --vacuum-time=<N>d --vacuum-size=<M>M --no-pager` | `age_days`、`size_mb` | `server_log_settings`，保存时按整数区间校验 | **写/清理** | 无路径；数值经 `int()` 后进入参数 | 数值已 `int()`，不可注入 | 保持 |

补充：

- S1 的 `now_ts` 当前未参与命令文本（保留签名兼容）。
- S2 的 `_AWK_ALLOWED`、保留期缺省、`_ACTIVE_WINDOW_SECONDS`、最新文件身份保护、
  `plan_hash` 均未改；没有新增删除命令；全文仍不含 `rm -r`/`-rf`/`find -delete`/
  `rmdir`/`eval`。
- S2 的 `find -P` 不跟随符号链接；远端仍会 `realpath -e` 并校验根目录不是符号链接。
- 所有 destructive 动词保持 `rm -f --` / `truncate -s 0 --` / `journalctl --vacuum-*`，
  参数顺序未变。

---

## 三、`build_journal_scan_cmd` 裸插与配置面边界

### 3.1 可达链（加固前）

1. `POST /api/projects/<pid>/services` 创建服务：`create_service` 只校验 name
   非空、项目内唯一；`name="auth$(touch /tmp/p)"` 返回 201（新用例实测）。
2. 进程族 `deploy_mode` 下 `config_routes` 会把缺省 `image_name/service_name`
   回落为 `name`。
3. `_unit_name` → `derive_unit_name` 的回落链：
   `runtime_config.unit_name or image_name or service_name or "app"`。
   `_UNIT_RE` 只校验**显式非空**的 `unit_name`（`process_config.py` L120-122），
   回落值不经校验。
4. WAR 同理：`derive_war_unit` 回落 `smartops-<service>-war`。
5. `resolve_targets` 把派生值放进 journal 目标 `units`，扫描时进入
   `build_journal_scan_cmd` 的 `echo "UNIT|{u}|..."`。双引号内的 `$()` 与反引号
   由远端 shell 展开，以 SSH 用户身份执行。

定级：**配置面写入 → 目标机 shell 执行**，不是只读显示问题，也未按低危降级。

### 3.2 修复与真实执行证据

- `_dq_escape` 只做双引号上下文转义；合法单元名（字母/数字/`_ . @ -`）逐字不变。
- `systemctl` 参数仍用 `shlex.quote`；两处引号上下文分开处理，不能互相替代。
- 真实 bash + fake `systemctl`/`journalctl`、仓库外临时目录实测：

| 载荷 | 加固前 | 加固后 |
|------|--------|--------|
| `svc$(touch <probe>)` | `probe_exists=True`，输出 `UNIT\|svc\|active` | `probe_exists=False`，输出 `UNIT\|svc$(touch <probe>)\|active` |
| ``svc`touch <probe>` `` | 探针被创建 | 探针不存在，UNIT 行保留字面值 |

用例：`JournalInjectionTest::test_单元名中的命令替换与反引号均不执行`；
调用点用例：`CommandCallSiteTest::test_journal扫描调用点下发加固命令`
（经 `_scan_one_host` 真实下发命令文本再执行）。

### 3.3 单点形状守卫（派生出口）

位置：`deploy_strategies/process_config.py`

```python
_DERIVED_UNIT_RE = re.compile(r"[A-Za-z0-9_.@-]+")

class InvalidDerivedUnitName(ValueError):
    ...

def ensure_derived_unit_name(unit) -> str:
    text = str(unit)
    if not text or not _DERIVED_UNIT_RE.fullmatch(text):
        raise InvalidDerivedUnitName(
            f"派生单元名 {shown!r} 不符合 systemd 单元字符集；"
            f"只允许字母、数字与 _ . @ -（请在 runtime_config.unit_name 显式配置）")
    return text
```

两个派生出口都收口到它：

- `process_config.derive_unit_name` 的非 WAR 分支 L256；
- `tomcat_config.derive_war_unit` L121（WAR 直接消费点也覆盖）。

反向 grep 的非测试消费点：

| 消费点 | 调用 | 守卫后的行为 |
|--------|------|--------------|
| `webapp/monitor.py:904` / `:1025` | `derive_unit_name` | 异常上抛，监控周期失败 |
| `webapp/log_collector.py:368` | `derive_unit_name` | 异常上抛，本轮采集失败 |
| `webapp/routes/config_routes.py:889` | `derive_unit_name` | 经 `_unit_target_or_err` 返回 400 |
| `webapp/task_manager.py:515` | `derive_unit_name` | 重启任务失败，不下发 systemctl |
| `webapp/task_manager.py:424` | `derive_war_unit` | 同上 |
| `deploy_strategies/process_service.py:52` | `derive_unit_name` | 策略构造失败，发布中止 |
| `deploy_strategies/war_tomcat.py:46` | `derive_war_unit` | 策略构造失败，发布中止 |
| `webapp/routes/tomcat_routes.py:61` | `derive_war_unit` | `_model` 的 `ValueError` 捕获分支返回 400 中文原因 |
| `webapp/server_logs.py:899` | `derive_unit_name` | `resolve_targets` 捕获，journal 目标跳过 |
| `deploy_strategies/jar_config.py:8` | re-export | 兼容别名，实际仍走同一函数 |

合法样本逐位不变（用例 `test_derived_unit_guard.py`）：

- 进程族：`img`、`svc`、`app`、`hqb-auth`、`auth_1@x.y-z`；
- WAR：`smartops-orders-war`、`smartops-orders_api-war`、显式 `orders-war`、
  显式 `smartops-orders-war`。

非法样本全部抛 `InvalidDerivedUnitName` 且消息含
“派生单元名 / 不符合 systemd 单元字符集”：`$()`、反引号、`;rm`、空格、`/`、
换行、中文；空串不再回落为 `app`。

拒绝行为：不静默替换、不回落。显式 `unit_name` 的既有保存期校验保持原处，
守卫只覆盖“自动派生”的出口，不给服务 `name` 字段新增字符集限制，避免阻塞
既有中文名服务（这是产品规则变更，未在本包实施）。

### 3.4 脏数据读侧后果

数据库里已经存在的非法派生名不会被迁移或改写；各读侧的暴露方式：

- `server_logs.resolve_targets`：`_unit_name` 异常被捕获，该服务的 journal 目标
  记为 `skipped`，reason=`单元名派生失败: ...`；同服务的 host_dir / container
  目标仍继续。
- `config_routes` 单元预览 / 逐主机接入 / 主机视图：`_unit_target_or_err` 捕获，
  返回 **400 + 中文原因**，不会落 500，也不会先发起 SSH。
- `monitor`：`_probe_envs` / `_merge_process_services` 抛出后，本轮 `_cycle`
  中止；`_loop` 打印 `[monitor] 探测周期异常`，下个周期继续重试。
- `log_collector`：`_load_process_services` 抛出后，本轮 `_collect_round` 中止；
  外层打印 `[log-collector] 采集周期异常`，下轮继续。
- `task_manager` 重启：派生异常使任务以异常失败，不会下发 `systemctl restart`。
- `process_service` / `war_tomcat` 策略构造：异常使发布任务在远端动作前中止。

---

## 四、候选插值行中“不是远端命令”的部分

`webapp/server_logs.py` 共 78 条物理 f-string 行；其中 52 条在 8 个 builder 内
（命令文本），26 条在其它函数内。按**插值表达式**计，非命令侧共 36 处，
全部说明如下（同一行的多个表达式合并为一行说明）：

| 位置 | 内容 | 为什么不是远端命令构造点 |
|------|------|--------------------------|
| L42、L43、L52（2 处） | 资源锁模块路径 / `_SCRIPTS_DIR` / 实际与期望模块名 | `ImportError` 的本机错误文案，不下发 |
| L105 | 占用锁的主机列表 `join` | `HostBusy` 本地异常文案，最终进 HTTP 响应 |
| L145、L150、L154（2 处）、L159、L174 | 设置项 key、上下界、类型 | 设置保存前的本机校验文案，不拼命令 |
| L381 | `requested` 根路径 | 扫描解析 warning，供前端展示 |
| L409 | `line[:120]` | 无法识别输出的本机 warning 文本 |
| L492 | `skipped` 计数 | 清理结果 warning 文本 |
| L816、L830、L837、L846、L865 | 项目/环境/服务/服务器 ID | `ServerLogError` 的 404 文案 |
| L959 | `task#<id>` | 冲突任务显示名 |
| L1064（3 处） | host、ssh_port、归一化目录 | host_dir 目标 ID，用于结果归并与前端展示 |
| L1072（2 处）、L1073 | host、ssh_port、service_name | container 目标 ID |
| L1082 | 异常 `e` | journal 跳过原因 `单元名派生失败: ...` |
| L1086（2 处） | host、ssh_port | journal 目标 ID |
| L1183 | 选项 key | 布尔参数校验文案 |
| L1194、L1195 | host、port | 本机资源锁 key |
| L1288 | `f['path']` | “不在 ROOT 之下”的 warning 文本 |
| L1420 | 日志驱动名 | 容器跳过原因文本 |
| L1859 | 冲突服务列表 `join` | 清理冲突的 HTTP 错误文案 |
| L2010 | 异常 `e!r` | 本机 stderr 日志 |

命令文本侧的关键插值均已在第二节表中列出；其中 S7 的 `_dq_escape` / `_quote`
是本次唯一新增的“同一值、两种引号上下文”处理。

本文件另外三类表面不在上表，因为根本没有插值：SQL 全部为参数化查询
（L112、L189-204）；没有 HTTP 客户端请求；SSH 传输层
`_default_ssh_exec` / `_exec` 只转发调用方已构造的命令文本，不拼接任何值
（见第一节执行链）。

---

## 五、破坏性文件名形状：真实 bash 结果

方法：在仓库外 `D:/tmp/...` 建实体文件，把生成的远端命令写入 `.sh` 后
`bash script` 执行；不使用 `bash -c` 内联。所有主机/工具均为本地替身。

| 形状 | 加固前真实结果 | 加固后真实结果 | 用户可见性 |
|------|----------------|----------------|------------|
| (a) 含 `\|`：`work/a\|b.log` | find 输出被 `awk -F'\|'` 看成 `NF==4`，静默跳过；文件不被删除（漏删） | 主 find 不收集；`UNSAFE\|1`；文件保留 | 结果 warning：“跳过 1 个含竖线或控制字符的文件名，未参与清理”；清理页表格展示 |
| (b) 含换行：`work/evil\n0\|0\|victim.log`（另有 `work/old.log` 提供更大的合法 mtime） | 拆成两行，续行 `NF==3`、basename `victim.log` 命中 `_AWK_ALLOWED`；被判定 `delete`，真实删除 cwd 下 `victim.log`，输出 `ACT\|delete\|0\|victim.log` / `DONE\|1\|0\|0` / `VICTIM_GONE` | 主 find 排除控制字符；`UNSAFE\|1`；`victim.log` 保留，`VICTIM_PRESENT`，`deleted=0` | 同上 warning；文件本身保留 |
| (c) 前导 `-`：`work/-lead.log` | 路径以 `work/` 开头，`rm/truncate -- "$p"` 按路径参数处理，无 `unknown predicate` | 同左；最大值/截断规则下 `DASH_SIZE\|0`，文件仍在 | 无告警（合法文件） |
| (d) 中文+空格：`work/中文 文件.log` | 单参数传递，不被词拆分 | 同左；`CN_SIZE\|0`，文件仍在 | 无告警（合法文件） |

补充：扫描侧（只读）实测：

- 含 `\|` 的 FILE 行被 `_valid_remote_path` 拒绝，warning
  “忽略含非法字符的文件路径”，不进入 files。
- 换行文件名若续行伪造为 `FILE|0|0|/etc/passwd`，解析器会先接受该 FILE 行；
  随后 `_classify_host_dir_target` 用 `_path_under_root` 判定越界，生成
  blocking warning，target `status=error`，清理执行阶段因扫描非 ok 而跳过。
  即：扫描结果可能被伪造显示一行，但不会导致删除；错误对用户可见。

payload 修正记录：第一版换行载荷只有 `evil\n0|0|victim.log`，伪造行 `m=0`
反而成为“最新文件”进入保护分支，加固前也未删除 victim，无法证明缺陷。
补一个 `old.log`（mtime 1700000000）后，合法文件成为 newest，伪造行落入
`m<cutoff` 的 delete 分支，加固前真实删除、加固后保留；两态对照成立。

---

## 六、token 对账

方法：同一合法输入分别构造加固前/后命令文本，用 `shlex.split` 比较 token
序列。结果全部**逐 token 相同**（用例
`tests/test_server_logs_command_hardening.py::TokenReconciliationTest`）：

| builder | 合法输入 | token 数 | 新 token 序列 sha256 前 16 位 | 是否一致 |
|---------|----------|----------|-------------------------------|----------|
| `build_host_dir_scan_cmd` | `/var/log/app`、`/data/app logs` | 103 | `db267affecf1d31a` | 一致 |
| `build_container_log_scan_cmd` | `/var/lib/docker/containers/abc/abc-json.log` + `/var/lib/docker` | 32 | `847e75d24389a7e7` | 一致 |
| `build_container_truncate_cmd` | 同上 | 35 | `8618bc9bd1bc1262` | 一致 |
| `build_journal_scan_cmd` | `hqb-auth`、`orders_1@x.y` | 12 | `6fdb0983753b24c4` | 一致 |
| `build_journal_vacuum_cmd` | `7`、`128` | 8 | `559719632a716725` | 一致 |

`build_host_dir_cleanup_cmd` 的命令文本**有意变化**（新增 UNSAFE 计数和两个
`! -path` 过滤），不参与“文本 token 不变”对账；合法文件名下的删除/截断决策
由既有真实 bash 用例 `test_cleanup_cmd_real_bash_semantics` 覆盖：
超期最新大文件只截断、更旧小文件删除、隐藏文件不参与最新判定且不被删除。

---

## 七、用例与变异自证

新增用例：

`tests/test_server_logs_command_hardening.py`（14 条）

- `TokenReconciliationTest`：5 条 token 对账。
- `JournalInjectionTest`：`$()`/反引号单元名真实执行不产生探针。
- `CommandCallSiteTest`：`_dq_escape` 字面量、清理调用点下发加固命令、
  journal 调用点下发加固命令。
- `CleanupDestructiveShapeTest`：换行、竖线、前导 `-`、中文+空格、
  禁止递归删除/`eval` 的命令形状。

`tests/test_derived_unit_guard.py`（6 条）：合法进程族/WAR 样本逐位不变、
非法样本拒绝并给中文原因、空串不回落。

`tests/test_config_routes_jar.py` 新增 1 条：单元预览对非法派生名返回 400
中文原因。

变异自证：每处修复都在同脚本内“改坏 → 跑定向用例 → 还原 → 校验 sha256”，
输出 `restored=True`。实测：

| 变异 | 级别 | 转红用例数 | 真实失败输出（节选） |
|------|------|-----------|----------------------|
| `_dq_escape` 改成恒等返回 | helper | 3 failed / 11 passed | `JournalInjectionTest` 探针存在；`UNIT` 行只剩 `svc` |
| `build_journal_scan_cmd` 的 `{_dq_escape(u)}` 改回 `{u}` | 调用点 | 2 failed / 12 passed | `扫描调用点下发了未转义命令`（探针被创建） |
| `build_host_dir_cleanup_cmd` 去掉两个 `! -path` 过滤（保留 UNSAFE 计数） | helper | 1 failed / 13 passed | 真实输出 `ACT\|delete\|0\|victim.log`、`DONE\|1\|0\|0`、`VICTIM_GONE`；仅换行用例转红 |
| `parse_host_dir_cleanup` 不再追加 UNSAFE warning | helper | 2 failed / 12 passed | 换行/竖线用例的 warning 断言失败 |
| `_execute_one_host` 绕开 `build_host_dir_cleanup_cmd`，改发裸 `find` | 调用点 | 1 failed / 13 passed | `'UNSAFE\|' not found in 'find -- ... -type f -print'` |
| `ensure_derived_unit_name` 校验改成 `if False` | helper | 4 failed / 16 passed | 3 条守卫用例 + 预览 400 用例转红 |
| `derive_unit_name` 与 `derive_war_unit` 都绕过守卫 | 调用点 | 3 failed / 17 passed | 非法派生/ WAR 回落/预览 400 三条转红 |

七项均 `restored=True`；`webapp/server_logs.py` 还原后
`sha256=59e17547...`，`deploy_strategies/process_config.py`
`sha256=97879e2e...`，`tomcat_config.py` `sha256=d19ba2dd...`，
与变异前一致。调用点变异只改最终下发命令/返回路径，不依赖 helper 单测，
证明用例检查的是调用链末端行为。

---

## 八、执行记录

- 定向回归：
  `tests/test_server_logs_command_hardening.py` +
  `tests/test_server_logs.py` +
  `tests/test_derived_unit_guard.py` +
  `tests/test_config_routes_jar.py` +
  `tests/test_jar_config.py` +
  `tests/test_jar_service.py` +
  `tests/test_tomcat_config.py` +
  `tests/test_war_tomcat_strategy.py`
  → `194 passed in 12.25s`。
- 全量门禁（`.venv/Scripts/python.exe scripts/quality_gate.py`，静止工作树）：
  `rc=0`；`1417 passed, 1 skipped, 99 subtests passed in 130.32s`；
  Python 语法 174 文件通过（8 个目标）、ruff 无告警、
  前端 31 个 JS 语法 + 13 个前端用例通过。
  首次门禁跑在变异脚本并发改写源码的树上是无效样本：ruff 恰好在
  `guard-callsite` 变异窗口内看到 `ensure_derived_unit_name` 未使用并报 F401；
  该次结果不计入，变异结束后在静止树上重跑得到上述计数。
- 新增用例合计 21 条（14 + 6 + 1）；未新增 `subTest`，门禁 subtests 计数不变。
- 未连真实服务器、未执行真实 `ssh`/`docker`/`journalctl`；所有执行均为本地
  fake 命令或真实 `find/awk/rm/truncate` 对 `D:/tmp` 实体文件。
- 未 commit、未 push、未发布。

## 九、未验证面

- 真实目标机的 `find`/`awk`/`realpath` 版本差异未端到端验证；本包只保证
  本地 Git Bash 的 GNU find/awk 下行为，以及远端命令文本与旧实现一致。
- 扫描侧只证明“伪造 FILE 行会触发越界 blocking 错误并阻止清理”；未穷举
  所有可伪造的 tag（`ROOT|` 等）组合。
- 脏数据读侧的 `monitor` / `log_collector` 周期失败只按代码边界说明，
  未在真实调度线程里注入非法派生名做长跑观察。
- 前端清理页只确认读取 `target.warnings` 并渲染；未做浏览器截图取证。
