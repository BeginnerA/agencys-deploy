"""服务器服务日志清理服务层单元测试（纯函数 + 编排，全部 mock SSH）"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from webapp import db as dbm  # noqa: E402
from webapp import server_logs as sl  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "test.db")
        dbm.init_db(self.db)
        self.project_id = dbm.create_record(self.db, "projects", dict(
            name="平台", code="plat", created_at=int(time.time())))
        self.env_id = dbm.create_record(self.db, "environments", dict(
            project_id=self.project_id, name="prod", is_default=1,
            ssh='{"user":"root","password":"secret"}', monitor_enabled=1))
        self.server_id = dbm.create_record(self.db, "servers", dict(
            host="10.0.0.8", ssh_port=22, ssh_user="root",
            ssh_password="pw", enabled=1))
        dbm.bind_server(self.db, self.env_id, self.server_id)
        self.container_svc = dbm.create_record(self.db, "services", dict(
            project_id=self.project_id, name="app-api",
            image_name="registry/app-api", service_name="app-api",
            clear_log_dir="/data/docker/app-api/logs",
            deploy_mode="container", runtime_config="{}", enabled=1))
        self.jar_svc = dbm.create_record(self.db, "services", dict(
            project_id=self.project_id, name="app-job",
            image_name="app-job", service_name="app-job",
            clear_log_dir="/data/docker/app-api/logs",
            deploy_mode="jar_service", runtime_config="{}", enabled=1))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _shared_other_project(self, with_task=True):
        """另一个项目绑定同一主机、共用同一 clear_log_dir 的服务"""
        proj = dbm.create_record(self.db, "projects", dict(
            name="其他", code="other", created_at=int(time.time())))
        env = dbm.create_record(self.db, "environments", dict(
            project_id=proj, name="other-prod", is_default=1,
            ssh='{"user":"root"}', monitor_enabled=1))
        dbm.bind_server(self.db, env, self.server_id)
        svc = dbm.create_record(self.db, "services", dict(
            project_id=proj, name="shared-b", image_name="shared-b",
            service_name="shared-b",
            clear_log_dir="/data/docker/app-api/logs",
            deploy_mode="jar_service", runtime_config="{}", enabled=1))
        if with_task:
            dbm.create_task(self.db, proj, "service", svc, "shared-b",
                            "other-prod", "1.0.1", "1.0.0", 1)
        return proj, env, svc

    def _shared_other_container(self, with_task=True,
                                clear_log_dir="/data/docker/app-api/logs"):
        """另一个项目的容器服务：不产生 journal 目标，可选共用目录"""
        proj = dbm.create_record(self.db, "projects", dict(
            name="容器项目", code="other-c", created_at=int(time.time())))
        env = dbm.create_record(self.db, "environments", dict(
            project_id=proj, name="other-c-prod", is_default=1,
            ssh='{"user":"root"}', monitor_enabled=1))
        dbm.bind_server(self.db, env, self.server_id)
        svc = dbm.create_record(self.db, "services", dict(
            project_id=proj, name="shared-c", image_name="shared-c",
            service_name="shared-c", clear_log_dir=clear_log_dir,
            deploy_mode="container", runtime_config="{}", enabled=1))
        if with_task:
            dbm.create_task(self.db, proj, "service", svc, "shared-c",
                            "other-c-prod", "1.0.1", "1.0.0", 1)
        return proj, env, svc


class SettingsTests(Base):
    def test_defaults(self):
        s = sl.load_settings(self.db)
        self.assertEqual(s["server_log_retention_days"], 7)
        self.assertEqual(s["server_log_max_file_mb"], 100)
        self.assertIs(s["server_log_include_container"], True)
        self.assertIs(s["server_log_include_journal"], False)
        self.assertIs(s["server_log_auto_enabled"], False)

    def test_save_and_load(self):
        out = sl.save_settings(self.db, {"server_log_retention_days": 14,
                                         "server_log_auto_enabled": True})
        self.assertEqual(out["server_log_retention_days"], 14)
        self.assertIs(out["server_log_auto_enabled"], True)
        self.assertEqual(sl.load_settings(self.db)["server_log_retention_days"], 14)

    def test_boolean_rejects_integer(self):
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.save_settings(self.db, {"server_log_include_journal": 1})
        self.assertEqual(ctx.exception.code, "invalid_settings")

    def test_range(self):
        for bad in (0, 366):
            with self.assertRaises(sl.ServerLogError):
                sl.save_settings(self.db, {"server_log_retention_days": bad})
        with self.assertRaises(sl.ServerLogError):
            sl.save_settings(self.db, {"server_log_max_file_mb": 0})

    def test_journal_requires_condition(self):
        with self.assertRaises(sl.ServerLogError):
            sl.save_settings(self.db, {"server_log_include_journal": True,
                                       "server_log_journal_max_age_days": 0,
                                       "server_log_journal_max_size_mb": 0})

    def test_internal_last_date_not_writable(self):
        """P2-2：内部日期仅系统可写，避免误写导致当日自动清理被跳过"""
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.save_settings(self.db, {"server_log_auto_last_date": "2099-01-01"})
        self.assertEqual(ctx.exception.code, "invalid_settings")
        sl._write_setting(self.db, "server_log_auto_last_date", "2020-01-01")
        self.assertEqual(sl.load_settings(self.db)["server_log_auto_last_date"],
                         "2020-01-01")

    def test_damaged_value_falls_back(self):
        conn = dbm.get_conn(self.db)
        try:
            conn.execute("INSERT INTO platform_settings (key,value,updated_at) "
                         "VALUES ('server_log_retention_days','not-json',0)")
            conn.execute("INSERT INTO platform_settings (key,value,updated_at) "
                         "VALUES ('server_log_include_journal','1',0)")
            conn.commit()
        finally:
            conn.close()
        s = sl.load_settings(self.db)
        self.assertEqual(s["server_log_retention_days"], 7)
        self.assertIs(s["server_log_include_journal"], False)


class PathAndNameTests(unittest.TestCase):
    def test_validate_root(self):
        self.assertEqual(sl.validate_log_root("/data/app/logs"), "/data/app/logs")
        self.assertEqual(sl.validate_log_root("/var/log/app/"), "/var/log/app")
        for bad in ("/", "relative/path", "/data/../etc", "/data",
                    "/data/app\x00log", "/data/app|log", ""):
            with self.assertRaises(sl.ServerLogError):
                sl.validate_log_root(bad)

    def test_suffix_whitelist(self):
        allowed = ["app.log", "app.log.1", "app.log.gz", "app.log.12.gz",
                   "app.log.2026-01-01", "app.log.2026-01-01.gz",
                   "app.out", "app.out.1", "app.out.gz"]
        denied = ["app.txt", "app.log.bak", "app.gz", ".log", "app",
                  "app.log.1.bak", "app.log.2026-1-1"]
        for name in allowed:
            self.assertTrue(sl.is_allowed_log_name(name), name)
        for name in denied:
            self.assertFalse(sl.is_allowed_log_name(name), name)


class ClassifyTests(unittest.TestCase):
    def test_actions(self):
        now = 1_800_000_000
        cutoff = now - 7 * 86400
        max_bytes = 100
        active = now - 300
        newest = "/d/new.log"
        cases = [
            ({"path": "/d/new.log", "mtime": now - 10000, "size": 500},
             "truncate"),
            ({"path": "/d/active.log", "mtime": active, "size": 50}, "keep"),
            ({"path": "/d/old.log", "mtime": cutoff - 1, "size": 50}, "delete"),
            ({"path": "/d/old-big.log", "mtime": cutoff + 1, "size": 101}, "delete"),
            ({"path": "/d/keep.log", "mtime": cutoff + 1, "size": 10}, "keep"),
            ({"path": "/d/a.txt", "mtime": cutoff - 1, "size": 10}, "skip"),
            ({"path": "/d/link.log", "mtime": cutoff - 1, "size": 10,
              "regular": False}, "skip"),
        ]
        for entry, action in cases:
            out = sl.classify_host_dir_entry(
                entry, cutoff_ts=cutoff, max_bytes=max_bytes,
                newest_path=newest, active_since=active)
            self.assertEqual(out["action"], action, entry)
        out = sl.classify_host_dir_entry(
            {"path": "/d/old.log", "mtime": cutoff - 1, "size": 50},
            cutoff_ts=cutoff, max_bytes=max_bytes, newest_path=newest,
            active_since=active)
        self.assertEqual(out["reclaimable"], 50)


class CommandTests(unittest.TestCase):
    def test_host_dir_scan_cmd_safe(self):
        cmd = sl.build_host_dir_scan_cmd(["/data/app/logs", "/var/log/x"], 1)
        self.assertIn("realpath -e", cmd)
        self.assertIn("find -P", cmd)
        self.assertIn("-xdev", cmd)
        self.assertIn("-type f", cmd)
        self.assertNotIn("-delete", cmd)
        self.assertNotIn("rm -rf", cmd)
        self.assertNotIn("rmdir", cmd)
        # G1：扫描输出必须带 FILE| 前缀，否则解析器丢弃全部文件 → 预览恒为空
        self.assertIn("'FILE|%T@|%s|%p\\n'", cmd)

    @unittest.skipUnless(shutil.which("bash"), "需要 bash 才能真实执行扫描命令")
    def test_scan_cmd_real_bash_and_parse(self):
        """G1：真跑扫描命令→解析，文件列表必须与磁盘逐项一致"""
        bash = shutil.which("bash")
        probe = subprocess.run(
            [bash, "-c", "command -v find && command -v realpath"],
            capture_output=True, text=True)
        if probe.returncode != 0:
            self.skipTest("缺少 find/realpath")
        now = int(time.time())
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        path = os.path.join(root, "app.log")
        with open(path, "wb") as fh:
            fh.write(b"x" * 123)
        os.utime(path, (now - 100, now - 100))
        posix = subprocess.run(
            [bash, "-c", 'cd "$1" && pwd -P', "sh", root],
            capture_output=True, text=True, check=True).stdout.strip()
        cmd = sl.build_host_dir_scan_cmd([posix], now)
        proc = subprocess.run([bash, "-c", cmd], capture_output=True,
                              text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        file_lines = [ln for ln in proc.stdout.splitlines()
                      if ln.startswith("FILE|")]
        self.assertEqual(len(file_lines), 1, proc.stdout)
        parsed = sl.parse_host_dir_scan(proc.stdout)
        self.assertEqual(len(parsed["files"]), 1, parsed)
        self.assertFalse(parsed["warnings"], parsed["warnings"])
        entry = parsed["files"][0]
        self.assertEqual(entry["path"], posix + "/app.log")
        self.assertEqual(entry["size"], 123)
        self.assertLessEqual(abs(entry["mtime"] - (now - 100)), 2)

    def test_cleanup_cmd_safe(self):
        cmd = sl.build_host_dir_cleanup_cmd("/data/app/logs", 7, 100, 1)
        self.assertIn("rm -f --", cmd)
        self.assertIn("truncate -s 0 --", cmd)
        for bad in ("-delete", "rm -r", "rmdir"):
            self.assertNotIn(bad, cmd)
        self.assertIn("realpath -e", cmd)

    def test_cleanup_cmd_protects_newest_by_identity(self):
        """回归：远端 awk 必须先求最新文件，再按 newest 身份保护（不只靠活跃窗口）"""
        cmd = sl.build_host_dir_cleanup_cmd("/data/app/logs", 7, 100, 1)
        # 两遍读同一份 find 结果：第一遍求最新，第二遍分类
        self.assertIn("FNR==NR", cmd)
        self.assertIn('"$TMPL" "$TMPL"', cmd)
        # 最新文件用 mtime 最大值判定，并列取先遇到的一条（与本地 max 一致）
        self.assertIn('newest=p; newest_m=m', cmd)
        self.assertIn("m>newest_m", cmd)
        # 受保护判定同时包含身份与活跃窗口，且先于 delete 分支
        self.assertIn("p==newest || m>=active", cmd)
        self.assertLess(cmd.index("p==newest || m>=active"),
                        cmd.index('"ACT|delete|"'))
        # 受保护且超阈值时输出 truncate，而非 delete
        self.assertIn('if (s>maxb) print "ACT|truncate|" s "|" p;', cmd)
        # 路径不得进入 awk 程序文本（只经 TMPL 文件传递）
        awk_text = cmd[cmd.index("awk "):cmd.index("' \"$TMPL\"")]
        self.assertNotIn("/data/app/logs", awk_text)

    def test_cleanup_cmd_posix_suffix_and_hidden_guard(self):
        """回归：awk 白名单必须用 [.] 而非 \\\\.（gnu awk 下后者永不命中）"""
        cmd = sl.build_host_dir_cleanup_cmd("/data/app/logs", 7, 100, 1)
        self.assertIn("[.](log|out)", cmd)
        self.assertNotIn("\\\\.", cmd)  # 命令文本中不得出现反斜杠转义点
        self.assertIn("b !~ /^[.]/", cmd)  # 与本地白名单一致地排除隐藏文件
        # 求最新与分类两遍都必须使用同一白名单/隐藏文件守卫
        self.assertEqual(cmd.count("b !~ /^[.]/"), 2)

    @unittest.skipUnless(shutil.which("bash"), "需要 bash 才能真实执行生成脚本")
    def test_cleanup_cmd_real_bash_semantics(self):
        """有 bash 时真实执行：newest/active 只截断，超期删除，隐藏文件不动"""
        bash = shutil.which("bash")
        probe = subprocess.run(
            [bash, "-c", "command -v find && command -v awk && "
                         "command -v realpath && command -v truncate && "
                         "command -v mktemp"],
            capture_output=True, text=True)
        if probe.returncode != 0:
            self.skipTest("缺少 find/awk/realpath/truncate/mktemp")
        now = int(time.time())
        big = 1536 * 1024
        small = 100

        def make_root(files):
            root = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, root, True)
            for name, (mtime, size) in files.items():
                path = os.path.join(root, name)
                with open(path, "wb") as fh:
                    fh.write(b"x" * size)
                os.utime(path, (mtime, mtime))
            posix = subprocess.run(
                [bash, "-c", 'cd "$1" && pwd -P', "sh", root],
                capture_output=True, text=True, check=True).stdout.strip()
            return root, posix

        def run(win_root, posix_root):
            cmd = sl.build_host_dir_cleanup_cmd(posix_root, 7, 1, now)
            proc = subprocess.run([bash, "-c", cmd], capture_output=True,
                                  text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            done = [ln for ln in proc.stdout.splitlines()
                    if ln.startswith("DONE|")]
            self.assertEqual(len(done), 1, proc.stdout)
            return proc, tuple(int(x) for x in done[0].split("|")[1:4])

        # A：超期的最新文件只截断（身份保护），更旧的小文件删除
        root_a, posix_a = make_root({
            "newest_old.log": (now - 30 * 86400, big),
            "old.log": (now - 40 * 86400, small),
        })
        proc_a, stats_a = run(root_a, posix_a)
        self.assertEqual(stats_a, (1, 1, big + small), proc_a.stdout)
        self.assertFalse(os.path.exists(os.path.join(root_a, "old.log")))
        self.assertEqual(os.path.getsize(
            os.path.join(root_a, "newest_old.log")), 0)

        # B：隐藏文件不参与最新判定（否则 idle_old 会被删），自身也不被删除
        root_b, posix_b = make_root({
            "idle_old.log": (now - 30 * 86400, big),
            ".secret.log": (now - 1, big),
        })
        proc_b, stats_b = run(root_b, posix_b)
        self.assertEqual(stats_b, (0, 1, big), proc_b.stdout)
        self.assertEqual(os.path.getsize(
            os.path.join(root_b, "idle_old.log")), 0)
        self.assertEqual(os.path.getsize(
            os.path.join(root_b, ".secret.log")), big)

        # C：最新小文件 keep，活跃窗口内的大文件截断
        root_c, posix_c = make_root({
            "latest.log": (now - 60, small),
            "active_big.log": (now - 120, big),
        })
        proc_c, stats_c = run(root_c, posix_c)
        self.assertEqual(stats_c, (0, 1, big), proc_c.stdout)
        self.assertEqual(os.path.getsize(os.path.join(root_c, "latest.log")),
                         small)
        self.assertEqual(os.path.getsize(
            os.path.join(root_c, "active_big.log")), 0)

    def test_scan_parse(self):
        raw = ("ROOT|/data/app/logs|/data/app/logs|ok\n"
               "FILE|1800000000|100|/data/app/logs/a.log\n"
               "FILE|bad|1|/data/app/logs/b.log\n"
               "FILE|1|2|/data/app/logs/a|b.log\n"
               "garbage-without-prefix\n"
               "ERR|/var/log/x|目录不存在\n")
        parsed = sl.parse_host_dir_scan(raw)
        self.assertEqual(len(parsed["roots"]), 1)
        self.assertEqual(len(parsed["files"]), 1)
        self.assertEqual(len(parsed["errors"]), 1)
        self.assertTrue(parsed["warnings"])
        self.assertTrue(any("无法识别" in w for w in parsed["warnings"]))

    def test_blocking_signal_does_not_depend_on_warning_text(self):
        """阻断看结构化 blocking 标记；文案改成任意字符串仍判 error"""
        raw = ("ROOT|/data/app/logs|/data/app/logs|ok\n"
               "FILE|not-a-number|1|/data/app/logs/bad.log\n")
        parsed = sl.parse_host_dir_scan(raw)
        self.assertEqual(len(parsed["warning_items"]), 1)
        self.assertTrue(parsed["warning_items"][0]["blocking"])
        parsed["warning_items"][0]["message"] = "完全不同的任意文案"
        target = sl._classify_host_dir_target(
            {"path": "/data/app/logs"}, parsed,
            dict(sl.SETTINGS_DEFAULTS), int(time.time()))
        self.assertEqual(target["status"], "error")
        self.assertIn("完全不同的任意文案", target["warnings"])

    def test_cleanup_parse(self):
        raw = ("ACT|delete|100|/d/a.log\nACT|truncate|20|/d/b.log\n"
               "ERR|/d/c.log|rm 失败\nDONE|1|1|120\n")
        out = sl.parse_host_dir_cleanup(raw)
        self.assertTrue(out["done"])
        self.assertEqual(out["deleted_files"], 1)
        self.assertEqual(out["truncated_files"], 1)
        self.assertEqual(out["freed_bytes"], 120)
        self.assertEqual(len(out["errors"]), 1)

    def test_cleanup_parse_missing_done(self):
        """P2-1：缺 DONE 时结果未知，必须报错而不是静默按 0 成功"""
        out = sl.parse_host_dir_cleanup("ACT|delete|100|/d/a.log\n")
        self.assertFalse(out["done"])
        self.assertTrue(any("DONE" in e["message"] for e in out["errors"]))


class ResourceLocksWiringTests(unittest.TestCase):
    def test_webapp_and_deploy_share_same_resource_locks_module(self):
        import deploy
        import resource_locks
        self.assertIs(sl._resource_locks, sys.modules["resource_locks"])
        self.assertIs(sl._resource_locks, resource_locks)
        self.assertIs(deploy.resource_lock.__wrapped__.__globals__,
                      resource_locks.__dict__)
        self.assertIs(sl._resource_locks._lock_file, resource_locks._lock_file)

    def test_stale_resource_locks_module_fails_with_explicit_error(self):
        """同名旧模块无 try_resource_lock 时必须报明确中文错误，不静默降级"""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        fake_dir = os.path.join(tmp, "fake")
        os.makedirs(fake_dir)
        with open(os.path.join(fake_dir, "resource_locks.py"), "w",
                  encoding="utf-8", newline="\n") as fh:
            fh.write("MARKER = 'stale-copy'\n")
        runner = os.path.join(tmp, "runner.py")
        with open(runner, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(
                "import sys\n"
                "fake, repo = sys.argv[1:3]\n"
                "sys.path.insert(0, fake)\n"
                "import resource_locks\n"
                "sys.path.insert(0, repo)\n"
                "from webapp import server_logs\n"
                "print('IMPORTED')\n")
        env = dict(os.environ)
        env["PLATFORM_DATA_DIR"] = os.path.join(tmp, "data")
        proc = subprocess.run(
            [sys.executable, runner, fake_dir, str(ROOT)],
            capture_output=True, text=True, env=env, cwd=tmp)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn("IMPORTED", proc.stdout)
        self.assertIn("resource_locks 缺少 try_resource_lock", proc.stderr)


class DockerTests(unittest.TestCase):
    def test_select_prefers_label(self):
        raw = ("abc|app-api-1|img:1|app-api\n"
               "def|other|registry/app-api:1|\n")
        out = sl.select_containers(raw, "app-api", "registry/app-api")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["container"]["id"], "abc")

    def test_select_numbered_name(self):
        raw = "abc|svc-1|img:1|\nabc2|svc_2|img:1|\n"
        out = sl.select_containers(raw, "svc", "")
        self.assertEqual(out["status"], "ambiguous")
        raw2 = "abc|svc-1|img:1|\n"
        self.assertEqual(sl.select_containers(raw2, "svc", "")["status"], "ok")

    def test_image_unique_fallback(self):
        raw = "abc|random|registry/app:1|\n"
        out = sl.select_containers(raw, "app-api", "registry/app:1")
        self.assertEqual(out["status"], "ok")
        raw2 = "abc|r1|registry/app:1|\ndef|r2|registry/app:1|\n"
        self.assertEqual(
            sl.select_containers(raw2, "app-api", "registry/app:1")["status"],
            "ambiguous")

    def test_inspect_and_logpath(self):
        raw = ("DROOT|/var/lib/docker\n"
               "abc|/app|registry/app:1|json-file|"
               "/var/lib/docker/containers/abc/abc-json.log|2026-01-01T00:00:00Z\n")
        parsed = sl.parse_container_inspect(raw)
        self.assertEqual(parsed["docker_root"], "/var/lib/docker")
        self.assertEqual(parsed["containers"][0]["driver"], "json-file")
        self.assertTrue(sl.container_log_path_allowed(
            "/var/lib/docker/containers/abc/abc-json.log", "/var/lib/docker"))
        self.assertFalse(sl.container_log_path_allowed(
            "/etc/passwd", "/var/lib/docker"))

    def test_log_scan_parse(self):
        raw = ("PATH|/var/lib/docker/containers/a/a-json.log\n"
               "SIZE|100\nMTIME|1800000000\n"
               "FIRST|2026-01-01T00:00:00.000000000Z\n"
               "LAST|2026-01-02T00:00:00Z\n")
        out = sl.parse_container_log_scan(raw)
        self.assertEqual(out["bytes"], 100)
        self.assertGreater(out["newest_ts"], out["oldest_ts"])


class JournalTests(unittest.TestCase):
    def test_scan_parse_units(self):
        raw = ("USAGE|Archived and active journals take up 2.0G in the file system.\n"
               "BOOT|2026-01-01 00:00:00\nNEW|1800000100.5\n"
               "UNIT|app-job.service|active\n")
        out = sl.parse_journal_scan(raw)
        self.assertEqual(out["disk_usage_bytes"], 2 * 1024 ** 3)
        self.assertTrue(out["available"])
        self.assertGreater(out["newest_ts"], 0)
        self.assertEqual(out["units"]["app-job.service"], "active")

    def test_permission_error(self):
        out = sl.parse_journal_scan("USAGE|Failed to open: Permission denied\n")
        self.assertFalse(out["available"])
        self.assertTrue(out["errors"])

    def test_missing_journalctl_not_parsed_as_size(self):
        """P3：命令不存在时报错文本含数字，不能当磁盘占用解析"""
        out = sl.parse_journal_scan("USAGE|sh: 4: journalctl: not found\n")
        self.assertEqual(out["disk_usage_bytes"], 0)
        self.assertFalse(out["available"])
        self.assertTrue(out["errors"])

    def test_vacuum_cmd_no_unit(self):
        cmd = sl.build_journal_vacuum_cmd(7, 100)
        self.assertIn("--vacuum-time=7d", cmd)
        self.assertIn("--vacuum-size=100M", cmd)
        self.assertNotIn("--unit", cmd)
        self.assertNotIn("--user-unit", cmd)

    def test_vacuum_parse(self):
        raw = ("Vacuuming done, freed 1.5M of archived journals from /var/log/journal.\n"
               "AFTER|Archived and active journals take up 500M in the file system.\n")
        out = sl.parse_journal_vacuum(raw)
        self.assertEqual(out["freed_bytes"], int(1.5 * 1024 ** 2))
        self.assertEqual(out["after_bytes"], 500 * 1024 ** 2)


class ResolveTests(Base):
    def _opts(self, journal=False):
        return {"include_container": True, "include_journal": journal}

    def test_shared_dir_dedup_and_journal(self):
        settings = sl.load_settings(self.db)
        scope = sl.validate_scope(self.db, {"project_id": self.project_id,
                                            "env_id": self.env_id})
        targets = sl.resolve_targets(self.db, scope, self._opts(True), settings)
        self.assertEqual(len(targets["hosts"]), 1)
        host = targets["hosts"][0]
        dirs = [t for t in host["targets"] if t["type"] == "host_dir"]
        self.assertEqual(len(dirs), 1)
        self.assertEqual(len(dirs[0]["service_ids"]), 2)
        journals = [t for t in host["targets"] if t["type"] == "journal"]
        self.assertEqual(len(journals), 1)
        self.assertIn("app-job", journals[0]["units"])

    def test_no_clear_log_dir_skipped(self):
        svc = dbm.create_record(self.db, "services", dict(
            project_id=self.project_id, name="gw", image_name="gw",
            service_name="gw", clear_log_dir="", deploy_mode="container",
            runtime_config="{}", enabled=1))
        settings = sl.load_settings(self.db)
        scope = sl.validate_scope(self.db, {"project_id": self.project_id,
                                            "env_id": self.env_id,
                                            "service_id": svc})
        targets = sl.resolve_targets(self.db, scope, self._opts(), settings)
        self.assertTrue(any(s["reason"] == "未配置 clear_log_dir"
                            for s in targets["skipped"]))
        cont = [t for t in targets["hosts"][0]["targets"]
                if t["type"] == "container"]
        self.assertEqual(len(cont), 1)

    def test_scope_requires_dimension(self):
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.validate_scope(self.db, {"project_id": self.project_id})
        self.assertEqual(ctx.exception.code, "scope_required")

    def test_scope_not_found(self):
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.validate_scope(self.db, {"project_id": 999})
        self.assertEqual(ctx.exception.status, 404)

    def test_active_deploy_marks_skipped(self):
        dbm.create_task(self.db, self.project_id, "service", self.container_svc,
                        "app-api", "prod", "1.0.1", "1.0.0", 1)
        settings = sl.load_settings(self.db)
        scope = sl.validate_scope(self.db, {"project_id": self.project_id,
                                            "env_id": self.env_id})
        targets = sl.resolve_targets(self.db, scope, self._opts(), settings)
        self.assertTrue(any(t.get("status") == "skipped"
                            for t in targets["hosts"][0]["targets"]))

    def test_shared_dir_merge_keeps_conflict(self):
        """P1：同目录第二个服务发布中，合并后的目标必须保留 skipped/冲突"""
        dbm.create_task(self.db, self.project_id, "service", self.jar_svc,
                        "app-job", "prod", "1.0.1", "1.0.0", 1)
        settings = sl.load_settings(self.db)
        scope = sl.validate_scope(self.db, {"project_id": self.project_id,
                                            "env_id": self.env_id})
        targets = sl.resolve_targets(self.db, scope, self._opts(), settings)
        dirs = [t for t in targets["hosts"][0]["targets"]
                if t["type"] == "host_dir"]
        self.assertEqual(len(dirs), 1)
        self.assertEqual(len(dirs[0]["service_ids"]), 2)
        self.assertEqual(dirs[0]["status"], "skipped")
        self.assertTrue(dirs[0]["deploy_conflict"])
        self.assertTrue(dirs[0]["deploy_task"])

    def test_cross_project_shared_path_marks_skipped(self):
        """P1：只选服务 a 时，另一项目共用目录的 b 发布中也必须标冲突"""
        self._shared_other_project()
        settings = sl.load_settings(self.db)
        scope = sl.validate_scope(self.db, {"project_id": self.project_id,
                                            "service_id": self.container_svc})
        targets = sl.resolve_targets(self.db, scope, self._opts(), settings)
        dirs = [t for t in targets["hosts"][0]["targets"]
                if t["type"] == "host_dir"]
        self.assertEqual(len(dirs), 1)
        self.assertEqual(dirs[0]["status"], "skipped")
        self.assertTrue(dirs[0]["deploy_conflict"])
        self.assertIn("shared-b", dirs[0]["services"])

    def test_host_journal_skipped_when_other_project_deploys(self):
        """P1：同主机另一项目容器发布中，整机 journal 目标也必须 skipped"""
        self._shared_other_container()
        settings = sl.load_settings(self.db)
        scope = sl.validate_scope(self.db, {"project_id": self.project_id,
                                            "env_id": self.env_id})
        targets = sl.resolve_targets(self.db, scope, self._opts(True), settings)
        journals = [t for t in targets["hosts"][0]["targets"]
                    if t["type"] == "journal"]
        self.assertEqual(len(journals), 1)
        self.assertEqual(journals[0]["status"], "skipped")
        self.assertTrue(journals[0]["deploy_conflict"])
        self.assertIn("整机", journals[0]["reason"])
        self.assertIn("shared-c", journals[0]["services"])

    def test_include_container_false_skips_container_target(self):
        """P2-1：不含容器日志时不建容器目标"""
        settings = sl.load_settings(self.db)
        scope = sl.validate_scope(self.db, {"project_id": self.project_id,
                                            "env_id": self.env_id})
        targets = sl.resolve_targets(
            self.db, scope, {"include_container": False,
                             "include_journal": False}, settings)
        cont = [t for t in targets["hosts"][0]["targets"]
                if t["type"] == "container"]
        self.assertEqual(cont, [])

    def test_plan_hash_sensitive(self):
        settings = sl.load_settings(self.db)
        scope = sl.validate_scope(self.db, {"project_id": self.project_id,
                                            "env_id": self.env_id})
        t1 = sl.resolve_targets(self.db, scope, self._opts(), settings)
        h1 = sl.plan_hash(scope, self._opts(), settings, t1)
        t1["hosts"][0]["targets"][0]["bytes"] = 999
        self.assertEqual(h1, sl.plan_hash(scope, self._opts(), settings, t1))
        s2 = dict(settings, server_log_retention_days=14)
        self.assertNotEqual(h1, sl.plan_hash(scope, self._opts(), s2, t1))
        opts2 = self._opts(True)
        self.assertNotEqual(h1, sl.plan_hash(scope, opts2, settings, t1))


class FakeSSH:
    """按命令内容返回固定扫描/清理输出；记录调用（禁止真实网络）"""

    def __init__(self, now=None, container=True, journal=True):
        self.calls = []
        self.now = int(now or time.time())
        self.container = container
        self.journal = journal

    def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
        self.calls.append(cmd)
        if "mktemp" in cmd and "truncate -s 0 --" in cmd:
            return ("ROOT|/data/docker/app-api/logs|/data/docker/app-api/logs|ok\n"
                    "ACT|delete|1000|/data/docker/app-api/logs/old.log\n"
                    "DONE|1|0|1000\n")
        if "journalctl --vacuum-time" in cmd:
            return ("Vacuuming done, freed 100M of archived journals.\n"
                    "AFTER|Archived and active journals take up 900M in the file system.\n")
        if cmd.startswith("r=") and "find -P" in cmd:
            return ("ROOT|/data/docker/app-api/logs|/data/docker/app-api/logs|ok\n"
                    f"FILE|{self.now - 10 * 86400}|1000|"
                    "/data/docker/app-api/logs/old.log\n"
                    f"FILE|{self.now}|10|/data/docker/app-api/logs/app.log\n")
        if "docker ps -a --format" in cmd:
            if not self.container:
                return ""
            return "abc|app-api|registry/app-api:1|app-api\n"
        if "docker inspect --format" in cmd:
            return ("DROOT|/var/lib/docker\n"
                    "abc|/app-api|registry/app-api:1|json-file|"
                    "/var/lib/docker/containers/abc/abc-json.log|"
                    f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(self.now))}Z\n")
        if "head -n 1" in cmd and "stat -c" in cmd:
            return ("PATH|/var/lib/docker/containers/abc/abc-json.log\n"
                    "SIZE|2048\n"
                    f"MTIME|{self.now}\n"
                    "FIRST|2026-01-01T00:00:00Z\n"
                    "LAST|2026-01-02T00:00:00Z\n")
        if "truncate -s 0 --" in cmd:
            return "OK|/var/lib/docker/containers/abc/abc-json.log\n"
        if "journalctl --disk-usage" in cmd:
            if not self.journal:
                return "USAGE|Failed to open: Permission denied\n"
            return ("USAGE|Archived and active journals take up 1.0G in the file system.\n"
                    "BOOT|2026-01-01 00:00:00\nNEW|1800000100\n"
                    "UNIT|app-job.service|active\n")
        return ""


class OrchestrationTests(Base):
    def _scope(self):
        return {"project_id": self.project_id, "env_id": self.env_id}

    def test_scan_no_destructive_commands(self):
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(), {"include_container": True,
                                                   "include_journal": False},
                          ssh_exec=fake)
        self.assertTrue(preview["dry_run"])
        self.assertTrue(preview["plan_hash"].startswith("sha256:"))
        text = "\n".join(fake.calls)
        self.assertNotIn("rm -f", text)
        self.assertNotIn("truncate -s", text)
        self.assertNotIn("--vacuum", text)
        self.assertEqual(preview["summary"]["targets"], 2)

    def test_scan_without_journal_option_skips_journal_probe(self):
        """include_journal=false 时不生成 journal 目标，也不发 journalctl 探测"""
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(),
                          {"include_container": False,
                           "include_journal": False}, ssh_exec=fake)
        self.assertFalse(any(t["type"] == "journal"
                             for t in preview["hosts"][0]["targets"]))
        self.assertFalse(any("journalctl" in c for c in fake.calls))

    @unittest.skipUnless(shutil.which("bash"), "需要 bash 才能真实执行扫描命令")
    def test_invalid_file_numbers_block_real_scan_and_cleanup(self):
        """FILE 行数值非法属于格式漂移：真实扫描判 error，cleanup 不下发命令"""
        bash = shutil.which("bash")
        probe = subprocess.run(
            [bash, "-c", "command -v find && command -v realpath"],
            capture_output=True, text=True)
        if probe.returncode != 0:
            self.skipTest("缺少 find/realpath")
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        with open(os.path.join(root, "app.log"), "wb") as fh:
            fh.write(b"x" * 100)
        posix = subprocess.run(
            [bash, "-c", 'cd "$1" && pwd -P', "sh", root],
            capture_output=True, text=True, check=True).stdout.strip()
        real_find = subprocess.run(
            [bash, "-c", "command -v find"],
            capture_output=True, text=True, check=True).stdout.strip()
        bin_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, bin_dir, True)
        wrapper = os.path.join(bin_dir, "find")
        with open(wrapper, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("#!/bin/sh\n" + real_find + ' "$@"\n'
                     "echo 'FILE|not-a-number|100|'\"$PWD/phantom.log\"\n")
        os.chmod(wrapper, 0o755)
        bin_posix = subprocess.run(
            [bash, "-c", 'cd "$1" && pwd -P', "sh", bin_dir],
            capture_output=True, text=True, check=True).stdout.strip()
        env = dict(os.environ)
        env["PATH"] = bin_posix + ":" + env.get("PATH", "")
        svc = dbm.create_record(self.db, "services", dict(
            project_id=self.project_id, name="bad-number", image_name="bad",
            service_name="bad-number", clear_log_dir=posix,
            deploy_mode="container", runtime_config="{}", enabled=1))
        scope = {"project_id": self.project_id, "service_id": svc}

        class LocalBash:
            def __init__(self):
                self.calls = []

            def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
                self.calls.append(cmd)
                proc = subprocess.run([bash, "-c", cmd], capture_output=True,
                                      text=True, env=env)
                return proc.stdout + proc.stderr

        fake = LocalBash()
        opts = {"include_container": False, "include_journal": False}
        preview = sl.scan(self.db, scope, opts, ssh_exec=fake)
        target = next(t for t in preview["hosts"][0]["targets"]
                      if t["type"] == "host_dir")
        self.assertEqual(target["status"], "error")
        self.assertTrue(any("FILE 行数值非法" in w
                            for w in target["warnings"]))
        result = sl.cleanup(self.db, scope, preview["plan_hash"],
                            options=opts, confirm=True, ssh_exec=fake)
        run_target = next(t for t in result["hosts"][0]["targets"]
                          if t["type"] == "host_dir")
        self.assertEqual(run_target["status"], "error")
        self.assertFalse(any("rm -f" in c for c in fake.calls))
        self.assertFalse(any("truncate -s 0 --" in c for c in fake.calls))

    def test_cleanup_requires_confirm_and_hash(self):
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.cleanup(self.db, self._scope(), "", confirm=False,
                       ssh_exec=FakeSSH())
        self.assertIn(ctx.exception.code, ("confirm_required",
                                           "plan_hash_required"))

    def test_cleanup_plan_changed(self):
        fake = FakeSSH()
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.cleanup(self.db, self._scope(), "sha256:deadbeef",
                       confirm=True, ssh_exec=fake)
        self.assertEqual(ctx.exception.code, "plan_changed")
        self.assertFalse(any("rm -f" in c for c in fake.calls))

    def test_cleanup_executes_and_audits(self):
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(),
                          {"include_container": True, "include_journal": False},
                          ssh_exec=fake)
        result = sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                            options={"include_container": True,
                                     "include_journal": False},
                            confirm=True, ssh_exec=fake,
                            user_id=1, username="admin")
        self.assertFalse(result["dry_run"])
        self.assertGreaterEqual(result["summary"]["deleted_files"], 1)
        self.assertGreaterEqual(result["summary"]["truncated_files"], 1)
        logs = dbm.list_audit_logs(self.db, 20)
        actions = [x["action"] for x in logs]
        self.assertIn("server_log_scan", actions)
        self.assertIn("server_log_cleanup", actions)
        detail = next(x["detail"] for x in logs if x["action"] == "server_log_cleanup")
        self.assertNotIn("pw", detail)
        self.assertNotIn("secret", detail)

    def test_journal_confirmation(self):
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(),
                          {"include_container": False, "include_journal": True},
                          ssh_exec=fake)
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                       options={"include_container": False,
                                "include_journal": True},
                       confirm=True, confirm_journal_scope=False,
                       ssh_exec=fake)
        self.assertEqual(ctx.exception.code, "journal_confirmation_required")

    def test_journal_vacuum_executes(self):
        fake = FakeSSH()
        opts = {"include_container": False, "include_journal": True}
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        result = sl.cleanup(
            self.db, self._scope(), preview["plan_hash"], options=opts,
            confirm=True, confirm_journal_scope=True, ssh_exec=fake)
        self.assertGreater(result["summary"]["journal_freed_bytes"], 0)
        self.assertTrue(any("--vacuum-time=7d" in c for c in fake.calls))

    def test_host_busy(self):
        lock = sl._lock_for("10.0.0.8", 22)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            with self.assertRaises(sl.HostBusy):
                sl.scan(self.db, self._scope(), ssh_exec=FakeSSH())
        finally:
            lock.release()

    def test_acquire_hosts_releases_prior_locks_on_unexpected_error(self):
        """取锁中途 OSError：已取得的主机锁必须释放，异常原样上抛"""
        held = {"h1": False, "h2": False}
        fail = {"on": True}

        class FakeLock:
            def __init__(self, host):
                self.host = host

            def acquire(self, blocking=False):
                if self.host == "h2" and fail["on"]:
                    raise OSError("锁子系统故障")
                if held[self.host]:
                    return False
                held[self.host] = True
                return True

            def release(self):
                held[self.host] = False

        hosts = [{"host": "h1", "ssh_port": 22},
                 {"host": "h2", "ssh_port": 22}]
        with mock.patch.object(sl, "_lock_for",
                               side_effect=lambda h, p: FakeLock(h)):
            with self.assertRaises(OSError):
                sl._acquire_hosts(hosts)
            self.assertFalse(held["h1"], "h1 的锁泄漏了")
            fail["on"] = False
            locks = sl._acquire_hosts(hosts)
        try:
            self.assertTrue(held["h1"])
            self.assertTrue(held["h2"])
        finally:
            for lock in locks:
                lock.release()

    def test_ssh_failure_isolated(self):
        def boom(*a, **k):
            raise RuntimeError("ssh down")
        preview = sl.scan(self.db, self._scope(), ssh_exec=boom)
        self.assertFalse(preview["hosts"][0]["ssh_ok"])
        self.assertTrue(all(t["status"] == "error"
                            for t in preview["hosts"][0]["targets"]))

    def test_scan_skips_conflict_without_destructive_scan(self):
        """P0-B：发布中的目标直接 skipped，不发该目标的扫描命令"""
        dbm.create_task(self.db, self.project_id, "service", self.container_svc,
                        "app-api", "prod", "1.0.1", "1.0.0", 1)
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(),
                          {"include_container": True,
                           "include_journal": False}, ssh_exec=fake)
        targets = preview["hosts"][0]["targets"]
        for t in targets:
            if t["type"] in ("host_dir", "container"):
                self.assertEqual(t["status"], "skipped", t)
                self.assertTrue(t.get("deploy_conflict"), t)
        self.assertFalse(any("find -P" in c for c in fake.calls))
        self.assertFalse(any("docker ps" in c for c in fake.calls))
        self.assertFalse(any("rm -f" in c for c in fake.calls))

    def test_shared_dir_conflict_blocks_cleanup(self):
        """P1：共享目录第二个服务发布中，cleanup 必须 409 且不下发命令"""
        dbm.create_task(self.db, self.project_id, "service", self.jar_svc,
                        "app-job", "prod", "1.0.1", "1.0.0", 1)
        opts = {"include_container": False, "include_journal": False}
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                       options=opts, confirm=True, ssh_exec=fake)
        self.assertEqual(ctx.exception.code, "deploy_in_progress")
        self.assertIn("app-job", ctx.exception.details.get("services") or [])
        self.assertFalse(any("rm -f" in c for c in fake.calls))

    def test_cross_project_shared_path_blocks_cleanup(self):
        """P1：共用目录的服务在别的项目里发布，Web cleanup 也必须 409"""
        self._shared_other_project()
        opts = {"include_container": False, "include_journal": False}
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                       options=opts, confirm=True, ssh_exec=fake)
        self.assertEqual(ctx.exception.code, "deploy_in_progress")
        self.assertIn("shared-b", ctx.exception.details.get("services") or [])
        self.assertFalse(any("rm -f" in c for c in fake.calls))
        self.assertFalse(any("truncate -s 0 --" in c for c in fake.calls))

    def test_scan_journal_skipped_for_cross_project_deploy(self):
        """P1：另一项目容器发布中，scan 预览的整机 journal 目标必须 skipped"""
        self._shared_other_container()
        fake = FakeSSH()
        opts = {"include_container": False, "include_journal": True}
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        journals = [t for t in preview["hosts"][0]["targets"]
                    if t["type"] == "journal"]
        self.assertEqual(len(journals), 1)
        self.assertEqual(journals[0]["status"], "skipped")
        self.assertTrue(journals[0]["deploy_conflict"])
        self.assertIn("shared-c", journals[0]["services"])
        self.assertFalse(any("--vacuum" in c for c in fake.calls))
        self.assertFalse(any("journalctl --disk-usage" in c
                             for c in fake.calls))

    def test_cross_project_host_deploy_blocks_journal_vacuum(self):
        """P1：整机 journal 清理必须被同主机任一项目的发布拦住"""
        self._shared_other_container()
        opts = {"include_container": False, "include_journal": True}
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                       options=opts, confirm=True,
                       confirm_journal_scope=True, ssh_exec=fake)
        self.assertEqual(ctx.exception.code, "deploy_in_progress")
        self.assertIn("shared-c", ctx.exception.details.get("services") or [])
        self.assertFalse(any("--vacuum" in c for c in fake.calls))
        self.assertFalse(any("rm -f" in c for c in fake.calls))
        self.assertFalse(any("truncate -s 0 --" in c for c in fake.calls))

    def test_journal_conflict_blocks_cleanup_without_path_overlap(self):
        """P1：即使目录不重叠，同主机发布也必须让 journal cleanup 409"""
        self._shared_other_container(clear_log_dir="")
        opts = {"include_container": False, "include_journal": True}
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        journals = [t for t in preview["hosts"][0]["targets"]
                    if t["type"] == "journal"]
        self.assertEqual(journals[0]["status"], "skipped")
        with self.assertRaises(sl.ServerLogError) as ctx:
            sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                       options=opts, confirm=True,
                       confirm_journal_scope=True, ssh_exec=fake)
        self.assertEqual(ctx.exception.code, "deploy_in_progress")
        self.assertIn("shared-c", ctx.exception.details.get("services") or [])
        self.assertFalse(any("--vacuum" in c for c in fake.calls))

    def test_malformed_scan_marks_error_and_blocks_execution(self):
        """P2：格式漂移行必须升级为告警+error，且执行阶段不得真删"""
        class Malformed(FakeSSH):
            def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
                if cmd.startswith("r=") and "find -P" in cmd:
                    self.calls.append(cmd)
                    return ("ROOT|/data/docker/app-api/logs|"
                            "/data/docker/app-api/logs|ok\n"
                            "garbage-without-prefix\n")
                return super().__call__(host, port, ssh_cfg, cmd, timeout)

        opts = {"include_container": False, "include_journal": False}
        fake = Malformed()
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        target = next(t for t in preview["hosts"][0]["targets"]
                      if t["type"] == "host_dir")
        self.assertTrue(target["warnings"])
        self.assertTrue(any("无法识别" in w for w in target["warnings"]))
        self.assertEqual(target["status"], "error")
        result = sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                            options=opts, confirm=True, ssh_exec=fake)
        run_target = result["hosts"][0]["targets"][0]
        self.assertEqual(run_target["status"], "error")
        self.assertFalse(any("rm -f" in c for c in fake.calls))
        self.assertFalse(any("truncate -s 0 --" in c for c in fake.calls))

    def test_bad_root_does_not_block_clean_root_on_same_host(self):
        """同主机两个目录：坏行只让对应目标 error，干净目录仍可清理"""
        bad_dir = "/data/logs-bad"
        clean_dir = "/data/logs-clean"
        dbm.create_record(self.db, "services", dict(
            project_id=self.project_id, name="bad-root", image_name="bad-root",
            service_name="bad-root", clear_log_dir=bad_dir,
            deploy_mode="container", runtime_config="{}", enabled=1))
        dbm.create_record(self.db, "services", dict(
            project_id=self.project_id, name="clean-root",
            image_name="clean-root", service_name="clean-root",
            clear_log_dir=clean_dir, deploy_mode="container",
            runtime_config="{}", enabled=1))

        class TwoRoots(FakeSSH):
            def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
                if "mktemp" in cmd and "truncate -s 0 --" in cmd:
                    self.calls.append(cmd)
                    return ("ACT|delete|1000|x\n"
                            "DONE|1|0|1000\n")
                if cmd.startswith("r=") and "find -P" in cmd:
                    self.calls.append(cmd)
                    return (
                        "ROOT|/data/docker/app-api/logs|"
                        "/data/docker/app-api/logs|ok\n"
                        f"FILE|{self.now - 10 * 86400}|1000|"
                        "/data/docker/app-api/logs/old.log\n"
                        f"ROOT|{bad_dir}|{bad_dir}|ok\n"
                        "FILE|not-a-number|10|/data/logs-bad/bad.log\n"
                        f"ROOT|{clean_dir}|{clean_dir}|ok\n"
                        f"FILE|{self.now - 10 * 86400}|1000|"
                        f"{clean_dir}/old.log\n"
                        f"FILE|{self.now}|10|{clean_dir}/app.log\n")
                return super().__call__(host, port, ssh_cfg, cmd, timeout)

        fake = TwoRoots()
        opts = {"include_container": False, "include_journal": False}
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        by_path = {t["path"]: t for h in preview["hosts"]
                   for t in h["targets"] if t["type"] == "host_dir"}
        self.assertEqual(by_path[bad_dir]["status"], "error")
        self.assertEqual(by_path[clean_dir]["status"], "ok")
        result = sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                            options=opts, confirm=True, ssh_exec=fake)
        run = {t["id"]: t for h in result["hosts"] for t in h["targets"]}
        bad_target = next(t for t in run.values()
                          if t.get("type") == "host_dir"
                          and by_path[bad_dir]["id"] == t["id"])
        clean_target = next(t for t in run.values()
                            if t.get("type") == "host_dir"
                            and by_path[clean_dir]["id"] == t["id"])
        self.assertEqual(bad_target["status"], "error")
        self.assertEqual(clean_target["status"], "ok", clean_target)
        self.assertEqual(clean_target["deleted_files"], 1)
        cleanup_cmds = [c for c in fake.calls
                        if "mktemp" in c and "truncate -s 0 --" in c]
        self.assertFalse(any(bad_dir in c for c in cleanup_cmds))

    def test_tampered_root_realpath_blocks_execution(self):
        """ROOT realpath 与 FILE 不同源：目标 error，cleanup 不发 rm/truncate"""
        class Tampered(FakeSSH):
            def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
                if "mktemp" in cmd and "truncate -s 0 --" in cmd:
                    self.calls.append(cmd)
                    return "DONE|1|0|1000\n"
                if cmd.startswith("r=") and "find -P" in cmd:
                    self.calls.append(cmd)
                    return ("ROOT|/data/docker/app-api/logs|/data/other|ok\n"
                            f"FILE|{self.now - 10 * 86400}|1000|"
                            "/data/docker/app-api/logs/old.log\n")
                return super().__call__(host, port, ssh_cfg, cmd, timeout)

        fake = Tampered()
        opts = {"include_container": False, "include_journal": False}
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        target = next(t for t in preview["hosts"][0]["targets"]
                      if t["type"] == "host_dir")
        self.assertEqual(target["status"], "error")
        self.assertTrue(any("不在 ROOT realpath 之下" in w
                            for w in target["warnings"]))
        result = sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                            options=opts, confirm=True, ssh_exec=fake)
        run_target = next(t for t in result["hosts"][0]["targets"]
                          if t["type"] == "host_dir")
        self.assertEqual(run_target["status"], "error")
        self.assertFalse(any("mktemp" in c for c in fake.calls
                             if "truncate -s 0 --" in c))
        self.assertFalse(any("rm -f" in c for c in fake.calls))
        self.assertFalse(any("truncate -s 0 --" in c for c in fake.calls))

    def test_cleanup_missing_done_is_error(self):
        """P2-1：远端未返回 DONE 时目标状态必须是 error（不可当成功写日期）"""
        class NoDone(FakeSSH):
            def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
                if "mktemp" in cmd and "truncate -s 0 --" in cmd:
                    self.calls.append(cmd)
                    return "ACT|delete|1000|/data/docker/app-api/logs/old.log\n"
                return super().__call__(host, port, ssh_cfg, cmd, timeout)

        opts = {"include_container": False, "include_journal": False}
        fake = NoDone()
        preview = sl.scan(self.db, self._scope(), opts, ssh_exec=fake)
        result = sl.cleanup(self.db, self._scope(), preview["plan_hash"],
                            options=opts, confirm=True, ssh_exec=fake)
        target = result["hosts"][0]["targets"][0]
        self.assertEqual(target["status"], "error")
        self.assertTrue(any("DONE" in e["message"]
                            for e in target["errors"]))
        self.assertGreaterEqual(result["summary"]["errors"], 1)

    def test_scan_without_container_option_sends_no_docker_cmd(self):
        """P2-1：include_container=false 时不扫描 docker、不计入可清理量"""
        fake = FakeSSH()
        preview = sl.scan(self.db, self._scope(),
                          {"include_container": False,
                           "include_journal": False}, ssh_exec=fake)
        self.assertFalse(any("docker ps" in c for c in fake.calls))
        self.assertFalse(any("docker inspect" in c for c in fake.calls))
        self.assertFalse(any(t["type"] == "container"
                             for t in preview["hosts"][0]["targets"]))


class DailyTests(Base):
    def _enable(self):
        sl.save_settings(self.db, {"server_log_auto_enabled": True,
                                   "server_log_include_journal": False})

    def test_disabled(self):
        out = sl.run_daily(self.db, FakeSSH())
        self.assertEqual(out["reason"], "disabled")

    def test_runs_and_sets_date(self):
        self._enable()
        fake = FakeSSH()
        out = sl.run_daily(self.db, fake)
        self.assertTrue(out["ran"])
        self.assertEqual(sl.load_settings(self.db)["server_log_auto_last_date"],
                         time.strftime("%Y-%m-%d", time.gmtime()))
        logs = dbm.list_audit_logs(self.db, 5)
        self.assertEqual(logs[0]["action"], "auto_server_log_cleanup")
        self.assertEqual(logs[0]["username"], "system")

    def test_already_today(self):
        self._enable()
        sl.run_daily(self.db, FakeSSH())
        out = sl.run_daily(self.db, FakeSSH())
        self.assertEqual(out["reason"], "already_today")

    def test_exception_swallowed(self):
        self._enable()

        def boom(*a, **k):
            raise RuntimeError("ssh down")
        out = sl.run_daily(self.db, boom)
        self.assertFalse(out["ran"])
        self.assertEqual(out["reason"], "all_failed")
        self.assertNotEqual(
            sl.load_settings(self.db)["server_log_auto_last_date"],
            time.strftime("%Y-%m-%d", time.gmtime()))

    def test_busy_host_not_run(self):
        self._enable()
        lock = sl._lock_for("10.0.0.8", 22)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            out = sl.run_daily(self.db, FakeSSH())
        finally:
            lock.release()
        self.assertFalse(out["ran"])
        self.assertEqual(out["reason"], "host_busy")

    def test_daily_skips_active_deploy(self):
        """P0-B：发布中的目标不执行清理，本轮不算成功、不写日期"""
        self._enable()
        dbm.create_task(self.db, self.project_id, "service", self.container_svc,
                        "app-api", "prod", "1.0.1", "1.0.0", 1)
        fake = FakeSSH()
        out = sl.run_daily(self.db, fake)
        self.assertFalse(out["ran"])
        self.assertEqual(out["reason"], "all_skipped")
        self.assertGreaterEqual(out["skipped_targets"], 2)
        self.assertFalse(any("rm -f" in c for c in fake.calls))
        self.assertFalse(any("truncate -s" in c for c in fake.calls))
        self.assertFalse(any("docker ps" in c for c in fake.calls))
        self.assertNotEqual(
            sl.load_settings(self.db)["server_log_auto_last_date"],
            time.strftime("%Y-%m-%d", time.gmtime()))
        detail = json.loads(dbm.list_audit_logs(self.db, 1)[0]["detail"])
        # hosts 保留主机名清单；hosts_count 是主机数；
        # targets 与 skipped_targets 同为已接管主机的目标数。
        self.assertEqual(detail["hosts"], ["10.0.0.8"])
        self.assertEqual(detail["hosts_count"], 1)
        self.assertEqual(detail["targets"], 2)
        self.assertEqual(detail["targets"], detail["skipped_targets"])

    def test_daily_cross_project_shared_path_merges_single_target(self):
        """P1：每日清理跨项目共用目录须按目标合并，不能对同一目录清理两次"""
        sl.save_settings(self.db, {"server_log_auto_enabled": True,
                                   "server_log_include_journal": False,
                                   "server_log_include_container": False})
        self._shared_other_project(with_task=False)
        fake = FakeSSH()
        out = sl.run_daily(self.db, fake)
        self.assertTrue(out["ran"])
        self.assertEqual(sum("rm -f" in c for c in fake.calls), 1)
        self.assertEqual(sum("truncate -s 0 --" in c for c in fake.calls), 1)
        self.assertFalse(any("--vacuum" in c for c in fake.calls))

    def test_daily_host_deploy_skips_journal_vacuum(self):
        """P1：同主机另一项目容器发布中，每日清理不得发整机 vacuum"""
        sl.save_settings(self.db, {"server_log_auto_enabled": True,
                                   "server_log_include_journal": True,
                                   "server_log_include_container": False})
        proj, _, _ = self._shared_other_container()
        fake = FakeSSH()
        out = sl.run_daily(self.db, fake)
        self.assertFalse(out["ran"])
        self.assertEqual(out["reason"], "all_skipped")
        self.assertFalse(any("--vacuum" in c for c in fake.calls))
        self.assertFalse(any("rm -f" in c for c in fake.calls))
        self.assertFalse(any("truncate -s 0 --" in c for c in fake.calls))
        self.assertEqual(
            sl.load_settings(self.db)["server_log_auto_last_date"], "")

        task = dbm.list_tasks(self.db, proj)[0]
        dbm.update_record(self.db, "tasks", task["id"], {"status": "done"})
        fake2 = FakeSSH()
        out2 = sl.run_daily(self.db, fake2)
        self.assertTrue(out2["ran"])
        self.assertTrue(any("--vacuum-time=7d" in c for c in fake2.calls))

    def test_daily_cleanup_failure_retries(self):
        """P2-3：扫描成功但目标执行失败不算成功，不写日期，下轮重试"""
        sl.save_settings(self.db, {"server_log_auto_enabled": True,
                                   "server_log_include_journal": False,
                                   "server_log_include_container": False})

        class CleanupBoom(FakeSSH):
            def __call__(self, host, port, ssh_cfg, cmd, timeout=30):
                if "mktemp" in cmd:
                    raise RuntimeError("cleanup down")
                return super().__call__(host, port, ssh_cfg, cmd, timeout)

        out = sl.run_daily(self.db, CleanupBoom())
        self.assertFalse(out["ran"])
        self.assertEqual(out["reason"], "all_failed")
        self.assertNotEqual(
            sl.load_settings(self.db)["server_log_auto_last_date"],
            time.strftime("%Y-%m-%d", time.gmtime()))
        retry = sl.run_daily(self.db, FakeSSH())
        self.assertTrue(retry["ran"])
        self.assertEqual(sl.load_settings(self.db)["server_log_auto_last_date"],
                         time.strftime("%Y-%m-%d", time.gmtime()))


if __name__ == "__main__":
    unittest.main()
