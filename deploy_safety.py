"""发布链外部字符串安全边界：版本号白名单与远端路径边界。

只做最小校验，不改变正常输入的语义：
- 版本号是命令行/镜像 tag 的组成部分，只允许字母数字开头与 ``. _ - +``；
- 远端路径必须为绝对路径，拒绝根目录与系统关键前缀；路径中的空格、中文等
  正常字符不受影响，命令层仍会用 ``shlex.quote`` 作为单一参数传递。
"""
import posixpath
import re

# 起始字母/数字，随后允许 . _ - +；长度限制避免异常超长参数进入远端命令
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")

# 明确拒绝的系统关键前缀（路径等于前缀或位于其下）；/var 本身不拦，
# 因为 /var/log 等是合法日志目录
_CRITICAL_PATH_PREFIXES = (
    "/bin", "/sbin", "/usr", "/boot", "/dev", "/proc", "/sys",
    "/etc", "/root", "/run", "/var/run", "/lib", "/lib64", "/var/lib/docker",
)


def validate_version(value, label: str = "版本号"):
    """校验版本号/上一版本号；空值与 None 保持原样（auto-version 场景）。"""
    if value is None or value == "":
        return value
    if not isinstance(value, str) or not _VERSION_RE.fullmatch(value):
        raise ValueError(
            f"{label}格式非法（仅允许字母、数字和 . _ - +，且以字母或数字开头）")
    return value


def validate_remote_path(value, label: str, allow_empty: bool = False) -> str:
    """校验远端绝对路径边界；返回原值，不改变调用方的路径语义。

    规范化副本只用于判定，不回写入参；首尾空白显式拒绝，不做静默裁剪。
    """
    raw = "" if value is None else str(value)
    if raw != raw.strip():
        raise ValueError(f"{label}首尾空白字符非法，已拒绝: {raw!r}")
    if not raw:
        if allow_empty:
            return ""
        raise ValueError(f"{label}不能为空")
    if any(ch in raw for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"{label}包含控制字符，已拒绝")
    if not raw.startswith("/"):
        raise ValueError(f"{label}必须为远端绝对路径，已拒绝: {raw}")
    normalized = posixpath.normpath(raw)
    # POSIX 保留恰好两个前导斜杠（//host），Linux 上 //etc 与 /etc 等价；
    # 比较前折叠为单斜杠，否则前缀判定会整体落空
    if normalized.startswith("//"):
        normalized = "/" + normalized.lstrip("/")
    if normalized == "/":
        raise ValueError(f"{label}不能是根目录 /")
    for prefix in _CRITICAL_PATH_PREFIXES:
        if normalized == prefix or normalized.startswith(prefix + "/"):
            raise ValueError(f"{label}指向系统关键目录，已拒绝: {raw}")
    return raw
