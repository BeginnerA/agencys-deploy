"""发布链命令加固验收：版本白名单、路径边界、引号与兼容性。

用例只在本机 Git Bash 执行生成的 shell 片段（docker 用 printf 伪命令），
不连接真实服务器、不执行真实 docker。
"""
import json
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import deploy as deploy_mod  # noqa: E402
import deploy_pipeline  # noqa: E402
import build as build_mod  # noqa: E402
from deploy import Deployer  # noqa: E402
from deploy_safety import validate_remote_path, validate_version  # noqa: E402
from deploy_strategies.go_binary import GoBinaryStrategy  # noqa: E402
from deploy_strategies.static_archive import StaticArchiveStrategy  # noqa: E402

BASELINE = json.loads(
    (Path(__file__).resolve().parent / "fixtures" / "deploy_command_baseline.json")
    .read_text(encoding="utf-8"))

SERVICE = "app.api-1"
IMAGE = "registry.example.com/ns/app-api:1.0.29"
PREV_IMAGE = "registry.example.com/ns/app-api:1.0.28"
COMPOSE = "/data/docker/docker-compose.yml"
SITE_ROOT = "/data/1panel/www/sites/example.com/index"
SITE_PARENT = "/data/1panel/www/sites/example.com"


class FakeServer:
    def __init__(self, try_result=True):
        self.host = "10.0.0.1"
        self.exec_calls = []
        self.try_calls = []
        self.uploads = []
        self.stdin_data = []
        self.try_result = try_result
        self._image_calls = 0

    def exec(self, cmd, timeout=60, stdin_data=None):
        self.exec_calls.append(cmd)
        if stdin_data is not None:
            self.stdin_data.append(stdin_data)
        if cmd.startswith("test -f ~/.docker/config.json"):
            raise RuntimeError("not logged in")
        if "docker ps -a --filter" in cmd:
            return "abc123def456\n"
        if "docker inspect abc123def456" in cmd:
            return "\n"
        if cmd.startswith("cat ") and ".deploy_version" in cmd:
            return "20261011\n"
        if cmd.startswith("ls -1t "):
            return "达人端-20261011.zip\n"
        if cmd.startswith("if [ -f ") and " -mindepth 2" in cmd:
            return f"{SITE_PARENT}/.deploy_staging_creator-web/dist\n"
        if cmd.startswith("if [ -d ") and ".site_prev_" in cmd:
            return "yes\n"
        if cmd.startswith("sha256sum "):
            return "a" * 64 + "\n"
        return ""

    def try_exec(self, cmd, timeout=60):
        self.try_calls.append(cmd)
        return self.try_result

    def image_id(self, image):
        self._image_calls += 1
        if self._image_calls == 1:
            return None
        return "sha256:" + "a" * 64

    def sftp_put_with_progress(self, local_path, remote_path, label="", streams=1):
        self.uploads.append((str(local_path), remote_path, label, streams))

    def update_compose_image(self, *a, **k):
        return None

    def close(self):
        return None


def make_deployer(version="1.0.29", previous="1.0.28"):
    d = Deployer.__new__(Deployer)
    d.project = "app-api"
    d.version = version
    d.previous_version = previous
    d.config = {"deploy": {"canary_wait": 0}}
    d.proj_cfg = {"image_name": "app-api", "service_name": SERVICE,
                  "deploy_mode": "container", "clear_log_dir": "/data/logs"}
    d.registry_mode = "registry"
    d.registry_host = "registry.example.com"
    d.registry_namespace = "ns"
    d.registry_auth = {"username": "robot", "password": "S3cret!"}
    d.image_name = "app-api"
    d.image_prefix = "ns/"
    d.service_name = SERVICE
    d.compose_path = COMPOSE
    d.remote_tmp_dir = "/tmp/platform-deploy"
    d.full_image = IMAGE
    d.prev_image = PREV_IMAGE
    d._docker_logged_in = set()
    d._no_git_tag = True
    d._skip_git_push = True
    d._target_modified = False
    d.nacos = mock.Mock(configured=False)
    # 目录句柄挂在 Deployer 实例上，用例结束对象释放时自动删除
    d._dist_tmpdir = tempfile.TemporaryDirectory(prefix="cmd_hardening_dist_")
    d.dist_dir = Path(d._dist_tmpdir.name)
    d.upload_streams = 1
    d.image_compress_level = 6
    return d


