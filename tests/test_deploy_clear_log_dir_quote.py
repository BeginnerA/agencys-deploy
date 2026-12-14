"""deploy.py 启动前清空 clear_log_dir：路径必须整体作为单个 shell 参数"""
import shlex
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from deploy import Deployer


class ClearLogDirQuoteTest(unittest.TestCase):
    def test_special_chars_stay_inside_quotes(self):
        log_dir = "/data/logs; touch /tmp/pwned $(id) `id` 'q' \"d\""
        deployer = Deployer.__new__(Deployer)
        deployer.proj_cfg = {"clear_log_dir": log_dir}
        calls = []

        class Server:
            host = "10.0.0.1"

            def try_exec(self, cmd, timeout=60):
                calls.append(cmd)
                return True

        deployer.clear_project_logs(Server())
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        quoted = shlex.quote(log_dir)
        self.assertIn(quoted, cmd)
        self.assertTrue(quoted.startswith("'") and quoted.endswith("'"))
        tokens = shlex.split(cmd)
        self.assertEqual(tokens.count(log_dir), 2)
        self.assertEqual(tokens[:4], ["if", "[", "-d", log_dir])
        for token in ("touch", "$(id)", "`id`"):
            self.assertNotIn(token, tokens, tokens)


if __name__ == "__main__":
    unittest.main()
