"""服务器服务日志清理服务层（Web/Agent/每日自动清理共用唯一实现）

范围：受管服务器上的“服务自身日志”三类目标
  1. 宿主机应用日志目录（services.clear_log_dir）
  2. Docker 容器 stdout（json-file，docker inspect .LogPath）
  3. systemd journal（整机 vacuum，默认关闭，不能按 unit 精确删除）

与平台侧日志存储清理（webapp.log_collector 的 collect/archive/FTS 回收）相互独立，
后者行为不变；本模块只处理目标服务器磁盘上的日志文件。

安全边界：
  - 路径只来自 DB 配置 / 部署派生，不接受前端任意路径；
  - 远端命令一律 shlex.quote；
  - 只 rm -f -- 与 truncate -s 0 --，禁止 rm -r/-rf、find -delete、rmdir；
  - 目录永不删除；后缀白名单；realpath 包含校验；最新/活跃文件只截断不删除；
  - 审计不含 SSH 密码/私钥/env 内容。
"""
import json
import posixpath
import re
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import db as dbm

_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
# 与 deploy.py 使用同一查找顺序：必须优先取仓库 scripts 下的实现，避免环境里
# 的同名旧模块抢占，出现「一套代码、两个默认锁目录」。
while _SCRIPTS_DIR in sys.path:
    sys.path.remove(_SCRIPTS_DIR)
sys.path.insert(0, _SCRIPTS_DIR)
import resource_locks as _resource_locks  # noqa: E402

try:
    try_resource_lock = _resource_locks.try_resource_lock
except AttributeError as exc:
    raise ImportError(
        "服务器日志主机锁依赖不可用：resource_locks 缺少 try_resource_lock"
        f"（实际加载 {getattr(_resource_locks, '__file__', '未知路径')}），"
        f"请确认 {_SCRIPTS_DIR} 位于模块搜索路径最前") from exc
if not callable(try_resource_lock):
    raise ImportError("服务器日志主机锁依赖不可用：try_resource_lock 不可调用")

_expected_lock_module = str(Path(_SCRIPTS_DIR, "resource_locks.py").resolve())
_loaded_lock_module = str(Path(_resource_locks.__file__).resolve())
if _loaded_lock_module != _expected_lock_module:
    raise ImportError(
        "服务器日志主机锁依赖路径不一致："
        f"实际加载 {_loaded_lock_module}，期望 {_expected_lock_module}；"
        "请检查 PYTHONPATH 中是否存在同名旧模块")

# ---------- 设置 ----------

SETTINGS_DEFAULTS = {
    "server_log_retention_days": 7,
    "server_log_max_file_mb": 100,
    "server_log_include_container": True,
    "server_log_include_journal": False,
    "server_log_journal_max_age_days": 7,
    "server_log_journal_max_size_mb": 0,
    "server_log_auto_enabled": False,
    "server_log_auto_last_date": "",
}

# key -> (类型, 最小值, 最大值)；布尔必须是 bool，不按 0/1 整数接受
SETTINGS_RULES = {
    "server_log_retention_days": ("int", 1, 365),
    "server_log_max_file_mb": ("int", 1, 10240),
    "server_log_include_container": ("bool", None, None),
    "server_log_include_journal": ("bool", None, None),
    "server_log_journal_max_age_days": ("int", 1, 365),
    "server_log_journal_max_size_mb": ("int", 0, 102400),
    "server_log_auto_enabled": ("bool", None, None),
    "server_log_auto_last_date": ("str", None, None),
}

# 内部状态键：只由系统（每日清理）写入，不接受 Web/Agent 直接修改，
# 否则管理员可误写日期让当日自动清理被跳过。
_INTERNAL_SETTINGS = {"server_log_auto_last_date"}

_ACTIVE_WINDOW_SECONDS = 300
_MAX_SCAN_WORKERS = 4
_SCAN_TIMEOUT = 30
_EXEC_TIMEOUT = 60


class ServerLogError(Exception):
    """服务层受控错误：status 供路由映射 HTTP，code/message 面向用户"""

    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message
        self.details = details or {}


class HostBusy(ServerLogError):
    def __init__(self, hosts):
        super().__init__(
            409, "host_busy",
            f"主机 {', '.join(hosts)} 正在执行日志清理，请稍后重试",
            {"hosts": list(hosts)})
        self.hosts = list(hosts)


def _read_setting(conn, key):
    row = conn.execute(
        "SELECT value FROM platform_settings WHERE key=?", (key,)).fetchone()
    if not row:
        return SETTINGS_DEFAULTS[key]
    try:
        val = json.loads(row["value"])
    except (TypeError, ValueError):
        return SETTINGS_DEFAULTS[key]
    rule = SETTINGS_RULES[key]
    if rule[0] == "bool" and not isinstance(val, bool):
        return SETTINGS_DEFAULTS[key]
    if rule[0] == "int":
        if isinstance(val, bool) or not isinstance(val, int):
            return SETTINGS_DEFAULTS[key]
        return max(rule[1], min(rule[2], val))
    if rule[0] == "str":
        return val if isinstance(val, str) else SETTINGS_DEFAULTS[key]
    return val


def load_settings(db_path: str) -> dict:
    """读取全部 server_log_* 设置；损坏/缺失/类型不符回退默认值，不抛 500"""
    conn = dbm.get_conn(db_path)
    try:
        return {key: _read_setting(conn, key) for key in SETTINGS_DEFAULTS}
    finally:
        conn.close()


def _validate_setting(key, value):
    rule = SETTINGS_RULES[key]
    if rule[0] == "bool":
        if not isinstance(value, bool):
            raise ServerLogError(400, "invalid_settings",
                                 f"{key} 需为布尔值")
        return value
    if rule[0] == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ServerLogError(400, "invalid_settings",
                                 f"{key} 需为整数")
        if value < rule[1] or value > rule[2]:
            raise ServerLogError(
                400, "invalid_settings",
                f"{key} 需在 {rule[1]}~{rule[2]} 之间")
        return value
    if rule[0] == "str":
        if not isinstance(value, str):
            raise ServerLogError(400, "invalid_settings",
                                 f"{key} 需为字符串")
        return value
    return value


def save_settings(db_path: str, patch: dict) -> dict:
    """部分更新并返回完整设置；非法值抛 invalid_settings(400)"""
    if not isinstance(patch, dict):
        raise ServerLogError(400, "invalid_settings", "设置必须是 JSON 对象")
    fields = {}
    for key, value in patch.items():
        if key not in SETTINGS_RULES:
            continue
        if key in _INTERNAL_SETTINGS:
            raise ServerLogError(400, "invalid_settings",
                                 f"{key} 为内部字段，仅由系统写入")
        fields[key] = _validate_setting(key, value)
    merged = load_settings(db_path)
    merged.update(fields)
    if (merged["server_log_include_journal"]
            and int(merged["server_log_journal_max_age_days"]) == 0
            and int(merged["server_log_journal_max_size_mb"]) == 0):
        raise ServerLogError(
            400, "invalid_settings",
            "包含 journal 时至少保留一个 vacuum 条件（天数或大小）")
    now = int(time.time())
    conn = dbm.get_conn(db_path)
    try:
        for key, value in fields.items():
            conn.execute(
                "INSERT INTO platform_settings (key, value, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                "value=excluded.value, updated_at=excluded.updated_at",
                (key, json.dumps(value), now))
        conn.commit()
    finally:
        conn.close()
    return load_settings(db_path)


