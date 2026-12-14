"""LogCollector 每日服务器日志清理接线测试（失败隔离）"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import db as dbm
from webapp.log_collector import LogCollector


class DailyHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "test.db")
        dbm.init_db(self.db)
        self.collector = LogCollector(self.db, self.tmp, interval=1,
                                      ssh_func=lambda *a, **k: "")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_calls_run_daily(self):
        with mock.patch("webapp.server_logs.run_daily",
                        return_value={"ran": True}) as rd:
            self.collector._server_log_cleanup()
        rd.assert_called_once_with(self.db, self.collector.ssh_func)

    def test_exception_does_not_raise(self):
        with mock.patch("webapp.server_logs.run_daily",
                        side_effect=RuntimeError("boom")):
            self.collector._server_log_cleanup()  # 不得抛出

    def test_run_daily_exception_does_not_break_hour_block(self):
        calls = []
        def collect():
            calls.append("collect")
            self.collector._stop.set()  # 单轮后退出
        self.collector._collect_round = collect
        self.collector._archive_and_cleanup = lambda: calls.append("archive")
        self.collector._fts_maintenance = lambda: calls.append("fts")
        self.collector._db_housekeeping = lambda: calls.append("db")
        self.collector._server_log_cleanup = lambda: calls.append("server_log")
        self.collector._run_loop()
        self.assertEqual(calls[0], "collect")
        self.assertIn("server_log", calls)

    def test_disabled_switch_skips_ssh(self):
        ssh_calls = []

        def ssh(*a, **k):
            ssh_calls.append(a)
            return ""

        collector = LogCollector(self.db, self.tmp, interval=1, ssh_func=ssh)
        collector._server_log_cleanup()
        self.assertEqual(ssh_calls, [])  # 默认 auto_enabled=False


if __name__ == "__main__":
    unittest.main()