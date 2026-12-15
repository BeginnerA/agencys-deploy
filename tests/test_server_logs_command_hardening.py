"""server_logs 远端命令面加固用例。

所有远端命令先写进仓库外临时目录的 .sh 文件，再由真实 bash 执行；
不使用 ``bash -c`` 内联（内联会先吃掉一层反斜杠，结论不可靠）。
主机与远端工具均为本地替身，不连接任何真实服务器。
"""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import server_logs as sl  # noqa: E402

BASH = shutil.which("bash") or shutil.which("bash.exe")


def _tmp_base() -> Path:
    """临时目录必须在仓库外：Windows 用 D:/tmp，其它平台用系统临时目录。"""
    base = Path("D:/tmp") if os.name == "nt" else Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return base


class _BashHarness(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(BASH, "需要 bash 才能真实执行远端脚本")
        self.tmp = Path(tempfile.mkdtemp(
            prefix="server-logs-hardening-", dir=str(_tmp_base())))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run(self, body: str) -> subprocess.CompletedProcess:
        script = self.tmp / "remote.sh"
        script.write_text("#!/bin/bash\nset -u\n" + body + "\n",
                          encoding="utf-8")
        return subprocess.run(
            [BASH, script.as_posix()], cwd=str(self.tmp),
            capture_output=True, text=True, timeout=30)

    def _cleanup_body(self, root: str, now: int, max_mb: int = 100,
                      setup: str = "") -> str:
        cmd = sl.build_host_dir_cleanup_cmd(root, 0, max_mb, now)
        return setup + "\n" + cmd + "\n"


class TokenReconciliationTest(unittest.TestCase):
    """合法输入的加固前后 token 序列必须完全一致。"""

    def test_宿主机目录扫描命令_token一致(self):
        roots = ["/var/log/app", "/data/app logs"]
        new = sl.build_host_dir_scan_cmd(roots, 1700000000)
        old = "; ".join(
            f'r={shlex.quote(root)}; if [ -L "$r" ]; then echo "ERR|$r|目录是符号链接"; '
            f'elif [ ! -e "$r" ]; then echo "ERR|$r|目录不存在"; '
            f'else rp=$(realpath -e -- "$r" 2>/dev/null) || '
            f'{{ echo "ERR|$r|realpath 校验失败"; rp=""; }}; '
            f'if [ -n "$rp" ]; then echo "ROOT|$r|$rp|ok"; '
            f'find -P "$rp" -xdev -type f -printf \'FILE|%T@|%s|%p\\n\' 2>/dev/null; '
            f'else :; fi; fi' for root in roots
        ) + "; true"
        self.assertEqual(shlex.split(new), shlex.split(old))

    def test_容器日志扫描命令_token一致(self):
        path = "/var/lib/docker/containers/abc/abc-json.log"
        root = "/var/lib/docker"
        new = sl.build_container_log_scan_cmd(path, root)
        old = (
            f'lp=$(realpath -e -- {shlex.quote(path)} 2>/dev/null) || '
            f'{{ echo "ERR|logpath"; exit 0; }}; '
            f'case "$lp" in {shlex.quote(root.rstrip("/") + "/containers/")}*) ;; '
            f'*) echo "ERR|outside"; exit 0;; esac; '
            f'echo "PATH|$lp"; '
            f'echo "SIZE|$(stat -c \'%s\' -- "$lp" 2>/dev/null || echo 0)"; '
            f'echo "MTIME|$(stat -c \'%Y\' -- "$lp" 2>/dev/null || echo 0)"; '
            f'echo "FIRST|$(head -n 1 -- "$lp" 2>/dev/null | '
            f'sed -n \'s/.*"time":"\\([^"]*\\)".*/\\1/p\')"; '
            f'echo "LAST|$(tail -n 1 -- "$lp" 2>/dev/null | '
            f'sed -n \'s/.*"time":"\\([^"]*\\)".*/\\1/p\')"; true')
        self.assertEqual(shlex.split(new), shlex.split(old))

    def test_容器截断命令_token一致(self):
        path = "/var/lib/docker/containers/abc/abc-json.log"
        root = "/var/lib/docker"
        new = sl.build_container_truncate_cmd(path, root)
        old = (
            f'lp=$(realpath -e -- {shlex.quote(path)} 2>/dev/null) || '
            f'{{ echo "ERR|logpath"; exit 0; }}; '
            f'case "$lp" in {shlex.quote(root.rstrip("/") + "/containers/")}*) ;; '
            f'*) echo "ERR|outside"; exit 0;; esac; '
            f'truncate -s 0 -- "$lp" && echo "OK|$lp" || echo "ERR|$lp|truncate 失败"; '
            f'true')
        self.assertEqual(shlex.split(new), shlex.split(old))

    def test_journal扫描命令_token一致(self):
        units = ["hqb-auth", "orders_1@x.y"]
        new = sl.build_journal_scan_cmd(units)
        unit_echo = " ".join(
            f'echo "UNIT|{u}|$(systemctl is-active --quiet '
            f'{shlex.quote(u)} && echo active || echo inactive)";'
            for u in units)
        old = (
            f'echo "USAGE|$(journalctl --disk-usage 2>&1)"; '
            f'echo "BOOT|$(journalctl --list-boots --no-pager 2>/dev/null '
            f"| sed -n '2p' | awk '{{print $3\" \"$4}}')\"; "
            f'echo "NEW|$(journalctl -n 1 -o short-unix --no-pager 2>/dev/null '
            f'| head -n 1 | awk \'{{print $1}}\')"; '
            f'{unit_echo} true')
        self.assertEqual(shlex.split(new), shlex.split(old))

    def test_journal真空命令_token一致(self):
        new = sl.build_journal_vacuum_cmd(7, 128)
        old = ('journalctl --vacuum-time=7d --vacuum-size=128M --no-pager '
               '2>&1; echo "AFTER|$(journalctl --disk-usage 2>&1)"; true')
        self.assertEqual(shlex.split(new), shlex.split(old))


class JournalInjectionTest(_BashHarness):
    _PREAMBLE = """systemctl() { return 0; }
journalctl() {
  case "$*" in
    *--disk-usage*) echo 'Archived and active journals take up 1.0M in the file system.' ;;
    *--list-boots*) printf ' 0 abc Mon 2026-01-01 00:00:00 UTC\\n' ;;
    *) echo '1767225600 fake' ;;
  esac
}
"""

    def test_单元名中的命令替换与反引号均不执行(self):
        p1 = self.tmp / "pwn-dollar"
        p2 = self.tmp / "pwn-backtick"
        units = [
            "svc$(touch " + p1.as_posix() + ")",
            "svc`touch " + p2.as_posix() + "`",
        ]
        cmd = sl.build_journal_scan_cmd(units)
        res = self._run(self._PREAMBLE + cmd + "\n")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(p1.exists(), "命令替换执行了")
        self.assertFalse(p2.exists(), "反引号命令执行了")
        self.assertIn("UNIT|" + units[0] + "|active", res.stdout)
        self.assertIn("UNIT|" + units[1] + "|active", res.stdout)


class CommandCallSiteTest(_BashHarness):
    def test_双引号转义辅助函数把元字符变字面量(self):
        self.assertEqual(
            sl._dq_escape('a$b`c"d\\e'),
            'a\\$b\\`c\\"d\\\\e')

    def test_清理执行调用点下发加固命令(self):
        root = (self.tmp / "work").as_posix()
        calls = []

        def fake_exec(ssh_exec, host, port, cfg, cmd, timeout):
            calls.append(cmd)
            return ""

        target = {"id": "h1", "type": "host_dir", "path": root,
                  "status": "ok"}
        host_info = {"host": "192.0.2.1", "ssh_port": 22, "ssh_cfg": {},
                     "targets": [target]}
        scanned = {"ssh_ok": True, "targets": [target]}
        with mock.patch.object(sl, "_exec", side_effect=fake_exec):
            sl._execute_one_host(
                host_info, scanned,
                {"server_log_retention_days": 7,
                 "server_log_max_file_mb": 100},
                {"include_container": False}, None, 2000000000)
        self.assertEqual(len(calls), 1)
        self.assertIn("UNSAFE|", calls[0])
        self.assertIn("-path '*|*'", calls[0])

    def test_journal扫描调用点下发加固命令(self):
        probe = self.tmp / "pwn-callsite"
        unit = "svc$(touch " + probe.as_posix() + ")"
        calls = []

        def fake_exec(ssh_exec, host, port, cfg, cmd, timeout):
            calls.append(cmd)
            return ""

        host_info = {"host": "192.0.2.1", "ssh_port": 22, "ssh_cfg": {},
                     "targets": [{"id": "j1", "type": "journal",
                                  "units": [unit], "enabled": False}]}
        with mock.patch.object(sl, "_exec", side_effect=fake_exec):
            sl._scan_one_host(host_info, {}, {}, None, 2000000000)
        self.assertEqual(len(calls), 1)
        res = self._run(JournalInjectionTest._PREAMBLE + calls[0] + "\n")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(probe.exists(), "扫描调用点下发了未转义命令")
        self.assertIn("UNIT|" + unit + "|active", res.stdout)


class CleanupDestructiveShapeTest(_BashHarness):
    def test_换行文件名不能伪造清理目标(self):
        now = 2000000000
        setup = r"""rm -rf work victim.log
mkdir work
name=$'evil\n0|0|victim.log'
: > "work/$name"
printf x > work/old.log
touch -d @1700000000 work/old.log
echo keep > victim.log"""
        body = self._cleanup_body(str(self.tmp / "work").replace("\\", "/"),
                                  now, setup=setup)
        body += """
if [ -e victim.log ]; then echo VICTIM_PRESENT; else echo VICTIM_GONE; fi
if [ -e "work/$name" ]; then echo NEWLINE_PRESENT; else echo NEWLINE_ABSENT; fi
"""
        res = self._run(body)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("VICTIM_PRESENT", res.stdout)
        self.assertIn("NEWLINE_PRESENT", res.stdout)
        parsed = sl.parse_host_dir_cleanup(res.stdout)
        self.assertEqual(parsed["deleted_files"], 0)
        self.assertTrue(any("控制字符" in w for w in parsed["warnings"]))

    def test_竖线文件名被跳过且产生可见告警(self):
        now = 2000000000
        setup = r"""rm -rf work
mkdir work
: > 'work/a|b.log'"""
        body = self._cleanup_body(str(self.tmp / "work").replace("\\", "/"),
                                  now, setup=setup)
        body += """
if [ -e 'work/a|b.log' ]; then echo PIPE_PRESENT; else echo PIPE_ABSENT; fi
"""
        res = self._run(body)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("PIPE_PRESENT", res.stdout)
        parsed = sl.parse_host_dir_cleanup(res.stdout)
        self.assertEqual(parsed["deleted_files"], 0)
        self.assertTrue(any("竖线" in w for w in parsed["warnings"]))

    def test_前导短横线文件名按路径参数处理(self):
        now = 2000000000
        setup = r"""rm -rf work
mkdir work
printf x > 'work/-lead.log'"""
        body = self._cleanup_body(str(self.tmp / "work").replace("\\", "/"),
                                  now, max_mb=0, setup=setup)
        body += """
sz=$(stat -c '%s' -- 'work/-lead.log' 2>/dev/null || echo missing)
echo "DASH_SIZE|$sz"
"""
        res = self._run(body)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("DASH_SIZE|0", res.stdout)
        self.assertNotIn("DASH_SIZE|missing", res.stdout)
        self.assertNotIn("unknown predicate", res.stderr)

    def test_中文与空格文件名按路径参数处理(self):
        now = 2000000000
        setup = r"""rm -rf work
mkdir work
printf x > 'work/中文 文件.log'"""
        body = self._cleanup_body(str(self.tmp / "work").replace("\\", "/"),
                                  now, max_mb=0, setup=setup)
        body += """
sz=$(stat -c '%s' -- 'work/中文 文件.log' 2>/dev/null || echo missing)
echo "CN_SIZE|$sz"
"""
        res = self._run(body)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("CN_SIZE|0", res.stdout)
        self.assertNotIn("CN_SIZE|missing", res.stdout)

    def test_清理命令不含递归删除或eval(self):
        cmd = sl.build_host_dir_cleanup_cmd("/var/log/app", 7, 100, 1700000000)
        for forbidden in ("rm -r", "rmdir", "find -delete", "eval"):
            self.assertNotIn(forbidden, cmd)
        self.assertIn("rm -f --", cmd)
        self.assertIn("truncate -s 0 --", cmd)
        self.assertIn(sl._AWK_ALLOWED, cmd)


if __name__ == "__main__":
    unittest.main()
