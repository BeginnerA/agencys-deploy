"""服务器日志清理的主机锁必须跨进程生效，且进程被杀后自动释放"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import db as dbm
from webapp import server_logs as sl

ROOT = Path(__file__).resolve().parent.parent

HOLDER = r'''
import sys, time
from pathlib import Path

repo, db_path, project_id, env_id, plan, marker = sys.argv[1:7]
sys.path.insert(0, repo)
from webapp import server_logs as sl

NOW = int(time.time())
SCAN = (
    "ROOT|/data/logs|/data/logs|ok\n"
    f"FILE|{NOW - 10 * 86400}|1000|/data/logs/old.log\n"
    f"FILE|{NOW}|10|/data/logs/app.log\n"
)

class SlowSSH:
    def __init__(self):
        self.started = False

    def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
        if not self.started:
            self.started = True
            Path(marker).write_text("held", encoding="utf-8")
            time.sleep(30)
        return SCAN

sl.cleanup(db_path, {"project_id": int(project_id),
                     "env_id": int(env_id)}, plan,
           options={"include_container": False, "include_journal": False},
           confirm=True, ssh_exec=SlowSSH())
'''


class FakeSSH:
    def __init__(self):
        self.calls = []
        self.now = int(time.time())

    def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
        self.calls.append(cmd)
        if "mktemp" in cmd and "truncate -s 0 --" in cmd:
            return ("ROOT|/data/logs|/data/logs|ok\n"
                    "ACT|delete|1000|/data/logs/old.log\nDONE|1|0|1000\n")
        if cmd.startswith("r=") and "find -P" in cmd:
            return ("ROOT|/data/logs|/data/logs|ok\n"
                    f"FILE|{self.now - 10 * 86400}|1000|/data/logs/old.log\n"
                    f"FILE|{self.now}|10|/data/logs/app.log\n")
        return ""


class HostLockProcessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = os.path.join(self.tmp, "test.db")
        dbm.init_db(self.db)
        now = int(time.time())
        project_id = dbm.create_record(self.db, "projects", dict(
            name="平台", code="plat", created_at=now))
        env_id = dbm.create_record(self.db, "environments", dict(
            project_id=project_id, name="prod", is_default=1,
            ssh='{"user":"root"}', monitor_enabled=1))
        server_id = dbm.create_record(self.db, "servers", dict(
            host="10.0.0.9", ssh_port=22, ssh_user="root", enabled=1))
        dbm.bind_server(self.db, env_id, server_id)
        dbm.create_record(self.db, "services", dict(
            project_id=project_id, name="app", image_name="app",
            service_name="app", clear_log_dir="/data/logs",
            deploy_mode="container", runtime_config="{}", enabled=1))
        self.project_id = project_id
        self.env_id = env_id
        self.scope = {"project_id": project_id, "env_id": env_id}
        self.opts = {"include_container": False, "include_journal": False}
        self.lock_base = os.path.join(self.tmp, "locks-data")

    def test_other_process_is_busy_and_kill_releases_lock(self):
        fake = FakeSSH()
        preview = sl.scan(self.db, self.scope, self.opts, ssh_exec=fake)
        script = os.path.join(self.tmp, "holder.py")
        with open(script, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(HOLDER)
        marker = os.path.join(self.tmp, "holder.marker")
        env = dict(os.environ)
        env["PLATFORM_DATA_DIR"] = self.lock_base
        with mock.patch.dict(os.environ,
                             {"PLATFORM_DATA_DIR": self.lock_base}):
            proc = subprocess.Popen(
                [sys.executable, script, str(ROOT), self.db,
                 str(self.project_id), str(self.env_id),
                 preview["plan_hash"], marker],
                cwd=self.tmp, env=env)
            self.addCleanup(self._kill, proc)
            deadline = time.time() + 20
            while not os.path.exists(marker) and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(marker), "holder 未拿到主机锁")
            lock_dir = Path(self.lock_base) / "locks"
            self.assertTrue(list(lock_dir.glob("*.lock")))
            self.assertNotIn(str(ROOT / "data" / "locks"),
                             str(list(lock_dir.glob("*.lock"))[0]))
            with self.assertRaises(sl.HostBusy) as ctx:
                sl.cleanup(self.db, self.scope, preview["plan_hash"],
                           options=self.opts, confirm=True,
                           ssh_exec=FakeSSH())
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "host_busy")
            proc.kill()
            proc.wait(timeout=10)
            deadline = time.time() + 5
            while True:
                try:
                    result = sl.cleanup(
                        self.db, self.scope, preview["plan_hash"],
                        options=self.opts, confirm=True, ssh_exec=FakeSSH())
                    break
                except sl.HostBusy:
                    if time.time() >= deadline:
                        raise
                    time.sleep(0.05)
        self.assertFalse(result["dry_run"])
        self.assertEqual(result["summary"]["deleted_files"], 1)

    @staticmethod
    def _kill(proc):
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


if __name__ == "__main__":
    unittest.main()
