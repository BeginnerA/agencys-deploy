"""派生 systemd 单元名的单点形状守卫。

守卫落在派生出口：进程族 derive_unit_name 与 WAR 的 derive_war_unit。
合法既有样本必须逐位不变；非法服务名不得静默回落为 app。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from deploy_strategies.process_config import (  # noqa: E402
    InvalidDerivedUnitName, derive_unit_name, ensure_derived_unit_name)
from deploy_strategies.tomcat_config import derive_war_unit  # noqa: E402


class DerivedUnitGuardTest(unittest.TestCase):
    def test_合法jar与进程族样本逐位不变(self):
        samples = [
            ({}, {"image_name": "img"}, "img"),
            ({}, {"service_name": "svc"}, "svc"),
            ({}, {}, "app"),
            ({"unit_name": "hqb-auth"}, {}, "hqb-auth"),
            ({"unit_name": "auth_1@x.y-z"}, {}, "auth_1@x.y-z"),
        ]
        for cfg, kwargs, expected in samples:
            self.assertEqual(
                derive_unit_name(cfg, kwargs.get("image_name", ""),
                                 kwargs.get("service_name", ""),
                                 deploy_mode="jar_service"),
                expected)

    def test_合法war样本逐位不变(self):
        samples = [
            ({}, "orders", "smartops-orders-war"),
            ({}, "orders_api", "smartops-orders_api-war"),
            ({"unit_name": "orders-war"}, "orders", "orders-war"),
            ({"unit_name": "smartops-orders-war"}, "orders",
             "smartops-orders-war"),
        ]
        for cfg, service, expected in samples:
            self.assertEqual(
                derive_unit_name(cfg, service, "",
                                 deploy_mode="war_tomcat"),
                expected)

    def test_war直接派生出口同样通过合法前缀(self):
        cfg = {"unit_name": ""}
        self.assertEqual(derive_war_unit(cfg, "orders"), "smartops-orders-war")
        cfg2 = {"unit_name": "smartops-orders-war"}
        self.assertEqual(derive_war_unit(cfg2, "ignored"),
                         "smartops-orders-war")

    def test_非法派生单元被拒并给出中文原因(self):
        bad = [
            "svc$(touch /tmp/p)",
            "svc`touch /tmp/p`",
            "svc;rm -f /tmp/p",
            "svc name",
            "svc/name",
            "svc\nname",
            "中文服务",
        ]
        for value in bad:
            with self.assertRaises(InvalidDerivedUnitName) as ctx:
                derive_unit_name({}, value, "", deploy_mode="jar_service")
            message = str(ctx.exception)
            self.assertIn("派生单元名", message)
            self.assertIn("不符合 systemd 单元字符集", message)

    def test_war非法回落同样被拒(self):
        with self.assertRaises(InvalidDerivedUnitName):
            derive_war_unit({"unit_name": ""}, "svc$(touch /tmp/p)")
        with self.assertRaises(InvalidDerivedUnitName):
            derive_unit_name({}, "", "svc$(touch /tmp/p)",
                             deploy_mode="war_tomcat")

    def test_空单元名被拒而不是回落为app(self):
        with self.assertRaises(InvalidDerivedUnitName):
            ensure_derived_unit_name("")


if __name__ == "__main__":
    unittest.main()
