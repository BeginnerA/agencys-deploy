"""服务器服务日志清理 Web API 测试（临时库 + mock SSH，无真实网络）"""
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import db as dbm
from webapp import server_logs as sl
from webapp.app import create_app
from werkzeug.security import generate_password_hash


class FakeSSH:
    def __init__(self, now=None):
        self.calls = []
        self.now = int(now or time.time())

    def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
        self.calls.append(cmd)
        if "mktemp" in cmd:
            return ("ROOT|/data/logs|/data/logs|ok\n"
                    "ACT|delete|100|/data/logs/a.log\nDONE|1|0|100\n")
        if "journalctl --vacuum-time" in cmd:
            return "Vacuuming done, freed 1M of archived journals.\nAFTER|500M\n"
        if cmd.startswith("r=") and "find -P" in cmd:
            return ("ROOT|/data/logs|/data/logs|ok\n"
                    f"FILE|{self.now - 30 * 86400}|100|/data/logs/a.log\n"
                    f"FILE|{self.now}|10|/data/logs/b.log\n")
        if "docker ps -a --format" in cmd:
            return "abc|app|registry/app:1|app\n"
        if "docker inspect --format" in cmd:
            return ("DROOT|/var/lib/docker\n"
                    "abc|/app|registry/app:1|json-file|"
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


class TestServerLogRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.app = create_app(data_dir=Path(cls.tmp), config_dir=Path(cls.tmp))
        cls.db = cls.app.config["DB_PATH"]
        cls.client = cls.app.test_client()
        now = int(time.time())
        cls.project_id = dbm.create_record(cls.db, "projects", dict(
            name="平台", code="plat", created_at=now))
        cls.env_id = dbm.create_record(cls.db, "environments", dict(
            project_id=cls.project_id, name="prod", is_default=1,
            ssh=json.dumps({"user": "root", "password": "ssh-secret"}),
            monitor_enabled=1))
        cls.server_id = dbm.create_record(cls.db, "servers", dict(
            host="10.0.0.9", ssh_port=22, ssh_user="root",
            ssh_password="server-secret", enabled=1))
        dbm.bind_server(cls.db, cls.env_id, cls.server_id)
        cls.svc_id = dbm.create_record(cls.db, "services", dict(
            project_id=cls.project_id, name="app", image_name="registry/app",
            service_name="app", clear_log_dir="/data/logs",
            deploy_mode="container", runtime_config="{}", enabled=1))
        cls.jar_id = dbm.create_record(cls.db, "services", dict(
            project_id=cls.project_id, name="job", image_name="app-job",
            service_name="app-job", clear_log_dir="",
            deploy_mode="jar_service", runtime_config="{}", enabled=1))
        for name, role in (("admin1", "admin"), ("op1", "operator")):
            dbm.create_record(cls.db, "users", dict(
                username=name, password_hash=generate_password_hash("pw12345"),
                role=role, must_change_password=0, enabled=1, created_at=now))
        dbm.create_record(cls.db, "users", dict(
            username="first1", password_hash=generate_password_hash("pw12345"),
            role="admin", must_change_password=1, enabled=1, created_at=now))
        cls.admin_token = cls._login("admin1")
        cls.op_token = cls._login("op1")
        cls.first_token = cls._login("first1")

    @classmethod
    def _login(cls, name):
        resp = cls.client.post("/api/auth/login",
                               json={"username": name, "password": "pw12345"})
        return resp.get_json()["token"]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _h(self, token=None):
        return {"Authorization": f"Bearer {token or self.admin_token}"}

    def test_auth_and_role(self):
        resp = self.client.get(
            "/api/logs/server-cleanup/targets?project_id=1")
        self.assertEqual(resp.status_code, 401)
        body = resp.get_json()
        self.assertEqual(body["error"], "未登录或登录已过期")
        self.assertEqual(body["code"], "unauthorized")
        self.assertEqual(body["message"], "未登录或登录已过期")
        resp = self.client.get(
            f"/api/logs/server-cleanup/targets?project_id={self.project_id}",
            headers=self._h(self.op_token))
        self.assertEqual(resp.status_code, 403)
        body = resp.get_json()
        self.assertEqual(body["error"], "无权限")
        self.assertEqual(body["code"], "forbidden")
        self.assertEqual(body["message"], "无权限")
        resp = self.client.get("/api/projects", headers=self._h(self.first_token))
        self.assertEqual(resp.status_code, 403)
        body = resp.get_json()
        self.assertEqual(body["error"], "首次登录须修改密码")
        self.assertEqual(body["code"], "password_change_required")
        self.assertEqual(body["message"], "首次登录须修改密码")

    def test_targets(self):
        resp = self.client.get(
            f"/api/logs/server-cleanup/targets?project_id={self.project_id}",
            headers=self._h())
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["project"]["id"], self.project_id)
        self.assertEqual(len(data["environments"]), 1)
        svc = next(s for s in data["services"] if s["id"] == self.svc_id)
        self.assertTrue(svc["clear_log_dir_set"])
        self.assertTrue(svc["container_target"])
        job = next(s for s in data["services"] if s["id"] == self.jar_id)
        self.assertTrue(job["systemd_target"])
        self.assertEqual(self.client.get(
            "/api/logs/server-cleanup/targets", headers=self._h()).status_code,
            400)
        self.assertEqual(self.client.get(
            "/api/logs/server-cleanup/targets?project_id=999",
            headers=self._h()).status_code, 404)

    def test_settings_roundtrip_and_audit(self):
        resp = self.client.get("/api/logs/server-cleanup/settings",
                               headers=self._h())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["server_log_retention_days"], 7)
        resp = self.client.put("/api/logs/server-cleanup/settings",
                               json={"server_log_retention_days": 14},
                               headers=self._h())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["server_log_retention_days"], 14)
        bad = self.client.put("/api/logs/server-cleanup/settings",
                              json={"server_log_max_file_mb": 0},
                              headers=self._h())
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.get_json()["code"], "invalid_settings")
        internal = self.client.put(
            "/api/logs/server-cleanup/settings",
            json={"server_log_auto_last_date": "2099-01-01"},
            headers=self._h())
        self.assertEqual(internal.status_code, 400)
        self.assertEqual(internal.get_json()["code"], "invalid_settings")
        self.assertEqual(self.client.get(
            "/api/logs/server-cleanup/settings",
            headers=self._h()).get_json()["server_log_auto_last_date"], "")
        actions = [x["action"] for x in dbm.list_audit_logs(self.db, 20)]
        self.assertIn("update_server_log_settings", actions)

    def test_scan_malformed_lines_surface_and_block(self):
        """P2：裸行格式漂移要出现在 API 响应并阻止执行阶段真删"""
        class Malformed(FakeSSH):
            def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
                if cmd.startswith("r=") and "find -P" in cmd:
                    self.calls.append(cmd)
                    return ("ROOT|/data/logs|/data/logs|ok\n"
                            "garbage-without-prefix\n")
                return super().__call__(host, port, ssh_cfg, cmd, timeout)

        fake = Malformed()
        body = {"project_id": self.project_id, "env_id": self.env_id,
                "options": {"include_container": False,
                            "include_journal": False}}
        with mock.patch("webapp.server_logs._default_ssh_exec", fake):
            resp = self.client.post("/api/logs/server-cleanup/scan",
                                    json=body, headers=self._h())
            self.assertEqual(resp.status_code, 200)
            preview = resp.get_json()
            target = next(t for t in preview["hosts"][0]["targets"]
                          if t["type"] == "host_dir")
            self.assertTrue(target["warnings"])
            self.assertTrue(any("无法识别" in w
                                for w in target["warnings"]))
            self.assertEqual(target["status"], "error")
            resp = self.client.post(
                "/api/logs/server-cleanup/run",
                json=dict(body, plan_hash=preview["plan_hash"],
                          confirm=True, dry_run=False), headers=self._h())
        self.assertEqual(resp.status_code, 200)
        result = resp.get_json()
        run_target = next(t for t in result["hosts"][0]["targets"]
                          if t["type"] == "host_dir")
        self.assertEqual(run_target["status"], "error")
        self.assertFalse(any("rm -f" in c for c in fake.calls))
        self.assertFalse(any("truncate -s 0 --" in c for c in fake.calls))

    def _scan(self, payload=None):
        body = {"project_id": self.project_id, "env_id": self.env_id,
                "options": {"include_container": True,
                            "include_journal": False}}
        body.update(payload or {})
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
            return self.client.post("/api/logs/server-cleanup/scan",
                                    json=body, headers=self._h())

    def test_scan_preview(self):
        resp = self._scan()
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["dry_run"])
        self.assertTrue(data["plan_hash"].startswith("sha256:"))
        self.assertEqual(data["summary"]["targets"], 2)
        actions = [x["action"] for x in dbm.list_audit_logs(self.db, 50)]
        self.assertIn("server_log_scan", actions)
        detail = next(x["detail"] for x in dbm.list_audit_logs(self.db, 50)
                      if x["action"] == "server_log_scan")
        self.assertNotIn("ssh-secret", detail)
        self.assertNotIn("server-secret", detail)

    def test_scan_scope_errors(self):
        resp = self._scan({"project_id": 999})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["code"], "not_found")
        resp = self._scan({"env_id": 999})
        self.assertEqual(resp.status_code, 404)
        body = {"project_id": self.project_id}
        resp = self.client.post("/api/logs/server-cleanup/scan", json=body,
                                headers=self._h())
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "scope_required")
        self.assertIn("message", resp.get_json())

    def test_run_dry_run_default(self):
        resp = self._scan()
        preview = resp.get_json()
        body = {"project_id": self.project_id, "env_id": self.env_id,
                "options": {"include_container": True,
                            "include_journal": False},
                "plan_hash": preview["plan_hash"]}
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
            resp = self.client.post("/api/logs/server-cleanup/run", json=body,
                                    headers=self._h())
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["dry_run"])

    def test_run_requires_confirm_and_hash(self):
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
            resp = self.client.post(
                "/api/logs/server-cleanup/run",
                json={"project_id": self.project_id, "env_id": self.env_id,
                      "dry_run": False, "confirm": True}, headers=self._h())
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "plan_hash_required")
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
            resp = self.client.post(
                "/api/logs/server-cleanup/run",
                json={"project_id": self.project_id, "env_id": self.env_id,
                      "dry_run": False, "plan_hash": "sha256:x"},
                headers=self._h())
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "confirm_required")

    def test_run_executes(self):
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
            preview = self._scan().get_json()
            resp = self.client.post(
                "/api/logs/server-cleanup/run",
                json={"project_id": self.project_id, "env_id": self.env_id,
                      "options": {"include_container": True,
                                  "include_journal": False},
                      "plan_hash": preview["plan_hash"], "confirm": True,
                      "dry_run": False}, headers=self._h())
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["dry_run"])
        self.assertGreaterEqual(data["summary"]["deleted_files"], 1)
        actions = [x["action"] for x in dbm.list_audit_logs(self.db, 20)]
        self.assertIn("server_log_cleanup", actions)

    def test_plan_changed(self):
        preview = self._scan().get_json()
        dbm.create_record(self.db, "services", dict(
            project_id=self.project_id, name="app2", image_name="app2",
            service_name="app2", clear_log_dir="/data/logs2",
            deploy_mode="container", runtime_config="{}", enabled=1))
        try:
            with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
                resp = self.client.post(
                    "/api/logs/server-cleanup/run",
                    json={"project_id": self.project_id, "env_id": self.env_id,
                          "options": {"include_container": True,
                                      "include_journal": False},
                          "plan_hash": preview["plan_hash"], "confirm": True,
                          "dry_run": False}, headers=self._h())
            self.assertEqual(resp.status_code, 409)
            self.assertEqual(resp.get_json()["code"], "plan_changed")
        finally:
            conn = dbm.get_conn(self.db)
            try:
                conn.execute("DELETE FROM services WHERE name='app2'")
                conn.commit()
            finally:
                conn.close()

    def test_host_busy(self):
        lock = sl._lock_for("10.0.0.9", 22)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            resp = self._scan()
        finally:
            lock.release()
        self.assertEqual(resp.status_code, 409)
        body = resp.get_json()
        self.assertEqual(body["code"], "host_busy")
        self.assertIn("10.0.0.9", body["hosts"])

    def test_journal_confirmation_via_api(self):
        options = {"include_container": False, "include_journal": True}
        with mock.patch("webapp.server_logs._default_ssh_exec", FakeSSH()):
            preview = self.client.post(
                "/api/logs/server-cleanup/scan",
                json={"project_id": self.project_id, "env_id": self.env_id,
                      "options": options}, headers=self._h()).get_json()
            resp = self.client.post(
                "/api/logs/server-cleanup/run",
                json={"project_id": self.project_id, "env_id": self.env_id,
                      "options": options, "plan_hash": preview["plan_hash"],
                      "confirm": True, "dry_run": False}, headers=self._h())
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"],
                         "journal_confirmation_required")


if __name__ == "__main__":
    unittest.main()