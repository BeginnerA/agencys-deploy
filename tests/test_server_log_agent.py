"""Agent manage_server_logs 工具测试（全部委托服务层，mock SSH）"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import db as dbm


class FakeSSH:
    def __init__(self):
        self.now = int(time.time())

    def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
        if "mktemp" in cmd:
            return ("ROOT|/data/logs|/data/logs|ok\n"
                    "ACT|delete|100|/data/logs/a.log\nDONE|1|0|100\n")
        if cmd.startswith("r=") and "find -P" in cmd:
            return ("ROOT|/data/logs|/data/logs|ok\n"
                    f"FILE|{self.now - 30 * 86400}|100|/data/logs/a.log\n"
                    f"FILE|{self.now}|10|/data/logs/b.log\n")
        if "docker ps -a --format" in cmd:
            return "abc|app-api|registry/app-api:1|app-api\n"
        if "docker inspect --format" in cmd:
            return ("DROOT|/var/lib/docker\n"
                    "abc|/app-api|registry/app-api:1|json-file|"
                    "/var/lib/docker/containers/abc/abc-json.log|2026-01-01T00:00:00Z\n")
        if "head -n 1" in cmd and "stat -c" in cmd:
            return ("PATH|/var/lib/docker/containers/abc/abc-json.log\n"
                    "SIZE|200\nMTIME|1800000000\nFIRST|2026-01-01T00:00:00Z\n"
                    "LAST|2026-01-02T00:00:00Z\n")
        if "truncate -s 0 --" in cmd:
            return "OK|/var/lib/docker/containers/abc/abc-json.log\n"
        if "journalctl --disk-usage" in cmd:
            return ("USAGE|Archived journals take up 1.0G.\n"
                    "BOOT|2026-01-01 00:00:00\nNEW|1800000100\n")
        return ""


class AgentToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "test.db")
        dbm.init_db(self.db)
        self.project_id = dbm.create_record(self.db, "projects", dict(
            name="平台", code="plat", created_at=int(time.time())))
        self.env_id = dbm.create_record(self.db, "environments", dict(
            project_id=self.project_id, name="prod", is_default=1,
            ssh='{"user":"root"}', monitor_enabled=1))
        self.server_id = dbm.create_record(self.db, "servers", dict(
            host="10.0.0.8", ssh_port=22, ssh_user="root", enabled=1))
        dbm.bind_server(self.db, self.env_id, self.server_id)
        self.svc_id = dbm.create_record(self.db, "services", dict(
            project_id=self.project_id, name="app-api", image_name="app-api",
            service_name="app-api", clear_log_dir="/data/logs",
            deploy_mode="container", runtime_config="{}", enabled=1))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ctx(self, role="admin"):
        return type("Ctx", (), {"db_path": self.db, "user_id": 1,
                                "username": "tester", "role": role})()

    def _call(self, args, role="admin"):
        from agent import tools as tools_mod
        return json.loads(tools_mod.execute_tool(role, "manage_server_logs",
                                                 args, self._ctx(role)))

    def _scope_args(self):
        return {"project": "plat", "env": "prod", "service": "app-api",
                "server": "10.0.0.8"}

    def test_tool_registered(self):
        from agent import tools as tools_mod
        self.assertIn("manage_server_logs", tools_mod.TOOLS)
        self.assertEqual(tools_mod.TOOLS["manage_server_logs"]["permission"],
                         "write")

    def test_operator_denied(self):
        out = self._call({"action": "scan", **self._scope_args()},
                         role="operator")
        self.assertIn("仅 admin", out["error"])

    def test_scan_uses_service_layer_and_audits(self):
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()), \
                mock.patch("webapp.monitor._ssh_exec",
                           side_effect=AssertionError("不得直连 SSH")):
            out = self._call({"action": "scan", "include_container": True,
                              "include_journal": False, **self._scope_args()})
        self.assertTrue(out["dry_run"])
        self.assertTrue(out["plan_hash"].startswith("sha256:"))
        logs = dbm.list_audit_logs(self.db, 10)
        entry = next(x for x in logs if x["action"] == "agent_server_log_scan")
        self.assertIn('"via": "agent"', entry["detail"])

    def test_cleanup_requires_hash_and_confirm(self):
        out = self._call({"action": "cleanup", **self._scope_args()})
        self.assertIn("plan_hash", out["error"])
        out = self._call({"action": "cleanup", "plan_hash": "sha256:x",
                          **self._scope_args()})
        self.assertIn("confirm", out["error"])

    def test_cleanup_scan_hash_alias(self):
        """R2：scan_hash 保留为兼容别名"""
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
            preview = self._call({"action": "scan", **self._scope_args()})
            out = self._call({"action": "cleanup",
                              "scan_hash": preview["plan_hash"],
                              "confirm": True,
                              "include_container": True,
                              "include_journal": False,
                              **self._scope_args()})
        self.assertFalse(out["dry_run"])

    def test_cleanup_executes(self):
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
            preview = self._call({"action": "scan", **self._scope_args()})
            out = self._call({"action": "cleanup",
                              "plan_hash": preview["plan_hash"],
                              "confirm": True,
                              "include_container": True,
                              "include_journal": False,
                              **self._scope_args()})
        self.assertFalse(out["dry_run"])
        self.assertGreaterEqual(out["summary"]["deleted_files"], 1)
        logs = dbm.list_audit_logs(self.db, 20)
        self.assertTrue(any(x["action"] == "agent_server_log_cleanup"
                            for x in logs))

    def test_settings_read_write_and_range(self):
        cur = self._call({"action": "settings"})
        self.assertEqual(cur["settings"]["server_log_retention_days"], 7)
        up = self._call({"action": "settings",
                         "server_log_retention_days": 14,
                         "server_log_auto_enabled": True})
        self.assertEqual(up["updated"]["server_log_retention_days"], 14)
        self.assertEqual(up["settings"]["server_log_retention_days"], 14)
        bad = self._call({"action": "settings",
                          "server_log_retention_days": 400})
        self.assertIn("1~365", bad["error"])
        logs = dbm.list_audit_logs(self.db, 5)
        self.assertTrue(any(x["action"] == "agent_update_server_log_settings"
                            for x in logs))

    def test_internal_setting_rejected(self):
        """P2-2：内部日期字段 Agent 也不能写"""
        out = self._call({"action": "settings",
                          "server_log_auto_last_date": "2099-01-01"})
        self.assertIn("内部字段", out["error"])

    def test_scope_requires_dimension(self):
        out = self._call({"action": "scan", "project": "plat"})
        self.assertIn("至少提供", out["error"])


if __name__ == "__main__":
    unittest.main()