def tokens(cmd):
    return shlex.split(cmd)


def assert_token_lists(testcase, actual, expected, label):
    testcase.assertEqual(len(actual), len(expected), f"{label} 命令数量变化")
    for got, want in zip(actual, expected):
        testcase.assertEqual(tokens(got), tokens(want),
                             f"{label} 命令 token 不一致:\n新: {got}\n旧: {want}")


def run_shell_script(script: str, cwd: str, env: dict):
    path = Path(cwd) / "generated.sh"
    path.write_text(script, encoding="utf-8", newline="\n")
    # Windows 的 CreateProcess 会先搜 System32 命中 WSL bash，必须用 PATH 解析出的 Git Bash 绝对路径
    bash = shutil.which("bash")
    result = subprocess.run([bash, str(path)], cwd=cwd, env=env,
                            capture_output=True, timeout=30)
    stdout = result.stdout.decode("utf-8", errors="replace")
    stderr = result.stderr.decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(result.args, result.returncode, stdout, stderr)


def docker_shim_prefix() -> str:
    return "#!/usr/bin/env bash\nset -u\ndocker() { printf '[%s]\\n' \"$@\"; }\n"


class CommandQuoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cmd_hardening_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def _query_version_cmd(self, service_name):
        captured = []

        class _Out:
            def __init__(self):
                self.channel = mock.Mock()
                self.channel.recv_exit_status.return_value = 0

            def read(self):
                return b"registry.example.com/ns/app-api:1.0.29\n"

        class _Client:
            def set_missing_host_key_policy(self, *a):
                return None

            def exec_command(self, cmd, timeout=30):
                captured.append(cmd)
                return mock.Mock(), _Out(), mock.Mock()

            def close(self):
                return None

        with mock.patch.object(deploy_mod, "get_project_config",
                               return_value={"service_name": service_name}), \
                mock.patch.object(deploy_mod, "default_servers_file",
                                  return_value="/tmp/servers.yaml"), \
                mock.patch.object(deploy_mod, "load_yaml",
                                  return_value={"servers": [{"ip": "10.0.0.1"}]}), \
                mock.patch.object(deploy_mod, "get_ssh_config", return_value={}), \
                mock.patch.object(deploy_mod, "merge_server_ssh", return_value={}), \
                mock.patch.object(deploy_mod, "connect_ssh", return_value=None), \
                mock.patch.object(deploy_mod.paramiko, "SSHClient", _Client):
            deploy_mod.get_current_remote_version("app-api", {})
        return captured[0]

    def _hostile_names(self):
        pwn = Path(self.tmp) / "pwned"
        return [
            f"x; touch {pwn.as_posix()}; #",
            f"$(touch {pwn.as_posix()})",
            f"`touch {pwn.as_posix()}`",
            f"x'; touch {pwn.as_posix()}; #",
            "x y",
            f"x& touch {pwn.as_posix()}",
        ]

    def test_filter_context_keeps_hostile_service_in_one_token(self):
        for i, hostile in enumerate(self._hostile_names()):
            with self.subTest(service_name=hostile):
                pwn = Path(self.tmp) / f"pwned-{i}"
                hostile = hostile.replace("/pwned", f"/pwned-{i}")
                cmd = self._query_version_cmd(hostile)
                script = docker_shim_prefix() + cmd + "\n"
                result = run_shell_script(script, self.tmp, dict(os.environ))
                self.assertFalse(pwn.exists(), f"过滤器上下文发生命令注入:\n{cmd}\n{result.stdout}")
                filter_lines = [line for line in result.stdout.splitlines()
                                if line.startswith("[name=^/")]
                self.assertEqual(len(filter_lines), 1, result.stdout)
                self.assertIn(hostile, filter_lines[0])

    def test_health_filter_context_keeps_hostile_service_in_one_token(self):
        import health_check as hc
        for i, hostile in enumerate(self._hostile_names()):
            with self.subTest(service_name=hostile):
                pwn = Path(self.tmp) / f"pwned-{i}"
                hostile = hostile.replace("/pwned", f"/pwned-{i}")
                captured = []

                class _Client:
                    def exec_command(self, cmd, timeout=30):
                        captured.append(cmd)
                        out = mock.Mock()
                        out.read.return_value = b"Up 1 minute\n"
                        return mock.Mock(), out, mock.Mock()

                    def close(self):
                        return None

                with mock.patch.object(hc, "get_ssh_client", return_value=_Client()):
                    hc.check_container_running("10.0.0.1", hostile, {})
                script = docker_shim_prefix() + captured[0] + "\n"
                result = run_shell_script(script, self.tmp, dict(os.environ))
                self.assertFalse(pwn.exists(),
                                 f"健康检查过滤器发生命令注入:\n{captured[0]}\n{result.stdout}")
                filter_lines = [line for line in result.stdout.splitlines()
                                if line.startswith("[name=^")]
                self.assertEqual(len(filter_lines), 1, result.stdout)
                self.assertIn(hostile, filter_lines[0])

    def test_bypassing_validation_still_cannot_add_compose_action(self):
        pwn = Path(self.tmp) / "pwned-compose"
        d = make_deployer()
        d.service_name = f"web; touch {pwn}; #"
        d.remove_orphan_container = lambda server: None
        d.clear_project_logs = lambda server: None
        server = FakeServer()
        d.update_container(server)
        stop_cmd = [c for c in server.exec_calls if " compose " in c and " stop " in c][0]
        script = docker_shim_prefix() + stop_cmd + "\n"
        result = run_shell_script(script, self.tmp, dict(os.environ, PWN=str(pwn)))
        self.assertFalse(pwn.exists(), f"compose 参数发生命令注入:\n{stop_cmd}\n{result.stdout}")
        self.assertEqual(result.stdout.count("[web; touch"), 1, result.stdout)

    def test_password_only_on_stdin_never_command_line(self):
        d = make_deployer()
        server = FakeServer()
        d.ensure_docker_login(server)
        login_cmd = [c for c in server.exec_calls if c.startswith("docker login")][0]
        self.assertNotIn("S3cret!", login_cmd)
        self.assertEqual(server.stdin_data, ["S3cret!\n"])

    def test_bypassing_validation_version_cannot_add_action(self):
        """版本入口被绕过时，命令构造层仍必须把版本限制在单个 token 内。"""
        pwn = Path(self.tmp) / "pwned-version"
        d = make_deployer()
        d.version = f"x; touch {pwn.as_posix()}; #"
        d.proj_cfg = {"deploy_mode": "go_binary", "image_name": "app-api",
                      "runtime_config": {"app_home": "/opt/apps/app-api",
                                         "start_file": "app-api"}}
        st = GoBinaryStrategy(d)
        server = FakeServer()
        st.switch(server)
        link_cmd = [c for c in server.exec_calls if c.startswith("ln -sfn")][0]
        script = ("#!/usr/bin/env bash\nset -u\n"
                  "ln() { printf '[%s]\\n' \"$@\"; }\n"
                  "mv() { printf '[%s]\\n' \"$@\"; }\n"
                  + link_cmd + "\n")
        result = run_shell_script(script, self.tmp, dict(os.environ))
        self.assertFalse(pwn.exists(),
                         f"版本绕过入口后发生命令注入:\n{link_cmd}\n{result.stdout}")
        pwn_lines = [line for line in result.stdout.splitlines()
                     if pwn.as_posix() in line]
        self.assertEqual(len(pwn_lines), 1, result.stdout)

    def test_process_transfer_test_probe_quotes_hostile_path(self):
        """ProcessServiceStrategy.transfer 的 test -f 探针必须把远端路径引用为单 token。"""
        pwn = Path(self.tmp) / "pwned-probe"
        d = make_deployer()
        d.proj_cfg = {"deploy_mode": "go_binary", "image_name": "app-api",
                      "runtime_config": {
                          "app_home": f"/tmp/x; touch {pwn.as_posix()} #",
                          "start_file": "app-api"}}
        (d.dist_dir / "app-api-1.0.29").write_bytes(b"bin")
        st = GoBinaryStrategy(d)
        server = FakeServer()
        try:
            st.transfer(server)
        except RuntimeError:
            pass  # fake sha256 与本地不一致；本用例只关心捕获到的探针命令
        probe = [c for c in server.try_calls if c.startswith("test -f ")][0]
        script = "#!/usr/bin/env bash\nset -u\n" + probe + "\nexit 0\n"
        result = run_shell_script(script, self.tmp, dict(os.environ))
        self.assertFalse(pwn.exists(),
                         f"test -f 路径发生命令注入:\n{probe}\n{result.stdout}")
        self.assertEqual(tokens(probe),
                         ["test", "-f", st.jars_dir + "/1.0.29/app"])

    def test_build_project_rejects_version_before_any_command(self):
        """脏版本在任何本机构建命令之前被拦截。"""
        pwn = Path(self.tmp) / "pwned-build"
        dirty = f"1.0; touch {pwn.as_posix()} #"
        with mock.patch.object(build_mod, "_run_streaming") as streaming, \
                mock.patch.object(build_mod, "run_shell") as shell:
            with self.assertRaises(ValueError):
                build_mod.build_project("app-api", dirty)
        streaming.assert_not_called()
        shell.assert_not_called()
        self.assertFalse(pwn.exists())

    def test_build_services_rejects_version_before_any_command(self):
        """流水线在调用构建入口后同样不会发出任何构建命令。"""
        pwn = Path(self.tmp) / "pwned-pipeline"
        dirty = f"1.0; touch {pwn.as_posix()} #"
        with mock.patch.object(build_mod, "_run_streaming") as streaming:
            with self.assertRaises(ValueError):
                deploy_pipeline.build_services([("app-api", dirty)])
        streaming.assert_not_called()
        self.assertFalse(pwn.exists())


