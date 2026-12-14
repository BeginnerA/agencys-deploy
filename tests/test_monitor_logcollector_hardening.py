"""monitor/log_collector 只读远端命令加固用例

真实执行生成的远端脚本：写到仓库外临时目录的 .sh，再用 ``bash file.sh``
运行（内联 ``bash -c`` 会先吃掉一层反斜杠，结论不可靠）。脚本前置 fake
docker/journalctl/curl/timeout 函数，主机与远端全部为本地替身。
"""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import log_collector as lc
from webapp import monitor

BASH = shutil.which("bash") or shutil.which("bash.exe")

_PREAMBLE = """#!/bin/bash
docker() { printf '%s\\n' "docker $*" >> "$FAKE_LOG"; case "$1" in logs) echo '2026-01-01T00:00:00.000000000Z fake'; return 0;; esac; return 0; }
journalctl() { printf '%s\\n' "journalctl $*" >> "$FAKE_LOG"; echo '{"__REALTIME_TIMESTAMP":"1700000000000000","MESSAGE":"fake"}'; return 0; }
curl() { printf '%s\\n' "curl $*" >> "$FAKE_LOG"; return 1; }
timeout() { shift; "$@"; }
"""


class _BashHarness(unittest.TestCase):
    """把命令写成仓库外脚本并真实交给 bash 执行。"""

    def setUp(self):
        self.assertIsNotNone(BASH, "需要 bash 才能真实执行远端脚本")
        self.tmp = Path(tempfile.mkdtemp(prefix="monitor-log-hardening-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.probe = self.tmp / "pwned"
        self.fake_log = self.tmp / "fake.log"

    def _run(self, command):
        script = self.tmp / "remote.sh"
        script.write_text(_PREAMBLE + command + "\n", encoding="utf-8")
        env = dict(os.environ)
        env["FAKE_LOG"] = str(self.fake_log)
        return subprocess.run(
            [BASH, script.as_posix()], cwd=str(self.tmp), env=env,
            capture_output=True, text=True, timeout=30)

    def _hostile(self, prefix=""):
        """用于插入到既有单引号内的值：先闭合单引号再执行。"""
        return (prefix + "'; touch " + shlex.quote(self.probe.as_posix())
                + "; echo '")

    def _hostile_raw(self, prefix=""):
        """用于裸插（无外层引号）的值：直接以分号追加命令。"""
        return (prefix + "; touch " + shlex.quote(self.probe.as_posix())
                + "; echo done")

    def _assert_no_probe(self):
        self.assertFalse(self.probe.exists(), "恶意值产生了额外 shell 动作")


class MonitorHealthCommandTest(_BashHarness):
    def _health_cmd(self, checks):
        captured = {}

        def fake_ssh(host, port, ssh_cfg, cmd, timeout=10):
            captured["cmd"] = cmd
            return ""

        with mock.patch.object(monitor, "_ssh_exec", side_effect=fake_ssh):
            monitor._probe_health_via_ssh("10.0.0.9", 22, {}, checks)
        return captured["cmd"]

    def test_tcp_fallback_payload_is_single_quoted_token(self):
        cmd = self._health_cmd([("svcA", 9210, "")])
        tokens = shlex.split(cmd)
        # 加固前/后合法输入的 token 序列一致：-c 的脚本体始终是一个参数
        self.assertIn("exec 3<>/dev/tcp/127.0.0.1/9210", tokens)
        self.assertNotIn("exec", tokens)

        res = self._run(cmd)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("svcA|down|-1|0", res.stdout)
        self._assert_no_probe()

    def test_hostile_service_name_and_url_do_not_execute(self):
        name = self._hostile_raw("svc")
        url = self._hostile_raw("/health")
        cmd = self._health_cmd([(name, 9210, url)])
        self._run(cmd)
        self._assert_no_probe()

    def test_hostile_port_is_rejected_before_command(self):
        hp = "9210; touch " + shlex.quote(self.probe.as_posix())
        with mock.patch.object(monitor, "_ssh_exec") as ssh:
            with self.assertRaises(ValueError):
                monitor._probe_health_via_ssh(
                    "10.0.0.9", 22, {}, [("svc", hp, "")])
        ssh.assert_not_called()
        self._assert_no_probe()


def _old_docker_logs_cmd(container, last_ts, max_lines):
    """加固前的命令文本（仅用于 token 对账）。"""
    if last_ts:
        return (f"docker logs --since '{last_ts}' -t "
                f"{shlex.quote(container)} 2>&1 | tail -n {max_lines}")
    return (f"docker logs --since 5m -t "
            f"{shlex.quote(container)} 2>&1 | tail -n {max_lines}")


class DockerLogsCommandTest(_BashHarness):
    def test_legal_timestamp_tokens_unchanged(self):
        ts = "2026-12-14T10:30:45.123457+00:00"
        new = lc._build_docker_logs_cmd("hqb-auth", ts, 5000)
        old = _old_docker_logs_cmd("hqb-auth", ts, 5000)
        self.assertEqual(shlex.split(new), shlex.split(old))
        self.assertEqual(
            shlex.split(new),
            ["docker", "logs", "--since", ts, "-t", "hqb-auth",
             "2>&1", "|", "tail", "-n", "5000"])

    def test_legal_no_cursor_tokens_unchanged(self):
        new = lc._build_docker_logs_cmd("hqb-auth", "", 5000)
        old = _old_docker_logs_cmd("hqb-auth", "", 5000)
        self.assertEqual(shlex.split(new), shlex.split(old))
        self.assertEqual(
            shlex.split(new),
            ["docker", "logs", "--since", "5m", "-t", "hqb-auth",
             "2>&1", "|", "tail", "-n", "5000"])

    def test_hostile_timestamp_cannot_execute(self):
        ts = self._hostile("2026-01-01T00:00:00+00:00")
        new = lc._build_docker_logs_cmd("hqb-auth", ts, 50)
        old = _old_docker_logs_cmd("hqb-auth", ts, 50)
        new_tokens = shlex.split(new)
        old_tokens = shlex.split(old)
        # 加固后整个时间戳（含元字符）是单个参数；加固前会拆成额外命令词
        self.assertNotIn("touch", new_tokens)
        self.assertIn("touch", old_tokens)

        res = self._run(new)
        self.assertEqual(res.returncode, 0, res.stderr)
        self._assert_no_probe()

    def test_hostile_container_cannot_execute(self):
        container = self._hostile_raw("svc")
        cmd = lc._build_docker_logs_cmd(container, "", 50)
        res = self._run(cmd)
        self.assertEqual(res.returncode, 0, res.stderr)
        self._assert_no_probe()

    def test_non_numeric_max_lines_is_rejected(self):
        with self.assertRaises(ValueError):
            lc._build_docker_logs_cmd(
                "svc", "", "50; touch " + shlex.quote(self.probe.as_posix()))

    def test_collect_container_call_site_uses_hardened_command(self):
        calls = []

        def fake_ssh(host, port, ssh_cfg, cmd, timeout=10):
            calls.append(cmd)
            raise RuntimeError("captured")

        collector = lc.LogCollector(
            str(self.tmp / "db.sqlite"), str(self.tmp / "logs"),
            ssh_func=fake_ssh)
        ts = self._hostile("2026-01-01T00:00:00+00:00")
        with mock.patch.object(
                collector, "_load_scan_states",
                return_value={"svc": {"last_ts": ts}}):
            collector._collect_container("prod", 1, "127.0.0.1", {}, "svc", 22)
        self.assertEqual(len(calls), 1)
        self._run(calls[0])
        self._assert_no_probe()

    def test_collect_host_call_site_uses_hardened_command(self):
        calls = []

        def fake_ssh(host, port, ssh_cfg, cmd, timeout=10):
            calls.append(cmd)
            raise RuntimeError("captured")

        collector = lc.LogCollector(
            str(self.tmp / "db.sqlite"), str(self.tmp / "logs"),
            ssh_func=fake_ssh)
        host = "10.0.0.9"
        container = self._hostile_raw("svc")
        ts = self._hostile("2026-01-01T00:00:00+00:00")
        collector.monitor = mock.Mock()
        collector.monitor._server_containers = {
            host: {"containers": [container], "ts": time.time()}}
        with mock.patch.object(
                collector, "_load_scan_states",
                return_value={container: {"last_ts": ts}}):
            collector._collect_host({
                "host": host, "port": 22, "ssh_cfg": {},
                "envs": [("prod", 1)], "jar_units": {}})
        self.assertEqual(len(calls), 1)
        self._run(calls[0])
        self._assert_no_probe()


class JournalCommandTest(_BashHarness):
    def test_legal_since_tokens_unchanged(self):
        new = lc._build_journal_cmd("hqb-auth", "@123", 500)
        old = ("journalctl -u hqb-auth --since='@123' -o json "
               "--no-pager -n 500 2>/dev/null")
        self.assertEqual(shlex.split(new), shlex.split(old))
        self.assertEqual(
            shlex.split(new),
            ["journalctl", "-u", "hqb-auth", "--since=@123", "-o", "json",
             "--no-pager", "-n", "500", "2>/dev/null"])

    def test_hostile_since_cannot_execute(self):
        since = self._hostile_raw("@123")
        cmd = lc._build_journal_cmd("hqb-auth", since, 10)
        tokens = shlex.split(cmd)
        self.assertNotIn("touch", tokens)
        self.assertTrue(any(t.startswith("--since=") and "touch" in t
                            for t in tokens))
        res = self._run(cmd)
        self.assertEqual(res.returncode, 0, res.stderr)
        self._assert_no_probe()

    def test_hostile_unit_cannot_execute(self):
        unit = self._hostile_raw("evil-unit")
        cmd = lc._build_journal_cmd(unit, "@1", 1)
        res = self._run(cmd)
        self.assertEqual(res.returncode, 0, res.stderr)
        self._assert_no_probe()

    def test_collect_host_journal_call_site_uses_hardened_command(self):
        calls = []

        def fake_ssh(host, port, ssh_cfg, cmd, timeout=10):
            calls.append(cmd)
            raise RuntimeError("captured")

        collector = lc.LogCollector(
            str(self.tmp / "db.sqlite"), str(self.tmp / "logs"),
            ssh_func=fake_ssh)
        host = "10.0.0.9"
        unit = self._hostile_raw("evil-unit")
        collector.monitor = mock.Mock()
        collector.monitor._server_containers = {
            host: {"containers": [], "ts": time.time()}}
        with mock.patch.object(collector, "_load_scan_states",
                               return_value={}):
            collector._collect_host({
                "host": host, "port": 22, "ssh_cfg": {},
                "envs": [("prod", 1)],
                "jar_units": {unit: {"service": "svc"}}})
        self.assertEqual(len(calls), 1)
        self._run(calls[0])
        self._assert_no_probe()


if __name__ == "__main__":
    unittest.main()