def _write_setting(db_path, key, value):
    conn = dbm.get_conn(db_path)
    try:
        conn.execute(
            "INSERT INTO platform_settings (key, value, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value), int(time.time())))
        conn.commit()
    finally:
        conn.close()


# ---------- 路径 / 后缀纯函数 ----------

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def validate_log_root(path: str) -> str:
    """校验宿主机日志根：绝对 POSIX 路径、无控制字符/相对段、深度 >= 2。

    返回 posix 归一化路径；非法抛 ServerLogError(400)。
    """
    if not isinstance(path, str):
        raise ServerLogError(400, "invalid_path", "日志目录必须是字符串")
    raw = path.strip()
    if not raw:
        raise ServerLogError(400, "invalid_path", "日志目录不能为空")
    if _CTRL_RE.search(raw) or "|" in raw:
        raise ServerLogError(400, "invalid_path", "日志目录含非法控制字符")
    if not raw.startswith("/"):
        raise ServerLogError(400, "invalid_path", "日志目录必须是绝对路径")
    if ".." in raw.split("/"):
        raise ServerLogError(400, "invalid_path", "日志目录不能包含 ..")
    norm = posixpath.normpath(raw)
    if not norm.startswith("/") or norm == "/":
        raise ServerLogError(400, "invalid_path", "日志目录不能是根目录")
    parts = [p for p in norm.split("/") if p]
    if len(parts) < 2:
        raise ServerLogError(400, "invalid_path", "日志目录层级过浅（至少两级）")
    return norm


_NAME_RE = re.compile(
    r"^[^/]+\.(?:log|out)(?:\.[0-9]+)?(?:\.gz)?$"
    r"|^[^/]+\.(?:log|out)\.[0-9]{4}-[0-9]{2}-[0-9]{2}(?:\.gz)?$"
)


def is_allowed_log_name(name: str) -> bool:
    """后缀白名单：.log/.out 及其 .N/.gz/.N.gz/YYYY-MM-DD(.gz) 变体。

    拒绝 .txt、.log.bak、裸 .gz、无基名的 .log。
    """
    if not isinstance(name, str) or not name:
        return False
    if "/" in name or _CTRL_RE.search(name):
        return False
    base = name
    if base.startswith("."):
        return False
    return bool(_NAME_RE.match(base))


def classify_host_dir_entry(entry: dict, *, cutoff_ts: int, max_bytes: int,
                            newest_path: str, active_since: int) -> dict:
    """单文件保留判定：返回 {path, action, size, reclaimable, reason}

    action: delete / truncate / keep / skip。
    最新或活跃文件只截断（超阈值）不删除；否则超阈值删除；否则超期删除。
    """
    path = entry.get("path") or ""
    size = int(entry.get("size") or 0)
    mtime = int(entry.get("mtime") or 0)
    if entry.get("regular") is False:
        return {"path": path, "action": "skip", "size": size,
                "reclaimable": 0, "reason": "非普通文件/符号链接"}
    name = posixpath.basename(path)
    if not is_allowed_log_name(name):
        return {"path": path, "action": "skip", "size": size,
                "reclaimable": 0, "reason": "后缀不在白名单"}
    protected = path == newest_path or mtime >= active_since
    if protected:
        if size > max_bytes:
            return {"path": path, "action": "truncate", "size": size,
                    "reclaimable": size, "reason": "最新/活跃文件超阈值，仅截断"}
        return {"path": path, "action": "keep", "size": size,
                "reclaimable": 0, "reason": "最新/活跃文件保护"}
    if size > max_bytes:
        return {"path": path, "action": "delete", "size": size,
                "reclaimable": size, "reason": "超过单文件阈值"}
    if mtime < cutoff_ts:
        return {"path": path, "action": "delete", "size": size,
                "reclaimable": size, "reason": "超过保留天数"}
    return {"path": path, "action": "keep", "size": size,
            "reclaimable": 0, "reason": "保留期内"}


# ---------- 命令构造 / 输出解析（宿主机目录） ----------

# POSIX 方括号写法：命令文本里不出现反斜杠转义（GNU awk 会把 \\. 当字面
# 反斜杠+任意字符，导致白名单永不命中）。隐藏文件（.secret.log）与本地
# is_allowed_log_name 一致地排除，避免其抢走“最新文件”保护。
_AWK_ALLOWED = (
    r'b !~ /^[.]/ && ('
    r'b ~ /[.](log|out)([.][0-9]+)?([.]gz)?$/ || '
    r'b ~ /[.](log|out)[.][0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]([.]gz)?$/)'
)


def _quote(path):
    return shlex.quote(str(path))


def _dq_escape(value) -> str:
    """转义双引号内的 shell 元字符，供必须保留双引号文本的场景使用。

    ``shlex.quote`` 产出单引号词，不能直接拼进 ``echo "UNIT|...`` 的
    双引号文本；这里只做双引号上下文转义。合法 unit 名（字母、数字、
    _ . @ -）逐字不变，token 序列与加固前一致。
    """
    text = str(value)
    return (text.replace("\\", "\\\\").replace('"', '\\"')
            .replace("$", "\\$").replace("`", "\\`"))


def build_host_dir_scan_cmd(roots: list, now_ts: int) -> str:
    """只读扫描：realpath 校验 + find -P -xdev -type f，输出 ROOT/FILE/ERR 行"""
    parts = []
    for root in roots:
        q = _quote(root)
        parts.append(
            f'r={q}; if [ -L "$r" ]; then echo "ERR|$r|目录是符号链接"; '
            f'elif [ ! -e "$r" ]; then echo "ERR|$r|目录不存在"; '
            f'else rp=$(realpath -e -- "$r" 2>/dev/null) || '
            f'{{ echo "ERR|$r|realpath 校验失败"; rp=""; }}; '
            f'if [ -n "$rp" ]; then echo "ROOT|$r|$rp|ok"; '
            f'find -P "$rp" -xdev -type f -printf \'FILE|%T@|%s|%p\\n\' 2>/dev/null; '
            f'else :; fi; fi')
    return "; ".join(parts) + "; true"


def _valid_remote_path(path: str) -> bool:
    if not path or _CTRL_RE.search(path) or "|" in path:
        return False
    return path.startswith("/")


def _scan_warning(result: dict, message: str, root, blocking: bool):
    """同时记录可阅读文案与结构化信号；阻断只看 blocking，不看文案。"""
    result["warnings"].append(message)
    result["warning_items"].append({
        "message": message, "root": root, "blocking": bool(blocking)})


def parse_host_dir_scan(raw: str) -> dict:
    """解析 ROOT/FILE 行；坏行与含 | / 控制字符的路径跳过并记 warning

    告警按当前 ROOT 归属，避免同主机另一个目录的坏行连坐；格式漂移类告警
    带 blocking 标记，分类侧不再依赖中文文案前缀。
    """
    result = {"roots": [], "files": [], "errors": [], "warnings": [],
              "warning_items": []}
    current_root = None
    for line in (raw or "").splitlines():
        line = line.rstrip("\r")
        if not line:
            continue
        if line.startswith("ERR|"):
            parts = line.split("|", 2)
            path = parts[1] if len(parts) > 1 else ""
            msg = parts[2] if len(parts) > 2 else "未知错误"
            result["errors"].append({"path": path, "message": msg})
            continue
        if line.startswith("ROOT|"):
            parts = line.split("|")
            requested = parts[1] if len(parts) > 1 else None
            if len(parts) < 4:
                _scan_warning(result, "ROOT 行字段不足", requested, True)
                continue
            real, status = parts[2], parts[3]
            if not _valid_remote_path(real):
                _scan_warning(result, f"忽略非法根路径: {requested}",
                              requested, True)
                continue
            current_root = requested
            result["roots"].append({"requested": requested, "real": real,
                                    "ok": status == "ok"})
            continue
        if line.startswith("FILE|"):
            parts = line.split("|", 3)
            if len(parts) < 4:
                _scan_warning(result, "FILE 行字段不足", current_root, True)
                continue
            try:
                mtime = int(float(parts[1]))
                size = int(parts[2])
            except (TypeError, ValueError):
                _scan_warning(result, "FILE 行数值非法", current_root, True)
                continue
            path = parts[3]
            if not _valid_remote_path(path):
                _scan_warning(result, "忽略含非法字符的文件路径",
                              current_root, False)
                continue
            result["files"].append({"path": path, "mtime": mtime, "size": size,
                                    "root": current_root})
            continue
        # 未识别行不静默丢弃：格式漂移时会在这里显形，而不是表现为“0 个文件”。
        if len(result["warnings"]) < 20:
            _scan_warning(result, f"无法识别的扫描输出: {line[:120]}",
                          current_root, True)
    return result


def build_host_dir_cleanup_cmd(root: str, retention_days: int, max_mb: int,
                               now_ts: int) -> str:
    """受控清理：远端重复 realpath/白名单/最新/活跃判定，只 rm -f -- / truncate"""
    q = _quote(root)
    cutoff = int(now_ts) - int(retention_days) * 86400
    max_bytes = int(max_mb) * 1024 * 1024
    active = int(now_ts) - _ACTIVE_WINDOW_SECONDS
    # awk 只做分类并输出 ACT 行；实际动作在 shell 中按行执行，路径始终作为
    # 单参数传给 rm/truncate，不进入 eval，避免二次解析。
    # 两遍读取同一份 TMPL（路径只存在于文件里，不进入 awk 程序文本）：
    #   第一遍收集白名单文件，记录最大 mtime 及对应路径（并列时保留先遇到的
    #   一条，与本地 classify_host_dir_entry 取 max() 首个最大的规则一致）；
    #   第二遍按“最新文件身份或活跃窗口”判定受保护，受保护者只截断不删除，
    #   与本地纯函数及扫描预览保持一致。
    awk = (
        "awk -F'|' -v cutoff=%d -v maxb=%d -v active=%d '"
        "FNR==NR {"
        " if (NF==3) { p=$3; if (p !~ /[[:cntrl:]]/) {"
        "  n=split(p,a,\"/\"); b=a[n];"
        "  if (" + _AWK_ALLOWED + ") {"
        "   m=$1+0;"
        "   if (newest==\"\" || m>newest_m) { newest=p; newest_m=m }"
        " } } }"
        " next }"
        "NF==3 { p=$3; if (p !~ /[[:cntrl:]]/) {"
        " n=split(p,a,\"/\"); b=a[n];"
        " if (" + _AWK_ALLOWED + ") {"
        "  m=$1+0; s=$2+0;"
        "  if (p==newest || m>=active) {"
        "   if (s>maxb) print \"ACT|truncate|\" s \"|\" p;"
        "   else print \"ACT|keep|\" s \"|\" p }"
        "  else if (s>maxb || m<cutoff) print \"ACT|delete|\" s \"|\" p;"
        "  else print \"ACT|keep|\" s \"|\" p"
        " } } }' \"$TMPL\" \"$TMPL\""
    ) % (cutoff, max_bytes, active)
    return (
        f'r={q}; if [ -L "$r" ]; then echo "ERR|$r|目录是符号链接"; exit 0; fi; '
        f'rp=$(realpath -e -- "$r" 2>/dev/null) || '
        f'{{ echo "ERR|$r|realpath 校验失败"; exit 0; }}; '
        f'echo "ROOT|$r|$rp|ok"; '
        f'TMPL=$(mktemp 2>/dev/null) || {{ echo "ERR|$r|mktemp 失败"; exit 0; }}; '
        f'unsafe=$(find -P "$rp" -xdev -type f '
        f"\\( -path '*|*' -o -path '*[[:cntrl:]]*' \\) "
        f"-printf 'x' 2>/dev/null | wc -c); "
        f'echo "UNSAFE|$unsafe"; '
        f'find -P "$rp" -xdev -type f ! -path \'*|*\' '
        f'! -path \'*[[:cntrl:]]*\' -printf \'%T@|%s|%p\\n\' 2>/dev/null > "$TMPL"; '
        + awk +
        ' > "$TMPL.act"; cat "$TMPL.act"; '
        'deleted=0; truncated=0; freed=0; '
        'while IFS="|" read -r tag act sz p; do '
        '[ "$tag" = "ACT" ] || continue; '
        'case "$act" in '
        'delete) if rm -f -- "$p"; then deleted=$((deleted+1)); freed=$((freed+sz)); '
        'else echo "ERR|$p|rm 失败"; fi ;; '
        'truncate) if truncate -s 0 -- "$p"; then truncated=$((truncated+1)); '
        'freed=$((freed+sz)); else echo "ERR|$p|truncate 失败"; fi ;; '
        'esac; done < "$TMPL.act"; '
        'rm -f -- "$TMPL" "$TMPL.act"; '
        'echo "DONE|$deleted|$truncated|$freed"; true')


def parse_host_dir_cleanup(raw: str) -> dict:
    result = {"deleted_files": 0, "truncated_files": 0, "freed_bytes": 0,
              "errors": [], "warnings": [], "actions": [], "done": False}
    for line in (raw or "").splitlines():
        line = line.rstrip("\r")
        if not line:
            continue
        if line.startswith("ERR|"):
            parts = line.split("|", 2)
            result["errors"].append({"path": parts[1] if len(parts) > 1 else "",
                                     "message": parts[2] if len(parts) > 2
                                     else "未知错误"})
        elif line.startswith("UNSAFE|"):
            skipped = _int(line.split("|", 1)[1])
            if skipped > 0:
                result["warnings"].append(
                    f"跳过 {skipped} 个含竖线或控制字符的文件名，未参与清理")
        elif line.startswith("ACT|"):
            parts = line.split("|", 3)
            if len(parts) == 4:
                result["actions"].append({"action": parts[1],
                                          "size": _int(parts[2]),
                                          "path": parts[3]})
        elif line.startswith("DONE|"):
            parts = line.split("|")
            if len(parts) >= 4:
                result["done"] = True
                result["deleted_files"] = _int(parts[1])
                result["truncated_files"] = _int(parts[2])
                result["freed_bytes"] = _int(parts[3])
    if not result["done"]:
        result["errors"].append(
            {"path": "", "message": "远端未返回 DONE，清理结果未知"})
    return result


def _int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


# ---------- Docker 容器 ----------

_CONTAINERS_FMT = ('{{.ID}}|{{.Names}}|{{.Image}}|'
                   '{{.Label "com.docker.compose.service"}}')


def build_container_candidates_cmd() -> str:
    return ("docker ps -a --format '" + _CONTAINERS_FMT + "' 2>/dev/null; true")


def _parse_candidates(raw):
    out = []
    for line in (raw or "").splitlines():
        parts = line.strip().split("|")
        if len(parts) < 3:
            continue
        out.append({"id": parts[0].strip(), "name": parts[1].strip(),
                    "image": parts[2].strip(),
                    "compose_service": parts[3].strip() if len(parts) > 3 else ""})
    return out


def select_containers(raw, service_name: str, image_name: str) -> dict:
    """label/精确名称优先（含 svc-1/svc_1）；镜像仅在唯一时回退；歧义跳过"""
    containers = _parse_candidates(raw)
    service_name = (service_name or "").strip()
    image_name = (image_name or "").strip()
    if not service_name:
        return {"status": "not_found", "reason": "服务未配置 service_name"}

    label = [c for c in containers if c["compose_service"] == service_name]
    if label:
        if len(label) > 1:
            return {"status": "ambiguous", "candidates": label,
                    "reason": "多个容器使用同一 compose 服务标签"}
        return {"status": "ok", "container": label[0]}

    exact = [c for c in containers if c["name"] == service_name]
    if exact:
        return {"status": "ok", "container": exact[0]}

    numbered = [c for c in containers
                if re.match(r"^" + re.escape(service_name) + r"[-_]?\d+$",
                            c["name"])]
    if numbered:
        if len(numbered) > 1:
            return {"status": "ambiguous", "candidates": numbered,
                    "reason": "多个序号容器匹配服务名"}
        return {"status": "ok", "container": numbered[0]}

    if image_name:
        by_image = [c for c in containers
                    if c["image"] == image_name
                    or c["image"].rsplit("/", 1)[-1].split(":")[0]
                    == image_name.rsplit("/", 1)[-1].split(":")[0]]
        if len(by_image) == 1:
            return {"status": "ok", "container": by_image[0]}
        if len(by_image) > 1:
            return {"status": "ambiguous", "candidates": by_image,
                    "reason": "镜像共用多个容器，无法安全定位"}
    return {"status": "not_found", "reason": "未找到匹配容器"}


def build_container_inspect_cmd(ids: list) -> str:
    fmt = ("{{.Id}}|{{.Name}}|{{.Config.Image}}|"
           "{{.HostConfig.LogConfig.Type}}|{{.LogPath}}|{{.State.StartedAt}}")
    quoted = " ".join(_quote(i) for i in ids)
    return (f'echo "DROOT|$(docker info --format \'{{{{.DockerRootDir}}}}\' '
            f'2>/dev/null)"; '
            f"docker inspect --format '{fmt}' {quoted} 2>/dev/null; true")


def parse_container_inspect(raw) -> dict:
    """返回 {docker_root, containers:[...]}"""
    result = {"docker_root": "", "containers": []}
    for line in (raw or "").splitlines():
        line = line.rstrip("\r")
        if line.startswith("DROOT|"):
            result["docker_root"] = line.split("|", 1)[1].strip()
            continue
        parts = line.split("|")
        if len(parts) < 6:
            continue
        name = parts[1].lstrip("/")
        result["containers"].append({
            "id": parts[0].strip(), "name": name, "image": parts[2].strip(),
            "driver": parts[3].strip(), "log_path": parts[4].strip(),
            "started_at": parts[5].strip()})
    return result


def _under(path: str, root: str) -> bool:
    if not path or not root:
        return False
    root = root.rstrip("/")
    return path == root or path.startswith(root + "/")


def container_log_path_allowed(log_path: str, docker_root: str) -> bool:
    """LogPath 必须位于 <DockerRootDir>/containers 下且不是符号链接逃逸"""
    if not _valid_remote_path(log_path) or not _valid_remote_path(docker_root):
        return False
    containers = posixpath.join(docker_root.rstrip("/"), "containers")
    return _under(log_path, containers) and log_path.endswith("-json.log")


def build_container_log_scan_cmd(log_path: str, docker_root: str) -> str:
    q = _quote(log_path)
    qroot = _quote(docker_root.rstrip("/") + "/containers/")
    # realpath 后再做前缀校验，防止 LogPath 是符号链接
    return (
        f'lp=$(realpath -e -- {q} 2>/dev/null) || '
        f'{{ echo "ERR|logpath"; exit 0; }}; '
        f'case "$lp" in {qroot}*) ;; *) echo "ERR|outside"; exit 0;; esac; '
        f'echo "PATH|$lp"; '
        f'echo "SIZE|$(stat -c \'%s\' -- "$lp" 2>/dev/null || echo 0)"; '
        f'echo "MTIME|$(stat -c \'%Y\' -- "$lp" 2>/dev/null || echo 0)"; '
        f'echo "FIRST|$(head -n 1 -- "$lp" 2>/dev/null | '
        f'sed -n \'s/.*"time":"\\([^"]*\\)".*/\\1/p\')"; '
        f'echo "LAST|$(tail -n 1 -- "$lp" 2>/dev/null | '
        f'sed -n \'s/.*"time":"\\([^"]*\\)".*/\\1/p\')"; true')


def _iso_to_epoch(value):
    if not value:
        return 0
    value = value.strip().rstrip("Z")
    if "." in value:
        value = value.split(".", 1)[0]
    try:
        return int(time.mktime(time.strptime(value, "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError, OverflowError):
        return 0


def parse_container_log_scan(raw: str) -> dict:
    result = {"log_path": "", "bytes": 0, "mtime": 0,
              "oldest_ts": 0, "newest_ts": 0, "errors": []}
    for line in (raw or "").splitlines():
        line = line.rstrip("\r")
        if not line:
            continue
        if line.startswith("ERR|"):
            result["errors"].append(line.split("|", 1)[1])
        elif line.startswith("PATH|"):
            result["log_path"] = line.split("|", 1)[1]
        elif line.startswith("SIZE|"):
            result["bytes"] = _int(line.split("|", 1)[1])
        elif line.startswith("MTIME|"):
            result["mtime"] = _int(line.split("|", 1)[1])
        elif line.startswith("FIRST|"):
            result["oldest_ts"] = _iso_to_epoch(line.split("|", 1)[1])
        elif line.startswith("LAST|"):
            result["newest_ts"] = _iso_to_epoch(line.split("|", 1)[1])
    return result


def build_container_truncate_cmd(log_path: str, docker_root: str) -> str:
    q = _quote(log_path)
    qroot = _quote(docker_root.rstrip("/") + "/containers/")
    return (
        f'lp=$(realpath -e -- {q} 2>/dev/null) || '
        f'{{ echo "ERR|logpath"; exit 0; }}; '
        f'case "$lp" in {qroot}*) ;; *) echo "ERR|outside"; exit 0;; esac; '
        f'truncate -s 0 -- "$lp" && echo "OK|$lp" || echo "ERR|$lp|truncate 失败"; '
        f'true')


def parse_container_truncate(raw: str) -> dict:
    ok = False
    errors = []
    for line in (raw or "").splitlines():
        if line.startswith("OK|"):
            ok = True
        elif line.startswith("ERR|"):
            errors.append(line.split("|", 1)[1])
    return {"ok": ok, "errors": errors}


# ---------- systemd journal ----------

_SIZE_UNITS = {"B": 1, "K": 1024, "KB": 1024, "M": 1024 ** 2,
               "MB": 1024 ** 2, "G": 1024 ** 3, "GB": 1024 ** 3,
               "T": 1024 ** 4, "TB": 1024 ** 4}


def parse_size(value) -> int:
    m = re.search(r"([\d.]+)\s*([KMGT]?B?)", str(value or ""), re.I)
    if not m:
        return 0
    try:
        return int(float(m.group(1)) * _SIZE_UNITS.get(m.group(2).upper(), 1))
    except (TypeError, ValueError):
        return 0


def build_journal_scan_cmd(units: list) -> str:
    unit_echo = " ".join(
        f'echo "UNIT|{_dq_escape(u)}|$(systemctl is-active --quiet '
        f'{_quote(u)} && echo active || echo inactive)";' for u in units)
    return (
        f'echo "USAGE|$(journalctl --disk-usage 2>&1)"; '
        f'echo "BOOT|$(journalctl --list-boots --no-pager 2>/dev/null '
        f"| sed -n '2p' | awk '{{print $3\" \"$4}}')\"; "
        f'echo "NEW|$(journalctl -n 1 -o short-unix --no-pager 2>/dev/null '
        f'| head -n 1 | awk \'{{print $1}}\')"; '
        f'{unit_echo} true')


def parse_journal_scan(raw: str) -> dict:
    result = {"disk_usage_bytes": 0, "oldest_ts": 0, "newest_ts": 0,
              "available": False, "units": {}, "errors": []}
    usage_text = ""
    boot_text = ""
    for line in (raw or "").splitlines():
        line = line.rstrip("\r")
        if line.startswith("USAGE|"):
            usage_text = line.split("|", 1)[1]
        elif line.startswith("BOOT|"):
            boot_text = line.split("|", 1)[1].strip()
        elif line.startswith("NEW|"):
            result["newest_ts"] = _int(float(line.split("|", 1)[1] or 0))
        elif line.startswith("UNIT|"):
            parts = line.split("|")
            if len(parts) >= 3:
                result["units"][parts[1]] = parts[2]
    low = usage_text.lower()
    if "permission denied" in low or "failed" in low or "错误" in low:
        result["errors"].append(usage_text.strip()[:200])
    else:
        # 只认 journalctl --disk-usage 的正常输出；命令不存在等报错文本
        # 里也含数字（如 "sh: 4: journalctl: not found"），不能交给 parse_size。
        m = (re.search(r"take\s+up\s+([\d.]+\s*[KMGT]?B?)", usage_text, re.I)
             or re.search(r"占用\s*([\d.]+\s*[KMGT]?B?)", usage_text))
        if m:
            result["disk_usage_bytes"] = parse_size(m.group(1))
            result["available"] = True
        else:
            result["available"] = False
            result["errors"].append(
                usage_text.strip()[:200] or "journal 扫描无输出")
    result["oldest_ts"] = _iso_to_epoch(boot_text)
    return result


def build_journal_vacuum_cmd(age_days: int, size_mb: int) -> str:
    args = []
    if int(age_days) > 0:
        args.append(f"--vacuum-time={int(age_days)}d")
    if int(size_mb) > 0:
        args.append(f"--vacuum-size={int(size_mb)}M")
    if not args:
        return 'echo "ERR|no_vacuum_condition"; true'
    return (f'journalctl {" ".join(args)} --no-pager 2>&1; '
            f'echo "AFTER|$(journalctl --disk-usage 2>&1)"; true')


def parse_journal_vacuum(raw: str) -> dict:
    result = {"freed_bytes": 0, "after_bytes": 0, "errors": []}
    text = raw or ""
    m = re.search(r"freed\s+([\d.]+\s*[KMGT]?B?)", text, re.I)
    if m:
        result["freed_bytes"] = parse_size(m.group(1))
    for line in text.splitlines():
        if line.startswith("AFTER|"):
            body = line.split("|", 1)[1]
            if "permission denied" in body.lower():
                result["errors"].append(body.strip()[:200])
            else:
                result["after_bytes"] = parse_size(body)
    low = text.lower()
    if "permission denied" in low and not result["errors"]:
        result["errors"].append("journal 权限不足")
    return result


# ---------- 作用域解析 ----------

def _as_id(value):
    if value is None or value == "":
        return 0
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 0
    return v if v > 0 else 0


def validate_scope(db_path: str, raw) -> dict:
    """校验 project/env/service/server 归属；返回规范化的字典"""
    if not isinstance(raw, dict):
        raw = {}
    project_id = _as_id(raw.get("project_id"))
    if not project_id:
        raise ServerLogError(400, "scope_required", "缺少 project_id")
    project = dbm.get_record(db_path, "projects", project_id)
    if not project:
        raise ServerLogError(404, "not_found", f"项目不存在: {project_id}")

    env_id = _as_id(raw.get("env_id"))
    service_id = _as_id(raw.get("service_id"))
    server_id = _as_id(raw.get("server_id"))
    if not (env_id or service_id or server_id):
        raise ServerLogError(
            400, "scope_required", "至少提供环境、服务或服务器之一，避免误清整个项目")

    envs = dbm.list_environments(db_path, project_id)
    if env_id:
        env = next((e for e in envs if e["id"] == env_id), None)
        if not env:
            raise ServerLogError(404, "not_found",
                                 f"环境不存在或不属于该项目: {env_id}")
        envs = [env]

    if service_id:
        svc = dbm.get_record(db_path, "services", service_id)
        if not svc or svc.get("project_id") != project_id:
            raise ServerLogError(404, "not_found",
                                 f"服务不存在或不属于该项目: {service_id}")
        services = [svc]
    else:
        services = dbm.list_services(db_path, project_id, enabled_only=True)

    servers = None
    if server_id:
        srv = dbm.get_record(db_path, "servers", server_id)
        if not srv:
            raise ServerLogError(404, "not_found", f"服务器不存在: {server_id}")
        bound = {e["id"] for e in dbm.list_server_envs(db_path, server_id)}
        if env_id and env_id not in bound:
            raise ServerLogError(404, "not_found",
                                 "服务器未绑定所选环境")
        envs = [e for e in envs if e["id"] in bound]
        if not envs:
            raise ServerLogError(404, "not_found",
                                 "服务器未绑定该项目的环境")
        servers = [srv]

    return {"project": project, "envs": envs, "services": services,
            "servers": servers}


def _expand_project_scope(db_path: str, project_id) -> dict:
    """整项目展开（仅供每日自动清理）：全部环境 + 全部启用服务"""
    project = dbm.get_record(db_path, "projects", _as_id(project_id))
    if not project:
        raise ServerLogError(404, "not_found", f"项目不存在: {project_id}")
    return {"project": project,
            "envs": dbm.list_environments(db_path, project["id"]),
            "services": dbm.list_services(db_path, project["id"],
                                          enabled_only=True),
            "servers": None}


def _merge_server_ssh(env_ssh, server):
    """服务器级凭据优先、环境级回退（与 monitor 同语义）；仅内部使用"""
    ssh = dict(env_ssh or {})
    if server.get("ssh_user"):
        ssh["user"] = server["ssh_user"]
    if server.get("ssh_password"):
        ssh["password"] = server["ssh_password"]
    if server.get("ssh_key_file"):
        ssh["key_file"] = server["ssh_key_file"]
    return ssh


_PROCESS_MODES_FALLBACK = ["go_binary", "jar_service", "node_process",
                           "python_process", "rust_binary", "war_tomcat"]


def _process_modes():
    try:
        from deploy_strategies.base import process_modes
        return set(process_modes())
    except Exception:
        return set(_PROCESS_MODES_FALLBACK)


def _unit_name(svc, deploy_mode):
    from deploy_strategies.process_config import derive_unit_name
    return derive_unit_name(svc.get("runtime_config"), svc.get("image_name"),
                            svc.get("name"), deploy_mode=deploy_mode)


def _active_deploy(db_path, project_id, service_id, env_name):
    return dbm.find_active_task(db_path, project_id, "service", service_id,
                                env_name)


def _services_on_log_path(db_path, norm_path):
    """跨项目找出 clear_log_dir 归一化后等于 norm_path 的启用服务列表"""
    out = []
    for svc in dbm.list_records(db_path, "services"):
        if not svc.get("enabled"):
            continue
        raw = (svc.get("clear_log_dir") or "").strip()
        if not raw:
            continue
        try:
            norm = validate_log_root(raw)
        except ServerLogError:
            continue
        if norm != norm_path:
            continue
        project = dbm.get_record(db_path, "projects",
                                 _as_id(svc.get("project_id")))
        if project:
            out.append((project, svc))
    return out


def _path_deploy_conflicts(db_path, server_id, norm_path):
    """同一主机同一目录上任一服务有活动任务即返回 (涉及服务名, 任务列表)。

    只按当前 scope 的服务检查会漏掉共享目录的其它服务/项目：它们发布时同样
    会写 clear_log_dir。主机绑定环境用于确定任务所属 env。
    """
    if not server_id:
        return [], []
    bound = dbm.list_server_envs(db_path, server_id)
    names, tasks = set(), []
    for project, svc in _services_on_log_path(db_path, norm_path):
        env_names = [e["name"] for e in bound
                     if _as_id(e.get("project_id")) == _as_id(project["id"])]
        for env_name in env_names:
            task = dbm.find_active_task(db_path, project["id"], "service",
                                        svc["id"], env_name)
            if task:
                names.add(svc.get("name") or str(svc["id"]))
                tasks.append(task)
                break
    return sorted(names), tasks


def _host_deploy_conflicts(db_path, server_id):
    """该主机绑定环境下任一活动发布。journal vacuum 是整机操作，
    不能只看 clear_log_dir，否则同主机别的项目发布时仍会 vacuum。"""
    if not server_id:
        return [], []
    tasks = dbm.list_server_active_tasks(db_path, server_id)
    names = sorted({t.get("name") or f"task#{t.get('id')}" for t in tasks})
    return names, tasks


def _merge_target_state(existing, target):
    """同 id 目标合并：并集服务/环境，状态取更严格（任一冲突即 skipped）。

    resolve_targets 与每日跨项目合并共用，避免两处规则漂移。
    """
    existing["service_ids"] = sorted(set(existing.get("service_ids") or [])
                                     | set(target.get("service_ids") or []))
    existing["services"] = sorted(set(existing.get("services") or [])
                                  | set(target.get("services") or []))
    existing["envs"] = sorted(set(existing.get("envs") or [])
                              | set(target.get("envs") or []))
    if target.get("conflict_services"):
        existing["conflict_services"] = sorted(
            set(existing.get("conflict_services") or [])
            | set(target["conflict_services"]))
        existing["services"] = sorted(set(existing["services"])
                                      | set(target["conflict_services"]))
    if target.get("deploy_conflict"):
        existing["status"] = "skipped"
        existing["deploy_conflict"] = True
        existing["reason"] = (target.get("reason")
                              or existing.get("reason")
                              or "发布进行中，避免与 clear_log_dir 竞争")
        existing["deploy_task"] = (target.get("deploy_task")
                                   or existing.get("deploy_task"))
    elif existing.get("status") != "skipped":
        existing["status"] = target.get("status") or existing.get("status")
    return existing


def resolve_targets(db_path: str, scope: dict, options: dict,
                    settings: dict) -> dict:
    """解析三类目标（不连接 SSH），返回 {hosts:[...], skipped:[...]}"""
    project = scope["project"]
    project_id = project["id"]
    modes = _process_modes()
    hosts = {}
    skipped = []
    seen_skip = set()

    def add_skip(service, type_, reason, env=""):
        key = (service, type_, reason, env)
        if key in seen_skip:
            return
        seen_skip.add(key)
        skipped.append({"service": service, "type": type_, "reason": reason,
                        "env": env})

    def host_entry(server, env):
        key = (server["host"], int(server.get("ssh_port") or 22))
        entry = hosts.get(key)
        if entry is None:
            entry = {"host": key[0], "ssh_port": key[1],
                     "server_id": server["id"],
                     "ssh_cfg": _merge_server_ssh(env.get("ssh") or {}, server),
                     "targets": [], "_by_id": {}}
            hosts[key] = entry
        return entry

    def add_target(entry, target):
        existing = entry["_by_id"].get(target["id"])
        if existing is None:
            entry["_by_id"][target["id"]] = target
            entry["targets"].append(target)
            return target
        return _merge_target_state(existing, target)

    for env in scope["envs"]:
        env_servers = dbm.list_env_servers(db_path, env["id"])
        if scope["servers"] is not None:
            want = scope["servers"][0]["id"]
            env_servers = [s for s in env_servers if s["id"] == want]
        if not env_servers:
            add_skip("", "server", "环境未绑定服务器", env["name"])
            continue
        for server in env_servers:
            entry = host_entry(server, env)
            for svc in scope["services"]:
                mode = svc.get("deploy_mode") or "container"
                svc_name = svc.get("name") or ""
                conflict = _active_deploy(db_path, project_id, svc["id"],
                                          env["name"])
                base = {"service_ids": [svc["id"]], "services": [svc_name],
                        "envs": [env["name"]]}
                if conflict:
                    base.update({
                        "status": "skipped",
                        "reason": "发布进行中，避免与 clear_log_dir 竞争",
                        "deploy_conflict": True,
                        "deploy_task": conflict})
                else:
                    base.update({"status": "pending"})

                path_text = (svc.get("clear_log_dir") or "").strip()
                if path_text:
                    try:
                        norm = validate_log_root(path_text)
                    except ServerLogError as e:
                        add_skip(svc_name, "host_dir", e.message, env["name"])
                    else:
                        add_target(entry, {
                            "id": f"host_dir:{entry['host']}:{entry['ssh_port']}:{norm}",
                            "type": "host_dir", "path": norm, **base})
                else:
                    add_skip(svc_name, "host_dir", "未配置 clear_log_dir", env["name"])

                if (mode == "container" and (svc.get("service_name") or "")
                        and options.get("include_container")):
                    add_target(entry, {
                        "id": (f"container:{entry['host']}:{entry['ssh_port']}:"
                               f"{svc['service_name']}"),
                        "type": "container",
                        "service_name": svc["service_name"],
                        "image_name": svc.get("image_name") or "", **base})

                if mode in modes and options.get("include_journal"):
                    try:
                        unit = _unit_name(svc, mode)
                    except Exception as e:
                        add_skip(svc_name, "journal", f"单元名派生失败: {e}",
                                 env["name"])
                        continue
                    journal = add_target(entry, {
                        "id": f"journal:{entry['host']}:{entry['ssh_port']}",
                        "type": "journal", "units": [unit],
                        "enabled": True,
                        "service_ids": [svc["id"]], "services": [svc_name],
                        "envs": [env["name"]], "status": "pending"})
                    journal["units"] = sorted(set(journal.get("units") or [])
                                              | {unit})
                    if conflict:
                        journal.update({
                            "status": "skipped",
                            "reason": "发布进行中，避免与 clear_log_dir 竞争",
                            "deploy_conflict": True,
                            "deploy_task": conflict})

    # 共享目录冲突要跨 scope/项目检查：只选服务 a 时，服务 b 可能正发布并写同一目录。
    # journal 是整机操作，只要该主机绑定的任一环境有活动发布就跳过。
    for entry in hosts.values():
        wants_journal = any(t["type"] == "journal" and t.get("enabled")
                            for t in entry["targets"])
        host_names, host_tasks = (
            _host_deploy_conflicts(db_path, entry.get("server_id"))
            if wants_journal else ([], []))
        for t in entry["targets"]:
            if t["type"] == "host_dir":
                names, tasks = _path_deploy_conflicts(
                    db_path, entry.get("server_id"), t["path"])
                if not names:
                    continue
                t["status"] = "skipped"
                t["deploy_conflict"] = True
                t["reason"] = "发布进行中，避免与 clear_log_dir 竞争"
                t["deploy_task"] = (t.get("deploy_task")
                                    or (tasks[0] if tasks else None))
                t["conflict_services"] = names
                t["services"] = sorted(set(t.get("services") or []) | set(names))
            elif (t["type"] == "journal" and t.get("enabled")
                  and host_names):
                t["status"] = "skipped"
                t["deploy_conflict"] = True
                t["reason"] = "主机有发布任务进行中，整机 journal vacuum 一并跳过"
                t["deploy_task"] = (t.get("deploy_task")
                                    or (host_tasks[0] if host_tasks else None))
                t["services"] = sorted(set(t.get("services") or [])
                                       | set(host_names))

    host_list = []
    for entry in hosts.values():
        entry["targets"].sort(key=lambda t: (
            {"host_dir": 0, "container": 1, "journal": 2}.get(t["type"], 9),
            t["id"]))
        entry.pop("_by_id", None)
        host_list.append(entry)
    host_list.sort(key=lambda h: (h["host"], h["ssh_port"]))
    return {"hosts": host_list, "skipped": skipped}


# ---------- plan hash ----------

def plan_hash(scope, options, settings, targets) -> str:
    """只含目标身份与生效设置；不含文件大小/mtime"""
    import hashlib
    ident = []
    for host in targets.get("hosts") or []:
        for t in host.get("targets") or []:
            item = {"type": t.get("type"), "host": host.get("host"),
                    "ssh_port": host.get("ssh_port"),
                    "service_ids": sorted(t.get("service_ids") or [])}
            for key in ("path", "container_id", "units"):
                if t.get(key):
                    item[key] = t[key]
            ident.append(item)
    ident.sort(key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    payload = {
        "options": {"include_container": bool(options.get("include_container")),
                    "include_journal": bool(options.get("include_journal"))},
        "settings": {
            "server_log_retention_days": settings.get("server_log_retention_days"),
            "server_log_max_file_mb": settings.get("server_log_max_file_mb"),
            "server_log_journal_max_age_days":
                settings.get("server_log_journal_max_age_days"),
            "server_log_journal_max_size_mb":
                settings.get("server_log_journal_max_size_mb"),
        },
        "targets": ident,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _merge_options(options, settings):
    opts = {}
    for key in ("include_container", "include_journal"):
        val = (options or {}).get(key) if isinstance(options, dict) else None
        if val is None:
            val = bool(settings.get("server_log_" + key))
        if not isinstance(val, bool):
            raise ServerLogError(400, "bad_request", f"{key} 需为布尔值")
        opts[key] = val
    return opts


# ---------- 主机锁 ----------

class _HostLock:
    """同一主机跨进程互斥；OS 在当前进程退出时自动释放文件锁"""

    def __init__(self, host, port):
        self.key = (f"server-log-host:{str(host).strip().lower()}:"
                    f"{int(port or 22)}")
        self._lock = None

    def acquire(self, blocking=False):
        if self._lock is not None:
            return True
        try:
            self._lock = try_resource_lock(self.key)
        except BlockingIOError:
            return False
        return True

    def release(self):
        if self._lock is not None:
            self._lock.release()
            self._lock = None


def _lock_for(host, port):
    return _HostLock(host, port)


def _try_acquire_hosts(host_infos):
    """按主机非阻塞取锁；任何异常都先释放已取得的锁再原样上抛"""
    acquired = []
    busy = []
    try:
        for info in host_infos:
            lock = _lock_for(info["host"], info.get("ssh_port") or 22)
            if lock.acquire(blocking=False):
                acquired.append(lock)
            else:
                busy.append(info["host"])
    except BaseException:
        for lock in acquired:
            lock.release()
        raise
    return acquired, busy


def _acquire_hosts(host_infos):
    acquired, busy = _try_acquire_hosts(host_infos)
    if busy:
        for lock in acquired:
            lock.release()
        raise HostBusy(busy)
    return acquired


# ---------- SSH 适配 ----------

def _default_ssh_exec(host, port, ssh_cfg, cmd, timeout=30):
    """惰性委托 webapp.monitor._ssh_exec（测试只 patch 本适配器）"""
    from . import monitor
    return monitor._ssh_exec(host, port, ssh_cfg, cmd, timeout=timeout)


def _exec(ssh_exec, host, port, ssh_cfg, cmd, timeout):
    fn = ssh_exec or _default_ssh_exec
    return fn(host, port, ssh_cfg, cmd, timeout)


# ---------- 扫描主机 ----------

def _path_under_root(path: str, real: str) -> bool:
    """FILE 路径必须落在 ROOT realpath 之内（按词法归一，防 .. 绕过）"""
    normalized = posixpath.normpath(path)
    root = posixpath.normpath(real)
    if normalized == root:
        return True
    prefix = "/" if root == "/" else root.rstrip("/") + "/"
    return normalized.startswith(prefix)


def _classify_host_dir_target(target, parsed, settings, now):
    root = (parsed["roots"] or [{}])[0]
    warning_items = list(parsed.get("warning_items") or [])
    target["warnings"] = [w["message"] for w in warning_items]
    target["status"] = "ok"
    if not root or not root.get("ok"):
        target["status"] = "error"
        target["errors"] = [{"path": target.get("path"),
                             "message": (parsed["errors"][0]["message"]
                                         if parsed["errors"] else "根目录校验失败")}]
        target.update({"files": 0, "bytes": 0, "reclaimable_bytes": 0,
                       "oldest_ts": 0, "newest_ts": 0, "delete_files": 0,
                       "truncate_files": 0, "kept_files": 0, "skipped": []})
        return target
    real = root["real"]
    root_files = [f for f in parsed["files"]
                  if f.get("root") == target.get("path")]
    outside = [f for f in root_files if not _path_under_root(f["path"], real)]
    for f in outside:
        message = f"FILE 路径不在 ROOT realpath 之下: {f['path']}"
        warning_items.append({"message": message, "root": target.get("path"),
                              "blocking": True})
        target["warnings"].append(message)
    files = [f for f in root_files if _path_under_root(f["path"], real)]
    files = [f for f in files if is_allowed_log_name(
        posixpath.basename(f["path"]))]
    newest = max(files, key=lambda f: f["mtime"])["path"] if files else ""
    cutoff = int(now) - int(settings["server_log_retention_days"]) * 86400
    max_bytes = int(settings["server_log_max_file_mb"]) * 1024 * 1024
    active_since = int(now) - _ACTIVE_WINDOW_SECONDS
    decisions = [classify_host_dir_entry(
        f, cutoff_ts=cutoff, max_bytes=max_bytes, newest_path=newest,
        active_since=active_since) for f in files]
    target.update({
        "status": "ok",
        "files": len(files),
        "bytes": sum(f["size"] for f in files),
        "reclaimable_bytes": sum(d["reclaimable"] for d in decisions),
        "oldest_ts": min((f["mtime"] for f in files), default=0),
        "newest_ts": max((f["mtime"] for f in files), default=0),
        "delete_files": sum(1 for d in decisions if d["action"] == "delete"),
        "truncate_files": sum(1 for d in decisions if d["action"] == "truncate"),
        "kept_files": sum(1 for d in decisions if d["action"] == "keep"),
        "skipped": [{"path": d["path"], "reason": d["reason"]}
                    for d in decisions if d["action"] == "skip"][:20],
        "root_real": real,
        "errors": parsed["errors"],
    })
    # 阻断只看解析器给出的结构化标记；文案变化不会让防护静默失效。
    bad = [w for w in warning_items if w.get("blocking")]
    if bad:
        target["status"] = "error"
        target["errors"] = list(target.get("errors") or []) + [
            {"path": target.get("path") or "", "message": w["message"]}
            for w in bad]
    return target


def _scan_one_host(host_info, options, settings, ssh_exec, now):
    host, port = host_info["host"], host_info["ssh_port"]
    ssh_cfg = host_info["ssh_cfg"]
    out = {"host": host, "ssh_port": port, "ssh_ok": False,
           "targets": [], "errors": []}
    results = {}
    # 发布中的目标直接判 skipped，不参与任何扫描命令（含只读 docker/journal）。
    blocked = [t for t in host_info["targets"] if t.get("deploy_conflict")]
    active = [t for t in host_info["targets"] if not t.get("deploy_conflict")]
    for t in blocked:
        res = dict(t)
        res["status"] = "skipped"
        res["reason"] = (t.get("reason")
                         or "发布进行中，避免与 clear_log_dir 竞争")
        results[t["id"]] = res
    try:
        dir_targets = [t for t in active if t["type"] == "host_dir"]
        if dir_targets:
            cmd = build_host_dir_scan_cmd([t["path"] for t in dir_targets], now)
            raw = _exec(ssh_exec, host, port, ssh_cfg, cmd, _SCAN_TIMEOUT)
            parsed_all = parse_host_dir_scan(raw)
            for t in dir_targets:
                # 告警与 FILE 都按 ROOT 归属，一个目录的坏行不影响同主机
                # 另一个目录的可执行性。
                items = [w for w in parsed_all["warning_items"]
                         if w.get("root") == t["path"]]
                files = [f for f in parsed_all["files"]
                         if f.get("root") == t["path"]]
                root = next((r for r in parsed_all["roots"]
                             if r["requested"] == t["path"]), None)
                if root is None:
                    err = next((e for e in parsed_all["errors"]
                                if e["path"] == t["path"]), None)
                    sub = {"roots": [], "files": files, "errors":
                           [err] if err else [],
                           "warnings": [w["message"] for w in items],
                           "warning_items": items}
                else:
                    sub = {"roots": [root], "files": files,
                           "errors": [e for e in parsed_all["errors"]
                                      if e["path"] == t["path"]],
                           "warnings": [w["message"] for w in items],
                           "warning_items": items}
                results[t["id"]] = _classify_host_dir_target(
                    dict(t), sub, settings, now)

        container_targets = [t for t in active
                             if t["type"] == "container"]
        if container_targets:
            raw = _exec(ssh_exec, host, port, ssh_cfg,
                        build_container_candidates_cmd(), _SCAN_TIMEOUT)
            selections = {}
            ids = []
            for t in container_targets:
                sel = select_containers(raw, t.get("service_name", ""),
                                        t.get("image_name", ""))
                selections[t["id"]] = sel
                if sel.get("status") == "ok":
                    ids.append(sel["container"]["id"])
            inspected = {}
            docker_root = ""
            if ids:
                raw2 = _exec(ssh_exec, host, port, ssh_cfg,
                             build_container_inspect_cmd(sorted(set(ids))),
                             _SCAN_TIMEOUT)
                parsed_inspect = parse_container_inspect(raw2)
                docker_root = parsed_inspect["docker_root"]
                inspected = {c["id"]: c for c in parsed_inspect["containers"]}
            for t in container_targets:
                sel = selections[t["id"]]
                base = dict(t)
                if sel.get("status") != "ok":
                    base.update({"status": "skipped",
                                 "reason": sel.get("reason") or "未能安全定位容器",
                                 "candidates": [
                                     {"id": c.get("id"), "name": c.get("name")}
                                     for c in (sel.get("candidates") or [])]})
                    results[t["id"]] = base
                    continue
                cid = sel["container"]["id"]
                info = inspected.get(cid)
                if info is None:
                    base.update({"status": "skipped", "reason": "docker inspect 无结果"})
                    results[t["id"]] = base
                    continue
                base.update({"container_id": info["id"] or cid,
                             "container_name": info["name"] or
                             sel["container"]["name"],
                             "image": info["image"] or sel["container"]["image"],
                             "driver": info["driver"],
                             "log_path": info["log_path"]})
                if info["driver"] != "json-file":
                    base.update({"status": "skipped",
                                 "reason": f"日志驱动 {info['driver'] or '未知'} 非 json-file"})
                    results[t["id"]] = base
                    continue
                if not container_log_path_allowed(info["log_path"], docker_root):
                    base.update({"status": "skipped",
                                 "reason": "LogPath 不在 DockerRootDir/containers 下"})
                    results[t["id"]] = base
                    continue
                raw3 = _exec(
                    ssh_exec, host, port, ssh_cfg,
                    build_container_log_scan_cmd(info["log_path"], docker_root),
                    _SCAN_TIMEOUT)
                scan = parse_container_log_scan(raw3)
                if scan["errors"]:
                    base.update({"status": "error", "errors": scan["errors"],
                                 "bytes": scan["bytes"],
                                 "reclaimable_bytes": scan["bytes"]})
                else:
                    base.update({
                        "status": "ok", "bytes": scan["bytes"] or 0,
                        "reclaimable_bytes": scan["bytes"] or 0,
                        "oldest_ts": scan["oldest_ts"],
                        "newest_ts": scan["newest_ts"],
                        "docker_root": docker_root})
                results[t["id"]] = base

        journal_targets = [t for t in active
                           if t["type"] == "journal"]
        for t in journal_targets:
            base = dict(t)
            raw = _exec(ssh_exec, host, port, ssh_cfg,
                        build_journal_scan_cmd(t.get("units") or []),
                        _SCAN_TIMEOUT)
            parsed = parse_journal_scan(raw)
            base.update({
                "disk_usage_bytes": parsed["disk_usage_bytes"],
                "reclaimable_bytes": (parsed["disk_usage_bytes"]
                                      if t.get("enabled") else 0),
                "oldest_ts": parsed["oldest_ts"],
                "newest_ts": parsed["newest_ts"],
                "units_status": parsed["units"],
            })
            if not t.get("enabled"):
                base.update({
                    "status": "disabled", "enabled": False,
                    "reason": "默认关闭：journal 清理为整机 vacuum，"
                              "不能按 unit 精确删除"})
            elif parsed["errors"] or not parsed["available"]:
                base.update({"status": "error", "enabled": True,
                             "errors": parsed["errors"] or ["journal 扫描失败"]})
            else:
                base.update({"status": "ok", "enabled": True,
                             "reason": "整机级 vacuum，影响该主机所有服务与系统日志"})
            results[t["id"]] = base

        out["ssh_ok"] = True
    except Exception as e:  # 单主机失败不影响其它主机
        out["errors"].append(str(e)[:300])
    for t in host_info["targets"]:
        res = results.get(t["id"])
        if res is None:
            res = dict(t)
            if out["ssh_ok"]:
                res.setdefault("status", "error")
                res["reason"] = "目标未产生扫描结果"
            else:
                res["status"] = "error"
                res["errors"] = list(out["errors"]) or ["SSH 执行失败"]
        out["targets"].append(res)
    if out["errors"] and not out["ssh_ok"]:
        for t in out["targets"]:
            t["status"] = "error"
            t["errors"] = list(out["errors"])
    return out


def _public_target(t):
    out = {}
    for key, value in t.items():
        if key in ("ssh_cfg", "root_real", "deploy_task"):
            continue
        out[key] = value
    return out


def _summarize(hosts, skipped):
    targets = files = total = reclaimable = skipped_count = 0
    skipped_count = len(skipped)
    for h in hosts:
        for t in h["targets"]:
            targets += 1
            if t.get("status") in ("skipped", "disabled"):
                skipped_count += 1
            if t["type"] == "host_dir":
                files += int(t.get("files") or 0)
                total += int(t.get("bytes") or 0)
                if t.get("status") == "ok":
                    reclaimable += int(t.get("reclaimable_bytes") or 0)
            elif t["type"] == "container":
                files += 1 if t.get("bytes") else 0
                total += int(t.get("bytes") or 0)
                if t.get("status") == "ok":
                    reclaimable += int(t.get("reclaimable_bytes") or 0)
            elif t["type"] == "journal":
                files += 1 if t.get("disk_usage_bytes") else 0
                total += int(t.get("disk_usage_bytes") or 0)
                if t.get("status") == "ok":
                    reclaimable += int(t.get("reclaimable_bytes") or 0)
    return {"targets": targets, "files": files, "bytes": total,
            "reclaimable_bytes": reclaimable, "skipped": skipped_count}


def _scan_locked(host_infos, options, settings, ssh_exec, now):
    if not host_infos:
        return {"hosts": [], "errors": []}
    results = {}
    workers = min(_MAX_SCAN_WORKERS, len(host_infos))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_scan_one_host, h, options, settings,
                               ssh_exec, now): h for h in host_infos}
        for fut, h in futures.items():
            try:
                results[(h["host"], h["ssh_port"])] = fut.result(
                    timeout=_SCAN_TIMEOUT + 10)
            except Exception as e:
                results[(h["host"], h["ssh_port"])] = {
                    "host": h["host"], "ssh_port": h["ssh_port"],
                    "ssh_ok": False, "errors": [str(e)[:300]],
                    "targets": [dict(t, status="error",
                                     errors=[str(e)[:300]])
                                for t in h["targets"]]}
    return {"hosts": [results[(h["host"], h["ssh_port"])] for h in host_infos]}


def _build_scan_payload(scope, options, settings, targets, scanned):
    payload_hosts = []
    for h in scanned["hosts"]:
        payload_hosts.append({
            "host": h["host"], "ssh_port": h["ssh_port"],
            "ssh_ok": bool(h.get("ssh_ok")),
            "targets": [_public_target(t) for t in h["targets"]],
            "errors": h.get("errors") or []})
    return {
        "dry_run": True,
        "plan_hash": plan_hash(scope, options, settings, scanned),
        "generated_at": int(time.time()),
        "settings": settings,
        "options": options,
        "summary": _summarize(payload_hosts, targets["skipped"]),
        "hosts": payload_hosts,
        "skipped": targets["skipped"],
    }


# ---------- 审计 ----------

def audit_operation(db_path, user_id, username, action, scope, result,
                    via="web"):
    """写审计；scope 只放 ID，result 只放计数/host，绝不包含 SSH 凭据"""
    hosts_list = result.get("hosts_list") or []
    detail = {
        "scope": {k: scope.get(k) for k in
                  ("project_id", "env_id", "service_id", "server_id")
                  if scope.get(k)},
        "hosts": hosts_list,
        "hosts_count": result.get("hosts_count", len(hosts_list)),
        # targets 与 skipped_targets 都是目标数；主机数看 hosts_count。
        "targets": result.get("targets", 0),
        "deleted_files": result.get("deleted_files", 0),
        "truncated_files": result.get("truncated_files", 0),
        "freed_bytes": result.get("freed_bytes", 0),
        "journal_freed_bytes": result.get("journal_freed_bytes", 0),
        "skipped": result.get("skipped", 0),
        "skipped_targets": result.get("skipped_targets", 0),
        "via": via,
    }
    dbm.create_audit(db_path, user_id or 0, username or "", action,
                     "server_logs", 0, detail)


def _scope_ids(scope):
    out = {"project_id": scope["project"]["id"]}
    if len(scope.get("envs") or []) == 1:
        out["env_id"] = scope["envs"][0]["id"]
    if len(scope.get("services") or []) == 1:
        out["service_id"] = scope["services"][0]["id"]
    if scope.get("servers"):
        out["server_id"] = scope["servers"][0]["id"]
    return out


# ---------- 公共 API ----------

def scan(db_path: str, scope: dict, options: dict = None, ssh_exec=None,
         user_id: int = 0, username: str = "", via: str = "web",
         settings: dict = None) -> dict:
    """dry-run 扫描预览；不产生任何变更。主机忙抛 HostBusy(409)。"""
    settings = settings or load_settings(db_path)
    opts = _merge_options(options, settings)
    scope_n = validate_scope(db_path, scope)
    targets = resolve_targets(db_path, scope_n, opts, settings)
    host_infos = targets["hosts"]
    locks = _acquire_hosts(host_infos)
    try:
        now = int(time.time())
        scanned = _scan_locked(host_infos, opts, settings, ssh_exec, now)
        payload = _build_scan_payload(scope_n, opts, settings, targets, scanned)
    finally:
        for lock in locks:
            lock.release()
    summary = payload["summary"]
    audit_operation(db_path, user_id, username,
                    "agent_server_log_scan" if via == "agent"
                    else "server_log_scan", _scope_ids(scope_n),
                    dict(summary, hosts_list=[h["host"] for h in payload["hosts"]]),
                    via=via)
    return payload


def _deploy_conflicts(scanned):
    blocked = []
    for h in scanned["hosts"]:
        for t in h["targets"]:
            if t.get("deploy_conflict"):
                blocked.extend(t.get("services") or [])
    return sorted(set(blocked))


def _host_conflicts_now(db_path, host_infos):
    """执行前重查：共享目录冲突与主机活动发布（整机 journal）。"""
    names = set()
    for h in host_infos:
        targets = h.get("targets") or []
        if any(t.get("type") == "journal" and t.get("enabled")
               for t in targets):
            found, _ = _host_deploy_conflicts(db_path, h.get("server_id"))
            names.update(found)
        for t in targets:
            if t.get("type") != "host_dir":
                continue
            found, _ = _path_deploy_conflicts(
                db_path, h.get("server_id"), t.get("path"))
            names.update(found)
    return sorted(names)


def _execute_one_host(host_info, scanned_host, settings, options, ssh_exec, now,
                      db_path=None):
    host, port = host_info["host"], host_info["ssh_port"]
    ssh_cfg = host_info["ssh_cfg"]
    scanned_by_id = {t["id"]: t for t in scanned_host["targets"]}
    out = {"host": host, "ssh_port": port, "ssh_ok": bool(scanned_host.get("ssh_ok")),
           "targets": [], "errors": list(scanned_host.get("errors") or [])}
    for t in host_info["targets"]:
        st = scanned_by_id.get(t["id"], {})
        res = {"id": t["id"], "type": t["type"],
               "service_ids": t.get("service_ids") or [],
               "services": t.get("services") or [],
               "envs": t.get("envs") or [],
               "deleted_files": 0, "truncated_files": 0, "freed_bytes": 0,
               "journal_freed_bytes": 0, "errors": []}
        if t.get("deploy_conflict") or st.get("deploy_conflict"):
            res.update({"status": "skipped",
                        "reason": st.get("reason")
                        or "发布进行中，避免与 clear_log_dir 竞争"})
            out["targets"].append(res)
            continue
        # 扫描到执行之间仍可能有新发布：host_dir 在执行前按主机+目录重查一次，
        # 冲突则绝不下发 rm/truncate。
        if t["type"] == "host_dir" and db_path:
            names, _ = _path_deploy_conflicts(
                db_path, host_info.get("server_id"), t["path"])
            if names:
                res.update({"status": "skipped",
                            "reason": "发布进行中，避免与 clear_log_dir 竞争",
                            "services": sorted(set(res.get("services") or [])
                                               | set(names))})
                out["targets"].append(res)
                continue
        # journal 是整机级操作：扫描到执行之间该主机任一新发布都要拦住。
        if t["type"] == "journal" and t.get("enabled") and db_path:
            names, _ = _host_deploy_conflicts(
                db_path, host_info.get("server_id"))
            if names:
                res.update({"status": "skipped",
                            "reason": "主机有发布任务进行中，"
                                      "整机 journal vacuum 一并跳过",
                            "services": sorted(set(res.get("services") or [])
                                               | set(names))})
                out["targets"].append(res)
                continue
        if st.get("status") in ("skipped", "disabled"):
            res.update({"status": st["status"], "reason": st.get("reason", "")})
            out["targets"].append(res)
            continue
        if st.get("status") != "ok":
            res.update({"status": "error",
                        "errors": st.get("errors") or ["扫描失败"]})
            out["targets"].append(res)
            continue
        if t["type"] == "container" and not options.get("include_container"):
            res.update({"status": "skipped", "reason": "本次未包含容器日志"})
            out["targets"].append(res)
            continue
        if t["type"] == "journal" and not options.get("include_journal"):
            res.update({"status": "disabled", "reason": "本次未包含 journal"})
            out["targets"].append(res)
            continue
        try:
            if t["type"] == "host_dir":
                raw = _exec(
                    ssh_exec, host, port, ssh_cfg,
                    build_host_dir_cleanup_cmd(
                        t["path"], settings["server_log_retention_days"],
                        settings["server_log_max_file_mb"], now),
                    _EXEC_TIMEOUT)
                parsed = parse_host_dir_cleanup(raw)
                if not parsed["done"]:
                    status = "error"  # 无 DONE 时计数不可信，必须重试
                elif parsed["errors"]:
                    status = "partial"
                else:
                    status = "ok"
                res.update({"deleted_files": parsed["deleted_files"],
                            "truncated_files": parsed["truncated_files"],
                            "freed_bytes": parsed["freed_bytes"],
                            "errors": parsed["errors"],
                            "warnings": parsed["warnings"],
                            "status": status})
            elif t["type"] == "container":
                raw = _exec(
                    ssh_exec, host, port, ssh_cfg,
                    build_container_truncate_cmd(
                        st.get("log_path", ""), st.get("docker_root", "")),
                    _EXEC_TIMEOUT)
                parsed = parse_container_truncate(raw)
                res.update({
                    "truncated_files": 1 if parsed["ok"] else 0,
                    "freed_bytes": int(st.get("bytes") or 0) if parsed["ok"] else 0,
                    "errors": parsed["errors"],
                    "status": "ok" if parsed["ok"] else "error"})
            elif t["type"] == "journal":
                raw = _exec(
                    ssh_exec, host, port, ssh_cfg,
                    build_journal_vacuum_cmd(
                        settings["server_log_journal_max_age_days"],
                        settings["server_log_journal_max_size_mb"]),
                    _EXEC_TIMEOUT)
                parsed = parse_journal_vacuum(raw)
                res.update({"journal_freed_bytes": parsed["freed_bytes"],
                            "after_bytes": parsed["after_bytes"],
                            "errors": parsed["errors"],
                            "status": "partial" if parsed["errors"] else "ok"})
            else:
                res.update({"status": "error", "errors": ["未知目标类型"]})
        except Exception as e:
            res.update({"status": "error", "errors": [str(e)[:300]]})
        out["targets"].append(res)
    return out


def _execute_locked(host_infos, scanned, settings, options, ssh_exec, now,
                    db_path=None):
    if not host_infos:
        return {"hosts": []}
    scanned_map = {(h["host"], h["ssh_port"]): h for h in scanned["hosts"]}
    results = {}
    workers = min(_MAX_SCAN_WORKERS, len(host_infos))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {}
        for h in host_infos:
            sh = scanned_map.get((h["host"], h["ssh_port"])) or {
                "host": h["host"], "ssh_port": h["ssh_port"], "ssh_ok": False,
                "targets": [], "errors": ["缺少扫描结果"]}
            futures[pool.submit(_execute_one_host, h, sh, settings,
                                options, ssh_exec, now, db_path)] = h
        for fut, h in futures.items():
            key = (h["host"], h["ssh_port"])
            try:
                results[key] = fut.result(timeout=_EXEC_TIMEOUT + 10)
            except Exception as e:
                results[key] = {"host": h["host"], "ssh_port": h["ssh_port"],
                                "ssh_ok": False, "targets": [],
                                "errors": [str(e)[:300]]}
    return {"hosts": [results[(h["host"], h["ssh_port"])] for h in host_infos]}


def _totals(executed):
    deleted = truncated = freed = journal_freed = 0
    errors = []
    for h in executed["hosts"]:
        for t in h["targets"]:
            deleted += int(t.get("deleted_files") or 0)
            truncated += int(t.get("truncated_files") or 0)
            freed += int(t.get("freed_bytes") or 0)
            journal_freed += int(t.get("journal_freed_bytes") or 0)
            for err in t.get("errors") or []:
                errors.append({"host": h["host"], "target": t["id"],
                               "error": err})
    return {"deleted_files": deleted, "truncated_files": truncated,
            "freed_bytes": freed, "journal_freed_bytes": journal_freed,
            "errors": errors}


def cleanup(db_path: str, scope: dict, plan_hash_value: str,
            options: dict = None, confirm: bool = False,
            confirm_journal_scope: bool = False, ssh_exec=None,
            user_id: int = 0, username: str = "", via: str = "web",
            settings: dict = None) -> dict:
    """受控执行：重新扫描并比对 plan_hash；不匹配 409，不执行任何主机。"""
    settings = settings or load_settings(db_path)
    opts = _merge_options(options, settings)
    scope_n = validate_scope(db_path, scope)
    if not confirm:
        raise ServerLogError(400, "confirm_required", "执行清理必须显式确认")
    if not plan_hash_value:
        raise ServerLogError(400, "plan_hash_required",
                             "缺少 plan_hash，请先扫描预览")
    if opts["include_journal"] and not confirm_journal_scope:
        raise ServerLogError(
            400, "journal_confirmation_required",
            "journal 清理是整机级 vacuum，请确认影响范围后再执行")

    targets = resolve_targets(db_path, scope_n, opts, settings)
    host_infos = targets["hosts"]
    locks = _acquire_hosts(host_infos)
    try:
        now = int(time.time())
        scanned = _scan_locked(host_infos, opts, settings, ssh_exec, now)
        new_hash = plan_hash(scope_n, opts, settings, scanned)
        if new_hash != plan_hash_value:
            raise ServerLogError(
                409, "plan_changed",
                "目标或设置已变化，请重新扫描后再执行")
        conflicts = sorted(set(_deploy_conflicts(scanned))
                           | set(_host_conflicts_now(db_path, host_infos)))
        if conflicts:
            raise ServerLogError(
                409, "deploy_in_progress",
                f"服务 {', '.join(conflicts)} 有发布任务进行中，请稍后重试"
                "（避免与 clear_log_dir 竞争）",
                {"services": conflicts})
        executed = _execute_locked(host_infos, scanned, settings, opts,
                                   ssh_exec, now, db_path)
    finally:
        for lock in locks:
            lock.release()

    totals = _totals(executed)
    hosts_public = []
    for h in executed["hosts"]:
        hosts_public.append({
            "host": h["host"], "ssh_port": h["ssh_port"],
            "ssh_ok": bool(h.get("ssh_ok")),
            "errors": h.get("errors") or [],
            "targets": h["targets"]})
    skipped = sum(1 for h in hosts_public for t in h["targets"]
                  if t.get("status") in ("skipped", "disabled"))
    result = {
        "dry_run": False,
        "generated_at": int(time.time()),
        "summary": {
            "hosts": len(hosts_public),
            "targets": sum(len(h["targets"]) for h in hosts_public),
            "deleted_files": totals["deleted_files"],
            "truncated_files": totals["truncated_files"],
            "freed_bytes": totals["freed_bytes"],
            "journal_freed_bytes": totals["journal_freed_bytes"],
            "skipped": skipped,
            "errors": len(totals["errors"]),
        },
        "hosts": hosts_public,
        "errors": totals["errors"],
    }
    audit_operation(db_path, user_id, username,
                    "agent_server_log_cleanup" if via == "agent"
                    else "server_log_cleanup", _scope_ids(scope_n),
                    dict(result["summary"],
                         hosts_list=[h["host"] for h in hosts_public]),
                    via=via)
    return result


# ---------- 每日自动清理 ----------

def _merge_daily_hosts(merged, extra):
    """跨项目合并同主机目标：按 id 合并并取更严格状态，不能只 extend。"""
    for h in extra["hosts"]:
        key = (h["host"], h["ssh_port"])
        host = merged.get(key)
        if host is None:
            host = {"host": h["host"], "ssh_port": h["ssh_port"],
                    "ssh_cfg": h["ssh_cfg"],
                    "server_id": h.get("server_id"),
                    "targets": [], "_by_id": {}}
            merged[key] = host
        for t in h["targets"]:
            existing = host["_by_id"].get(t["id"])
            if existing is None:
                copy = dict(t)
                host["_by_id"][t["id"]] = copy
                host["targets"].append(copy)
            else:
                _merge_target_state(existing, t)


def run_daily(db_path: str, ssh_exec) -> dict:
    """每日自动清理入口：默认关闭；同日只跑一次；异常全部吞掉。"""
    try:
        settings = load_settings(db_path)
        if not settings.get("server_log_auto_enabled"):
            return {"ran": False, "reason": "disabled"}
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if settings.get("server_log_auto_last_date") == today:
            return {"ran": False, "reason": "already_today"}
        if not ssh_exec:
            return {"ran": False, "reason": "no_ssh"}

        opts = {"include_container": bool(settings["server_log_include_container"]),
                "include_journal": bool(settings["server_log_include_journal"])}
        merged = {}
        skipped_all = []
        for proj in dbm.list_records(db_path, "projects"):
            try:
                scope = _expand_project_scope(db_path, proj["id"])
                resolved = resolve_targets(db_path, scope, opts, settings)
            except ServerLogError as e:
                skipped_all.append({"project": proj["name"], "reason": e.message})
                continue
            _merge_daily_hosts(merged, resolved)
            skipped_all.extend(resolved["skipped"])

        host_infos = list(merged.values())
        for h in host_infos:
            h.pop("_by_id", None)
        if not host_infos:
            return {"ran": False, "reason": "no_targets"}

        acquired, busy = _try_acquire_hosts(host_infos)
        run_hosts = [h for h in host_infos if h["host"] not in busy]
        scanned = {"hosts": []}
        executed = {"hosts": []}
        try:
            now = int(time.time())
            if run_hosts:
                scanned = _scan_locked(run_hosts, opts, settings, ssh_exec, now)
                executed = _execute_locked(run_hosts, scanned, settings,
                                           opts, ssh_exec, now, db_path)
        finally:
            for lock in acquired:
                lock.release()

        totals = _totals(executed)
        # 只有目标真正执行成功（ok/partial）才算本轮成功并写日期；
        # 全部 error/skipped（含发布冲突）留待下一小时重试。
        processed = [t for h in executed["hosts"] for t in h["targets"]
                     if t.get("status") in ("ok", "partial")]
        total_targets = sum(len(h["targets"]) for h in executed["hosts"])
        skipped_targets = sum(1 for h in executed["hosts"]
                              for t in h["targets"]
                              if t.get("status") in ("skipped", "disabled"))
        result = {"ran": bool(processed),
                  "hosts": [h["host"] for h in run_hosts],
                  "busy": busy, "skipped": skipped_all[:50],
                  "skipped_targets": skipped_targets,
                  "settings": settings, **{k: totals[k] for k in
                                           ("deleted_files", "truncated_files",
                                            "freed_bytes", "journal_freed_bytes")},
                  "errors": totals["errors"][:50]}
        if processed:
            _write_setting(db_path, "server_log_auto_last_date", today)
        audit_operation(db_path, 0, "system", "auto_server_log_cleanup",
                        {"project_id": 0},
                        dict(totals, hosts_list=result["hosts"],
                             # hosts_count 是主机数；targets/skipped_targets
                             # 都是已接管主机的目标数，避免同条审计混用单位。
                             hosts_count=len(run_hosts),
                             targets=total_targets,
                             skipped_targets=skipped_targets,
                             skipped=len(skipped_all)),
                        via="system")
        if not processed:
            if not run_hosts:
                result["reason"] = "host_busy"
            elif total_targets and skipped_targets == total_targets:
                result["reason"] = "all_skipped"
            else:
                result["reason"] = "all_failed"
        return result
    except Exception as e:  # 绝不让自动清理打断采集主循环
        print(f"[server-logs] 每日清理异常: {e!r}", file=sys.stderr)
        return {"ran": False, "reason": "error", "error": str(e)[:300]}