class VersionAllowlistTest(unittest.TestCase):
    def test_real_versions_pass(self):
        for value in ("1.0.29", "1.0.28", "20261012", "20261012-2",
                      "v1.0.0", "1.0.0+build.1", "1_0", "release-1"):
            self.assertEqual(validate_version(value, "版本号"), value)

    def test_optional_empty_value_is_allowed(self):
        self.assertEqual(validate_version("", "版本号"), "")
        self.assertIsNone(validate_version(None, "版本号"))

    def test_shell_and_path_payloads_are_rejected(self):
        bad = [
            "1.0; touch /tmp/x", "$(id)", "`id`", "1/2", "a b", "a\tb",
            "a\nb", "a\\b", "a'b", 'a"b', "a&b", "a|b", "a<b", "a>b",
            "a(b", "a)b", "-1.0.0", " 1.0.0",
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_version(value, "版本号")


class PathBoundaryTest(unittest.TestCase):
    def test_real_paths_pass(self):
        for value in (
            "/data/docker/docker-compose.yml",
            "/tmp/platform-deploy",
            "/tmp/x",
            "/data/1panel/www/sites/example.com/index",
            "/data/1panel/www/sites/example.com/backup",
            "/srv/site/index",
            "/opt/apps/app-api",
            "/data/logs",
            "/data/docker/app-api/logs",
            "/data/logs-clean",
            "/data/site dir/index",
            "/var/log/app",
            "/data//site",
            "/var/lib/docker/../data",
        ):
            with self.subTest(value=value):
                self.assertEqual(validate_remote_path(value, "路径"), value)

    def test_empty_allowed_only_for_optional_paths(self):
        self.assertEqual(validate_remote_path("", "clear_log_dir", allow_empty=True), "")
        with self.assertRaises(ValueError):
            validate_remote_path("", "site_root")

    def test_root_relative_and_critical_prefixes_rejected(self):
        bad = [
            "/", "data/logs", "./data/logs", "~/.docker",
            "/bin", "/bin/sh", "/sbin", "/usr", "/usr/local/bin",
            "/boot", "/dev", "/proc", "/sys", "/etc", "/etc/passwd",
            "/root", "/root/.ssh", "/var/lib/docker",
            "/var/lib/docker/overlay2", "/data/../etc", "/data/../../root",
            "/data/logs\nx",
            # POSIX 保留的两个前导斜杠在 Linux 上等价于单斜杠
            "//etc", "//root/x", "//var/lib/docker/y", "//bin",
            "/lib", "/lib64", "/lib/x", "/run", "/var/run",
            "/var/run/app",
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_remote_path(value, "路径")

    def test_leading_trailing_whitespace_rejected_without_silent_strip(self):
        """首尾空白必须显式拒绝，不能静默裁剪成另一个目标目录。"""
        for value in ("/data/site ", " /data/site", "/etc ", "\t/data/logs"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    validate_remote_path(value, "路径")
                self.assertIn("首尾空白", str(ctx.exception))
                self.assertNotIn("系统关键目录", str(ctx.exception))


class InitValidationOrderTest(unittest.TestCase):
    """安全校验必须先于 Nacos 客户端等外部配置初始化。"""

    CONFIG = {
        "deploy": {"remote_tmp_dir": "data/logs",
                   "docker_compose_path": "/data/docker/docker-compose.yml"},
        "registry": {"host": "registry.example.com", "namespace": "ns"},
    }

    def test_version_validation_precedes_nacos_init(self):
        with mock.patch.object(deploy_mod, "NacosClient") as nacos:
            with self.assertRaises(ValueError):
                Deployer("app-api", "1.0; touch x", config=self.CONFIG)
        nacos.assert_not_called()

    def test_path_validation_precedes_nacos_init(self):
        with mock.patch.object(deploy_mod, "get_project_config",
                               return_value={"deploy_mode": "container"}), \
                mock.patch.object(deploy_mod, "get_ssh_config", return_value={}), \
                mock.patch.object(deploy_mod, "NacosClient") as nacos:
            with self.assertRaises(ValueError) as ctx:
                Deployer("app-api", "1.0.0", config=self.CONFIG)
        self.assertIn("remote_tmp_dir", str(ctx.exception))
        nacos.assert_not_called()


class TokenCompatibilityTest(unittest.TestCase):
    """正常输入加固前后 shlex.split token 必需一致（基线是加固前工作树的人工快照）。"""

    def test_container_commands_tokens_unchanged(self):
        d = make_deployer()
        out = {}

        s = FakeServer()
        d.remove_orphan_container = lambda server: None
        d.clear_project_logs = lambda server: None
        d.update_container(s)
        out["update_container"] = list(s.exec_calls)

        s2 = FakeServer()
        d.remove_orphan_container = lambda server: None
        d.rollback_container(s2)
        out["rollback_container"] = list(s2.exec_calls)

        s3 = FakeServer()
        Deployer.remove_orphan_container(d, s3)
        out["remove_orphan"] = list(s3.exec_calls)

        s4 = FakeServer()
        d.ensure_docker_login(s4)
        out["login"] = list(s4.exec_calls)

        s5 = FakeServer()
        d._ensure_local_tar = lambda version=None: (
            Path("/tmp/app-api_1.0.29.tar.gz"), "sha256:" + "a" * 64, IMAGE)
        d._transfer_image_to_server(s5)
        out["transfer"] = list(s5.exec_calls)

        s6 = FakeServer()
        deploy_mod.RemoteServer.has_image(s6, IMAGE)
        out["has_image"] = list(s6.try_calls)

        s7 = FakeServer()
        deploy_mod.RemoteServer.image_id(s7, IMAGE)
        out["image_id"] = list(s7.exec_calls)

        for key, actual in out.items():
            with self.subTest(key=key):
                assert_token_lists(self, actual, BASELINE["container"][key], key)

    def test_static_commands_tokens_unchanged(self):
        d = make_deployer(version="20261012", previous="20261011")
        d.proj_cfg = {"deploy_mode": "static_archive", "site_root": SITE_ROOT,
                      "zip_prefix": "达人端", "build_type": "frontend",
                      "entry_file": "index.html"}
        d.env = "test"
        (d.dist_dir / "达人端-20261012.zip").write_bytes(b"zip")
        st = StaticArchiveStrategy(d)
        s = FakeServer()
        out = {}
        st.check(s)
        out["check"] = list(s.exec_calls)
        s.exec_calls.clear()
        st.transfer(s)
        out["transfer"] = list(s.exec_calls) + list(s.try_calls)
        s.exec_calls.clear()
        s.try_calls.clear()
        st.switch(s)
        out["switch"] = list(s.exec_calls)
        s.exec_calls.clear()
        st.verify(s)
        out["verify"] = list(s.exec_calls)
        s.exec_calls.clear()
        st.rollback(s)
        out["rollback"] = list(s.exec_calls)

        import deploy_strategies.static_archive as sa_mod
        query_calls = []
        for cat_body in ("20261011\n", ""):
            class _QS(FakeServer):
                def __init__(inner, *a, **k):
                    super().__init__()

                def exec(inner, cmd, timeout=60, stdin_data=None):
                    query_calls.append(cmd)
                    if cmd.startswith("cat "):
                        return cat_body
                    if cmd.startswith("ls -1t "):
                        return "达人端-20261011.zip\n"
                    return ""
            with mock.patch.object(sa_mod, "load_yaml",
                                   return_value={"servers": [{"ip": "10.0.0.1"}]}), \
                    mock.patch.object(sa_mod, "default_servers_file",
                                      return_value="/tmp/servers.yaml"), \
                    mock.patch.object(sa_mod, "get_ssh_config", return_value={}), \
                    mock.patch.object(sa_mod, "merge_server_ssh", return_value={}), \
                    mock.patch.object(deploy_mod, "RemoteServer", _QS):
                st.query_current_version()
        out["query"] = query_calls

        for key, actual in out.items():
            with self.subTest(key=key):
                assert_token_lists(self, actual, BASELINE["static"][key], key)

    def test_process_and_health_tokens_unchanged(self):
        d = make_deployer()
        d.proj_cfg = {"deploy_mode": "go_binary", "image_name": "app-api",
                      "runtime_config": {"app_home": "/opt/apps/app-api",
                                         "start_file": "app-api"}}
        (d.dist_dir / "app-api-1.0.29").write_bytes(b"bin")
        st = GoBinaryStrategy(d)
        s = FakeServer()
        try:
            st.transfer(s)
        except RuntimeError:
            pass  # 伪返回值与真实 sha256 不同，命令序列已完整捕获
        assert_token_lists(self, list(s.exec_calls) + list(s.try_calls),
                           BASELINE["process"]["transfer"], "process.transfer")

        import health_check as hc
        captured = []

        class _Out:
            def __init__(self, body):
                self._body = body

            def read(self):
                return self._body

        class _Client:
            def exec_command(self, cmd, timeout=30):
                captured.append(cmd)
                return mock.Mock(), _Out(b"Up 1 minute\n"), mock.Mock()

            def close(self):
                return None

        with mock.patch.object(hc, "get_ssh_client", return_value=_Client()):
            hc.check_container_running("10.0.0.1", SERVICE, {})
            hc.check_container_logs("10.0.0.1", SERVICE, ["ERROR"], {}, tail=100)
        assert_token_lists(self, captured, BASELINE["health"]["commands"], "health")

    def test_version_query_tokens_unchanged(self):
        captured = []

        class _Out:
            def __init__(self):
                self.channel = mock.Mock()
                self.channel.recv_exit_status.return_value = 0

            def read(self):
                return b"registry.example.com/ns/app-api:1.0.29\n"

        class _Client:
            def set_missing_host_key_policy(self, *a):
                return None

            def exec_command(self, cmd, timeout=30):
                captured.append(cmd)
                return mock.Mock(), _Out(), mock.Mock()

            def close(self):
                return None

        with mock.patch.object(deploy_mod, "get_project_config",
                               return_value={"service_name": SERVICE}), \
                mock.patch.object(deploy_mod, "default_servers_file",
                                  return_value="/tmp/servers.yaml"), \
                mock.patch.object(deploy_mod, "load_yaml",
                                  return_value={"servers": [{"ip": "10.0.0.1"}]}), \
                mock.patch.object(deploy_mod, "get_ssh_config", return_value={}), \
                mock.patch.object(deploy_mod, "merge_server_ssh", return_value={}), \
                mock.patch.object(deploy_mod, "connect_ssh", return_value=None), \
                mock.patch.object(deploy_mod.paramiko, "SSHClient", _Client):
            deploy_mod.get_current_remote_version("app-api", {})
        assert_token_lists(self, captured, BASELINE["version_query"]["query"],
                           "version_query")

    def test_space_path_is_now_a_single_token(self):
        """加固前含空格 site_root 会被拆成多个 token；加固后必须整体一个 token。"""
        d = make_deployer(version="20261012", previous="20261011")
        space_root = "/data/site dir/index"
        d.proj_cfg = {"deploy_mode": "static_archive", "site_root": space_root,
                      "zip_prefix": "达人端", "build_type": "frontend"}
        d.env = "test"
        st = StaticArchiveStrategy(d)
        s = FakeServer()
        st.check(s)
        cmd = [c for c in s.exec_calls if c.startswith("test -d ")][0]
        self.assertEqual(tokens(cmd), ["test", "-d", space_root])


class ServerEntryValidationTest(unittest.TestCase):
    """服务端入口同步拒绝非法版本，返回中文 400 且不提交任务。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cmd_hardening_app_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.db_path = os.path.join(self.tmp, "test.db")
        from webapp import db as dbm
        dbm.init_db(self.db_path)
        from webapp import create_app
        self.app = create_app(data_dir=self.tmp)
        self.app.config["DB_PATH"] = self.db_path
        self.app.config["TESTING"] = True
        with self.app.app_context():
            self.proj_id = dbm.create_record(self.db_path, "projects", dict(
                name="p1", code="p1", description="", git_org="", created_at=int(time.time())))
            self.svc_id = dbm.create_record(self.db_path, "services", dict(
                project_id=self.proj_id, name="auth", image_name="auth",
                service_name="auth", docker_context="", dockerfile="",
                build_order="[]", nacos_groups="[]", dubbo_services="[]",
                snailjob_group="", health_url="", health_port=0,
                log_error_keywords="[]", clear_log_dir="", git_repo="",
                deploy_mode="container", enabled=1))
            from werkzeug.security import generate_password_hash
            dbm.create_record(self.db_path, "users", dict(
                username="admin", password_hash=generate_password_hash("test123"),
                role="admin", must_change_password=0, enabled=1,
                created_at=int(time.time())))
        self.client = self.app.test_client()
        resp = self.client.post("/api/auth/login",
                                json={"username": "admin", "password": "test123"})
        self.headers = {"Authorization": f"Bearer {resp.get_json()['token']}"}

    def test_deploy_task_rejects_payload_version(self):
        with mock.patch("webapp.routes.deploy_routes.submit_task") as submit:
            resp = self.client.post("/api/tasks", headers=self.headers, json={
                "project_id": self.proj_id, "type": "project",
                "ref_id": self.svc_id, "env": "prod",
                "version": "1.0; touch /tmp/pwn", "previous_version": "",
            })
        self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
        self.assertIn("版本", resp.get_json()["error"])
        self.assertEqual(resp.get_json().get("code"), "invalid_version")
        submit.assert_not_called()

    def test_schedule_rejects_payload_version(self):
        resp = self.client.post("/api/deploy/schedules", headers=self.headers, json={
            "project_id": self.proj_id, "type": "once", "name": "bad",
            "ref_type": "project", "ref_id": self.svc_id, "env": "prod",
            "version": "$(id)", "schedule_at": int(time.time()) + 3600,
        })
        self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
        self.assertIn("版本", resp.get_json()["error"])
        self.assertEqual(resp.get_json().get("code"), "invalid_version")

    def test_webhook_rejects_payload_version(self):
        cfg_dir = Path(self.tmp) / "config"
        cfg_dir.mkdir()
        (cfg_dir / "deploy.yaml").write_text(
            "deploy:\n  webhook_token: test-token\n", encoding="utf-8")
        self.app.config["CONFIG_DIR"] = str(cfg_dir)
        with mock.patch("webapp.routes.deploy_enhance_routes.dbm.create_task") as create:
            resp = self.client.post(
                "/api/deploy/webhook",
                headers={"X-Webhook-Token": "test-token"},
                json={"project_id": self.proj_id, "service": "auth",
                      "version": "1.0; touch /tmp/pwn", "env": "prod"})
        self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
        self.assertIn("版本", resp.get_json()["error"])
        self.assertEqual(resp.get_json().get("code"), "invalid_version")
        create.assert_not_called()

    def _create_dirty_schedule(self, version="1.0; touch /tmp/pwn"):
        from webapp import db as dbm
        now = int(time.time())
        return dbm.create_record(self.db_path, "deploy_schedules", dict(
            project_id=self.proj_id, type="once", name="dirty",
            ref_type="project", ref_id=self.svc_id, env="prod",
            version=version, previous_version="", extra="[]",
            schedule_at=now - 1, cron_expr="",
            enabled=1, last_run_at=0, next_run_at=now - 1,
            created_by=1, created_at=now))

    def _task_count(self):
        from webapp import db as dbm
        return len(dbm.list_records(self.db_path, "tasks"))

    def test_run_schedule_rejects_stored_dirty_version_without_task(self):
        """历史脏计划手动执行时返回 400，且任务表条数不变。"""
        sid = self._create_dirty_schedule()
        before = self._task_count()
        resp = self.client.post(f"/api/deploy/schedules/{sid}/run",
                                headers=self.headers)
        self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
        self.assertIn("版本", resp.get_json()["error"])
        self.assertEqual(resp.get_json().get("code"), "invalid_version")
        self.assertEqual(self._task_count(), before)

    def test_scheduler_tick_skips_stored_dirty_version_without_task(self):
        """调度器 tick 复用同一校验，脏计划不会进入任务表。"""
        from webapp import db as dbm
        from webapp.deploy_scheduler import DeployScheduler
        sid = self._create_dirty_schedule()
        sched = dbm.get_record(self.db_path, "deploy_schedules", sid)
        before = self._task_count()
        DeployScheduler(self.db_path)._process_due_locked([sched])
        self.assertEqual(self._task_count(), before)


if __name__ == "__main__":
    unittest.main()
