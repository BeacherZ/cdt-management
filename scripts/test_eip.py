#!/usr/bin/env python3
"""IP 切换、恢复、互斥和 VPC/DDNS 请求测试。无需云端凭据。"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.TemporaryDirectory(prefix="cdt-eip-")
os.environ["CDT_DATA_DIR"] = _TMP.name
os.environ["CDT_DRY_RUN"] = "1"
os.environ["CDT_MOCK_OP_DELAY"] = "0"

from _shift_slots import pair as _pair  # noqa: E402
from app import aliyun, balance, db, ddns, dns, eip, messages, notify, repo, settings, shift  # noqa: E402

db.init_db()


class Interrupted(BaseException):
    """模拟进程停在云端写成功与 SQLite 落库的边界。"""


class EIPReplacement(unittest.TestCase):
    def setUp(self):
        for table in (
            "mock_eip_resources", "eip_replacements", "events", "dns_records", "flags",
            "shift_runs", "shift_members", "shift_groups", "balance_members", "balance_state",
            "balance_groups", "keepalives", "servers",
        ):
            db.execute(f"DELETE FROM {table}")
        aliyun._MOCK.clear()
        repo.set_settings({"ddns_enabled": "1", "ddns_records": "[]", "ddns_record": ""})
        self.enterContext(patch.object(eip, "POLL_INTERVAL", 0.002))
        self.enterContext(patch.object(eip, "POLL_TIMEOUT", 0.075))
        self.enterContext(patch.object(aliyun, "_vpc_eip_request", side_effect=AssertionError("real VPC API")))
        self.server_id, self.account, self.old = self.make_server("primary")
        self.reviewed = eip.preview(self.server_id, force=True)["confirmation"]

    def make_server(self, label):
        server_id = repo.upsert_server({
            "label": label, "instance_id": f"i-{label}", "region_id": "ap-northeast-1",
            "access_key_id": "fake-access-key", "access_key_secret": "fake-secret",
        })
        account = repo.get_server(server_id, decrypt_secret=True)
        aliyun._mock_set(account, status="Running", stopped_mode="")
        info = aliyun.get_instance(account)
        repo.update_server_runtime(server_id, status="Running", public_ip=info.public_ip)
        return server_id, account, info

    def bind(self, name, kind=dns.TARGET_SERVER, target=None, ip=None):
        repo.ensure_dns_record(name)
        repo.bind_dns_record(name, kind, target or self.server_id)
        repo.set_dns_state(name, ip or self.old.public_ip, ddns.STATUS_SYNCED)
        settings_map = repo.get_settings()
        repo.set_settings({"ddns_records": json.dumps([*ddns.records(settings_map), name])})

    def submit(self, request_id=None, *, keep_old=False):
        return eip.enqueue(
            self.server_id, request_id or uuid.uuid4().hex, self.old.public_ip, self.reviewed,
            keep_old=keep_old,
        )

    def drain(self):
        """把后台状态机推到收尾（每次 process_one 推进一个阶段）。"""
        for _ in range(40):
            if not eip.process_one():
                break
            current = self.current()
            if current and not current["pending"]:
                break
        return self.current()

    def submit_current(self, server_id):
        plan = eip.preview(server_id, force=True)
        return eip.enqueue(server_id, uuid.uuid4().hex, plan["old_ip"], plan["confirmation"])

    def reload_worker(self):
        aliyun._MOCK.clear()
        db.connect().close()
        del db._local.conn

    def current(self):
        return eip.status(self.server_id)

    def assert_old_intact(self):
        self.assertEqual(aliyun.get_instance(self.account).eip_id, self.old.eip_id)
        self.assertEqual(repo.get_server(self.server_id)["public_ip"], self.old.public_ip)
        self.assertEqual(len(aliyun._mock_eips(self.account)), 1)

    def prepare_package(self):
        package_id = "cbwp-mock-2000"
        resources = aliyun._mock_eips(self.account)
        resources[self.old.eip_id].update(
            Bandwidth="2000", EipBandwidth="200", BandwidthPackageId=package_id,
            BandwidthPackageType="CommonBandwidthPackage", BandwidthPackageBandwidth="2000",
        )
        aliyun._store_mock_eips(self.account, resources)
        self.reviewed = eip.preview(self.server_id, force=True)["confirmation"]
        self.assertTrue(self.reviewed)
        return package_id

    def test_success_idempotent_and_waits_for_cloud_before_releasing(self):
        self.bind("live.example.com")
        self.bind("external.example.com", ip="1.1.1.1")
        steps = []
        real_describe = aliyun.describe_eip
        real_release = aliyun.release_eip
        real_allocate = aliyun.allocate_eip

        def describe(*args, **kwargs):
            row = real_describe(*args, **kwargs)
            if row:
                steps.append(row["Status"])
            return row

        def release(account, allocation_id):
            self.assertEqual(allocation_id, self.old.eip_id)
            current = aliyun.get_instance(account)
            self.assertNotEqual(current.eip_id, self.old.eip_id)
            self.assertEqual(repo.get_dns_record("live.example.com")["last_ip"], current.public_ip)
            self.assertEqual(repo.get_dns_record("external.example.com")["last_ip"], "1.1.1.1")
            return real_release(account, allocation_id)

        def allocate(account, profile, name, token):
            self.assertEqual(profile, {
                "Bandwidth": "200", "ISP": "BGP", "Netmode": "public",
                "InstanceChargeType": "PostPaid", "InternetChargeType": "PayByTraffic",
            })
            self.assertEqual(name, f"cdt-eip-{token}")
            return real_allocate(account, profile, name, token)

        self.enterContext(patch.object(settings, "MOCK_OP_DELAY", 0.015))
        self.enterContext(patch.object(aliyun, "describe_eip", side_effect=describe))
        self.enterContext(patch.object(aliyun, "release_eip", side_effect=release))
        allocations = self.enterContext(patch.object(aliyun, "allocate_eip", side_effect=allocate))
        request_id = uuid.uuid4().hex
        first = self.submit(request_id)
        self.assertEqual(self.submit()["event"]["id"], first["event"]["id"])
        with patch.object(notify, "send_all", return_value={"bark": "ok"}):
            self.assertTrue(eip.process_one())
        result = self.current()
        self.assertEqual(self.submit(request_id), result)
        self.assertEqual(result["event"]["status"], "done")
        self.assertFalse(result["pending"])
        self.assertEqual(result["new_ip"], repo.get_server(self.server_id)["public_ip"])
        self.assertIn("Unassociating", steps)
        self.assertIn("Associating", steps)
        self.assertIn("Releasing", steps)
        self.assertTrue(all(event["kind"] == eip.KIND for event in repo.list_events()))
        allocations.assert_called_once()
        self.reload_worker()
        self.assertEqual(aliyun.get_instance(self.account).public_ip, result["new_ip"])

    def test_unsupported_eip_and_stale_confirmation_never_allocate(self):
        resources = aliyun._mock_eips(self.account)
        old = resources[self.old.eip_id]
        allocate = self.enterContext(patch.object(aliyun, "allocate_eip"))
        for key, value in (
            ("BandwidthPackageId", "cbwp-fake"), ("ChargeType", "PrePaid"),
            ("InternetChargeType", "PayByBandwidth"), ("DeletionProtection", True),
        ):
            with self.subTest(field=key):
                orig = old.get(key)
                old[key] = value
                self.submit()
                eip.process_one()
                self.assertEqual(self.current()["event"]["status"], "error")
                old[key] = orig
        eip.enqueue(self.server_id, uuid.uuid4().hex, "1.1.1.1", self.reviewed)
        eip.process_one()
        self.assertIn("公网 IP 已变化", self.current()["event"]["detail"])
        allocate.assert_not_called()
        self.assert_old_intact()

    def test_preview_reports_shared_and_independent_bandwidth_without_enqueuing(self):
        plan = eip.preview(self.server_id)
        self.assertEqual(plan["old_ip"], self.old.public_ip)
        self.assertEqual(plan["fields"]["峰值带宽"], "200 Mbps")
        self.assertEqual(plan["fields"]["线路"], "BGP")
        self.assertEqual(plan["fields"]["公网计费"], "按流量")
        self.assertEqual(plan["fields"]["共享带宽包"], "未加入")
        self.assertEqual(plan["fields"]["共享带宽包带宽"], "—")
        # 核对配置固定 12 项，两列正好 6 行；顺序按「身份 → 地域 → 网络 → 计费 → 带宽 → 归属」
        self.assertEqual(len(plan["fields"]), 12)
        self.assertEqual(
            list(plan["fields"]),
            [
                "IP 资源 ID", "资源组", "地域", "线路", "网络类型", "绑定模式",
                "付费方式", "公网计费", "峰值带宽", "EIP 独立带宽", "共享带宽包", "共享带宽包带宽",
            ],
        )
        self.assertEqual(plan["fields"]["EIP 独立带宽"], "200 Mbps")
        self.assertEqual(plan["confirmation"], self.reviewed)
        with self.assertRaisesRegex(ValueError, "确认当前 IP 配置"):
            eip.enqueue(self.server_id, uuid.uuid4().hex, self.old.public_ip)
        package_id = self.prepare_package()
        shared = eip.preview(self.server_id, force=True)
        self.assertEqual(shared["bandwidth_package_id"], package_id)
        self.assertEqual(shared["fields"]["共享带宽包"], package_id)
        # 两行带宽都读旧 IP：峰值是包带宽，独立带宽是这条 IP 自己的（新 IP 按它申请）
        self.assertEqual(shared["fields"]["共享带宽包带宽"], "2000 Mbps")
        self.assertEqual(shared["fields"]["峰值带宽"], "2000 Mbps")
        self.assertEqual(shared["fields"]["EIP 独立带宽"], "200 Mbps")
        # 包内也是 12 项，不能因为多了包的信息就多出一行落单
        self.assertEqual(len(shared["fields"]), 12)
        self.assertEqual(shared["confirmation"], self.reviewed)
        # 预览只打一次阿里云接口：连带宽包详情都不查，包级计费不显示也不影响确认值
        with patch.object(
            aliyun, "describe_bandwidth_package", side_effect=AssertionError("预览不该查带宽包"),
        ):
            self.assertEqual(eip.preview(self.server_id, force=True)["confirmation"], self.reviewed)
        aliyun._mock_eips(self.account)[self.old.eip_id]["SecondLimited"] = True
        limited = eip.preview(self.server_id, force=True)
        self.assertIn("二级限速", limited["problem"])
        self.assertEqual(limited["confirmation"], "")
        self.assertEqual(repo.list_events(), [])
        self.assertFalse(eip.process_one())
        self.assert_old_intact()

    def test_preview_makes_a_single_cloud_call(self):
        """502 的根因是串行多次调用把请求拖长：预览只许打一次阿里云接口。"""
        with patch.object(aliyun, "get_instance", side_effect=AssertionError("预览不该查实例")), \
             patch.object(aliyun, "describe_bandwidth_package", side_effect=AssertionError("预览不该查带宽包")), \
             patch.object(aliyun, "describe_eip", side_effect=AssertionError("预览不该按 ID 查")):
            plan = eip.preview(self.server_id, force=True)
        self.assertTrue(plan["confirmation"])
        self.assertEqual(plan["problem"], "")

    def test_preview_uses_short_timeout_and_never_raises(self):
        """单次 6 秒超时；超时也返回 200 + problem，不抛异常给 HTTP 层。"""
        calls = []

        def slow(account, ip, *, timeout=None):
            calls.append(timeout)
            raise aliyun.EIPRequestError("SDK.ReadTimeout: 请求超时")

        with patch.object(aliyun, "describe_eip_address", side_effect=slow):
            result = eip.preview(self.server_id, force=True)
        self.assertEqual(calls, [eip.PREVIEW_TIMEOUT])
        self.assertIn("查询 IP 配置失败", result["problem"])
        self.assertEqual(result["confirmation"], "")
        self.assertEqual(result["fields"], {})

    def test_preview_uses_cache_unless_forced(self):
        """60 秒缓存：重复打开弹窗不重复打阿里云，点「重新查询」才强制刷新。"""
        with patch.object(aliyun, "describe_eip_address", wraps=aliyun.describe_eip_address) as described:
            eip.preview(self.server_id, force=True)
            eip.preview(self.server_id)
            self.assertEqual(described.call_count, 1)
            eip.preview(self.server_id, force=True)
            self.assertEqual(described.call_count, 2)

    def test_shared_package_is_joined_before_detach_and_old_member_leaves_after_dns(self):
        package_id = self.prepare_package()
        self.bind("live.example.com")
        commands = []
        real_allocate = aliyun.allocate_eip
        real_add = aliyun.add_bandwidth_package_ip
        real_detach = aliyun.unassociate_eip
        real_remove = aliyun.remove_bandwidth_package_ip
        real_release = aliyun.release_eip
        new_id = ""

        def allocate(account, profile, name, token):
            nonlocal new_id
            # 新 IP 照旧 IP 的模板：独立带宽 = 旧 IP 自己的 200M（不是包带宽 2000M）
            self.assertEqual(profile["Bandwidth"], "200")
            commands.append("allocate")
            new_id = real_allocate(account, profile, name, token)
            return new_id

        def add(account, selected_package, allocation_id, token):
            self.assertEqual((selected_package, allocation_id), (package_id, new_id))
            self.assertEqual(aliyun.get_instance(account).eip_id, self.old.eip_id)
            commands.append("join")
            real_add(account, selected_package, allocation_id, token)
            raise aliyun.EIPRequestError("模拟加包请求超时", uncertain=True)

        def detach(account, allocation_id, token):
            package = aliyun.describe_bandwidth_package(account, package_id)
            self.assertEqual(eip._package_member(package, new_id)["BandwidthPackageIpRelationStatus"], "BINDED")
            self.assertEqual(allocation_id, self.old.eip_id)
            commands.append("detach")
            real_detach(account, allocation_id, token)

        def remove(account, selected_package, allocation_id, token):
            self.assertEqual((selected_package, allocation_id), (package_id, self.old.eip_id))
            self.assertEqual(aliyun.get_instance(account).eip_id, new_id)
            self.assertEqual(repo.get_dns_record("live.example.com")["last_ip"], self.current()["new_ip"])
            commands.append("leave")
            real_remove(account, selected_package, allocation_id, token)

        def release(account, allocation_id):
            package = aliyun.describe_bandwidth_package(account, package_id)
            self.assertIsNone(eip._package_member(package, allocation_id))
            commands.append("release")
            real_release(account, allocation_id)

        self.enterContext(patch.object(settings, "MOCK_OP_DELAY", 0.012))
        for method, implementation in (
            ("allocate_eip", allocate), ("add_bandwidth_package_ip", add),
            ("unassociate_eip", detach), ("remove_bandwidth_package_ip", remove), ("release_eip", release),
        ):
            self.enterContext(patch.object(aliyun, method, side_effect=implementation))
        self.submit()
        eip.process_one()
        self.assertEqual(commands, ["allocate", "join", "detach", "leave", "release"])
        self.assertEqual(self.current()["event"]["status"], "done")
        self.reload_worker()
        new = aliyun.describe_eip(self.account, allocation_id=new_id)
        self.assertEqual(new["BandwidthPackageId"], package_id)
        # 入包后峰值 = 包带宽；mock 把申请时的独立带宽记成包内限速，
        # 真实阿里云未设二级限速时 EipBandwidth 为空，这里不校验具体值。
        self.assertEqual(new["Bandwidth"], "2000")
        self.assertEqual(aliyun.describe_bandwidth_package(self.account, package_id)["Bandwidth"], "2000")

    def test_full_package_leaves_original_eip_bound_and_releases_unjoined_eip(self):
        package_id = self.prepare_package()
        with patch.object(aliyun, "add_bandwidth_package_ip", side_effect=aliyun.EIPRequestError(
            "共享带宽包名额不足", uncertain=False,
        )), patch.object(aliyun, "unassociate_eip") as detach:
            self.submit()
            eip.process_one()
        detach.assert_not_called()
        self.assertIn("名额不足", self.current()["event"]["detail"])
        self.assert_old_intact()
        self.assertEqual(aliyun.describe_eip(self.account, allocation_id=self.old.eip_id)["BandwidthPackageId"], package_id)

    def test_shared_package_bandwidth_change_keeps_confirmation_valid(self):
        """包内 IP 的 Bandwidth 是包带宽的投影：变了也不影响申请规格，不用重新确认。

        换 IP 时不调包带宽，新 IP 按旧 IP 自己的 EipBandwidth 申请、入包后峰值自然等于包带宽。
        """
        package_id = self.prepare_package()
        self.submit()
        aliyun._mock_eips(self.account)[self.old.eip_id]["Bandwidth"] = "1000"
        self.assertTrue(eip.process_one())
        self.assertFalse(self.current()["pending"])
        new = aliyun.get_instance(self.account)
        self.assertNotEqual(new.eip_id, self.old.eip_id)
        row = aliyun.describe_eip(self.account, allocation_id=new.eip_id)
        self.assertEqual(row["BandwidthPackageId"], package_id)
        # 包带宽没被改动过
        self.assertEqual(aliyun.describe_bandwidth_package(self.account, package_id)["Bandwidth"], "2000")

    def test_shared_package_billing_change_keeps_confirmation_valid(self):
        """确认值只覆盖「实例 + AK + 当前 IP」，带宽包实时状态不进确认值。

        预览为了快不查带宽包详情，如果确认值里掺了包级计费，执行时重算必然对不上，
        用户会永远看到「配置已变化」。
        """
        package_id = self.prepare_package()
        self.submit()
        aliyun._mock_eips(self.account)[self.old.eip_id]["_package_charge_type"] = "PayByBandwidth"
        self.assertTrue(eip.process_one())
        self.assertFalse(self.current()["pending"])
        # 换完的新 IP 仍在原共享带宽包里
        new = aliyun.get_instance(self.account)
        self.assertNotEqual(new.eip_id, self.old.eip_id)
        self.assertEqual(
            aliyun.describe_eip(self.account, allocation_id=new.eip_id)["BandwidthPackageId"], package_id,
        )

    def test_changed_eip_bandwidth_requires_new_confirmation(self):
        """独立 IP 的带宽变了就必须重新确认，否则会按新带宽的价钱换。"""
        self.submit()
        aliyun._mock_eips(self.account)[self.old.eip_id]["Bandwidth"] = "500"
        with patch.object(aliyun, "allocate_eip") as allocate:
            eip.process_one()
        self.assertIn("配置已变化", self.current()["event"]["detail"])
        allocate.assert_not_called()
        self.assert_old_intact()

    def test_shared_dns_failure_keeps_new_binding_and_removes_old_from_package(self):
        package_id = self.prepare_package()
        self.bind("live.example.com")
        real_remove = aliyun.remove_bandwidth_package_ip

        def remove(account, selected_package, allocation_id, token):
            self.assertEqual(allocation_id, self.old.eip_id)
            new = aliyun.get_instance(account)
            self.assertNotEqual(new.eip_id, self.old.eip_id)
            self.assertEqual(aliyun.describe_eip(account, allocation_id=new.eip_id)["BandwidthPackageId"], package_id)
            return real_remove(account, selected_package, allocation_id, token)

        with patch.object(ddns, "move_ip", side_effect=ValueError("模拟 DNS 切换失败")), patch.object(
            aliyun, "remove_bandwidth_package_ip", side_effect=remove,
        ) as remove_old:
            self.submit()
            eip.process_one()
        remove_old.assert_called_once()
        result = self.current()
        self.assertEqual(result["event"]["status"], "done")
        self.assertEqual(result["event"]["level"], "warning")
        self.assertIn("模拟 DNS 切换失败", result["warning"])
        self.assertEqual(aliyun.get_instance(self.account).public_ip, result["new_ip"])
        self.assertIsNone(aliyun.describe_eip(self.account, allocation_id=self.old.eip_id))

    def test_restart_during_package_join_cleans_up_new_eip(self):
        self.prepare_package()
        real_add = aliyun.add_bandwidth_package_ip

        def interrupt(*args):
            real_add(*args)
            raise Interrupted

        with patch.object(aliyun, "add_bandwidth_package_ip", side_effect=interrupt):
            self.submit()
            with self.assertRaises(Interrupted):
                eip.process_one()
        self.reload_worker()
        eip.process_one()
        self.assertEqual(self.current()["event"]["status"], "error")
        self.assertIn("运行中断", self.current()["event"]["detail"])
        self.assert_old_intact()

    def test_late_package_join_is_not_released_until_membership_is_resolved(self):
        package_id = self.prepare_package()
        real_add = aliyun.add_bandwidth_package_ip

        def delayed(*args):
            with patch.object(settings, "MOCK_OP_DELAY", 30):
                real_add(*args)
            raise aliyun.EIPRequestError("模拟加包请求超时", uncertain=True)

        with patch.object(aliyun, "add_bandwidth_package_ip", side_effect=delayed), patch.object(
            aliyun, "release_eip",
        ) as release:
            self.submit()
            eip.process_one()
        release.assert_not_called()
        self.assertTrue(self.current()["pending"])
        resources = aliyun._mock_eips(self.account)
        new = next(row for aid, row in resources.items() if aid != self.old.eip_id)
        self.assertEqual(new["BandwidthPackageId"], package_id)
        new["_package_until"] = 0
        db.execute("UPDATE eip_replacements SET retry_at=0")
        eip.process_one()
        self.assertFalse(self.current()["pending"])
        self.assert_old_intact()

    def test_old_package_remove_failure_warns_without_undoing_success(self):
        package_id = self.prepare_package()
        self.bind("live.example.com")
        with patch.object(aliyun, "remove_bandwidth_package_ip", side_effect=aliyun.EIPRequestError(
            "模拟没有移出共享带宽包权限", uncertain=False,
        )):
            self.submit()
            eip.process_one()
        result = self.current()
        self.assertEqual(result["event"]["status"], "done")
        self.assertIn("没有移出共享带宽包权限", result["warning"])
        self.assertTrue(result["pending"])
        self.assertEqual(aliyun.get_instance(self.account).public_ip, result["new_ip"])
        self.assertEqual(aliyun.describe_eip(self.account, allocation_id=self.old.eip_id)["BandwidthPackageId"], package_id)
        db.execute("UPDATE eip_replacements SET retry_at=0")
        eip.process_one()
        self.assertFalse(self.current()["pending"])
        self.assertEqual(repo.get_dns_record("live.example.com")["last_ip"], result["new_ip"])
        self.assertIsNone(aliyun.describe_eip(self.account, allocation_id=self.old.eip_id))

    def test_changed_reviewed_configuration_prevents_allocation(self):
        self.submit()
        aliyun._mock_eips(self.account)[self.old.eip_id]["Bandwidth"] = "400"
        with patch.object(aliyun, "allocate_eip") as allocate:
            eip.process_one()
        self.assertIn("IP 配置已变化", self.current()["event"]["detail"])
        allocate.assert_not_called()
        self.assert_old_intact()

    def test_changed_old_configuration_after_allocation_prevents_detaching(self):
        real_allocate = aliyun.allocate_eip

        def allocate(*args):
            allocation_id = real_allocate(*args)
            aliyun._mock_eips(self.account)[self.old.eip_id]["ISP"] = "BGP_PRO"
            return allocation_id

        self.submit()
        with patch.object(aliyun, "allocate_eip", side_effect=allocate), patch.object(aliyun, "unassociate_eip") as detach:
            eip.process_one()
        detach.assert_not_called()
        self.assertIn("旧 IP 配置已变化", self.current()["event"]["detail"])
        self.assert_old_intact()

    def test_fixed_ip_and_explicit_allocation_rejection(self):
        allocate = self.enterContext(patch.object(
            aliyun, "allocate_eip", side_effect=aliyun.EIPRequestError("配额不足", uncertain=False),
        ))
        with patch.object(aliyun, "get_instance", return_value=aliyun.InstanceInfo(
            "Running", "", self.old.public_ip, self.old.region_id,
        )):
            self.submit()
            eip.process_one()
        self.assertIn("固定公网 IP", self.current()["event"]["detail"])
        allocate.assert_not_called()
        self.submit()
        eip.process_one()
        self.assertIn("配额不足", self.current()["event"]["detail"])
        self.assert_old_intact()
        allocate.assert_called_once()

    def test_timeout_after_applied_allocate_detach_attach_and_release(self):
        def timeout_after(func):
            def update(*args):
                func(*args)
                raise aliyun.EIPRequestError("网络超时")
            return update

        allocate = self.enterContext(patch.object(aliyun, "allocate_eip", side_effect=timeout_after(aliyun.allocate_eip)))
        for method in ("unassociate_eip", "associate_eip", "release_eip"):
            self.enterContext(patch.object(aliyun, method, side_effect=timeout_after(getattr(aliyun, method))))
        self.submit()
        eip.process_one()
        allocate.assert_called_once()
        self.assertEqual(self.current()["event"]["status"], "done")
        self.assertEqual(len(aliyun._mock_eips(self.account)), 1)

    def test_timeout_without_allocation_keeps_old_and_retries_lookup_only(self):
        allocate = self.enterContext(patch.object(
            aliyun, "allocate_eip", side_effect=aliyun.EIPRequestError("网络超时"),
        ))
        self.submit()
        eip.process_one()
        self.assertIn("延迟创建", self.current()["warning"])
        self.assert_old_intact()
        db.execute("UPDATE eip_replacements SET retry_at=0")
        with patch.object(eip, "ALLOCATION_LOOKUP_WINDOW", 0):
            eip.process_one()
        self.assertEqual(self.current()["event"]["status"], "error")
        self.assertFalse(self.current()["pending"])
        allocate.assert_called_once()
        self.assert_old_intact()

    def test_attach_rejection_restores_old_and_cleans_new(self):
        real_associate = aliyun.associate_eip

        def associate(account, allocation_id, token):
            if allocation_id != self.old.eip_id:
                raise aliyun.EIPRequestError("新 IP 绑定被拒绝", uncertain=False)
            return real_associate(account, allocation_id, token)

        self.enterContext(patch.object(aliyun, "associate_eip", side_effect=associate))
        self.submit()
        eip.process_one()
        detail = self.current()["event"]["detail"]
        self.assertIn("已恢复旧 IP", detail, detail)
        self.assertEqual(self.current()["event"]["status"], "error")
        self.assert_old_intact()

    def test_late_detach_is_recovered_after_the_confirmation_timeout(self):
        real_unassociate = aliyun.unassociate_eip
        self.enterContext(patch.object(settings, "MOCK_OP_DELAY", 0.15))

        def detach(*args):
            real_unassociate(*args)
            raise aliyun.EIPRequestError("解绑请求超时")

        with patch.object(aliyun, "unassociate_eip", side_effect=detach):
            self.submit()
            eip.process_one()
        self.assertIn("恢复尚未确认", self.current()["warning"])
        self.assertIn(self.server_id, eip.pending_ids(critical=True))
        self.assertEqual(len(aliyun._mock_eips(self.account)), 2)
        # 模拟云端在本次轮询超时后才完成解绑。
        aliyun._mock_eips(self.account)[self.old.eip_id]["_until"] = 0
        db.execute("UPDATE eip_replacements SET retry_at=0")
        with patch.object(settings, "MOCK_OP_DELAY", 0):
            eip.process_one()
        self.assertEqual(self.current()["event"]["status"], "error")
        self.assert_old_intact()

    def test_dns_lookup_and_write_failures_allow_other_domains_and_old_release(self):
        names = ("a.example.com", "b.example.com", "c.example.com")
        for name in names:
            self.bind(name)
        old = self.old.public_ip
        real_snapshot = ddns.snapshot_ip

        def snapshot(config, name, cached):
            self.assertNotEqual(aliyun.get_instance(self.account).eip_id, self.old.eip_id)
            if name == names[0]:
                raise ValueError("无法读取 A 记录")
            return real_snapshot(config, name, cached)

        def move(_config, record, previous, ip, _mock_ip):
            self.assertEqual(previous, old)
            if record["name"] == names[1]:
                raise ValueError("写入未确认")
            return ip

        self.enterContext(patch.object(ddns, "snapshot_ip", side_effect=snapshot))
        self.enterContext(patch.object(ddns, "move_ip", side_effect=move))
        sent = self.enterContext(patch.object(eip, "_notify"))
        self.submit()
        eip.process_one()
        result = self.current()
        self.assertEqual(result["event"]["status"], "done")
        self.assertEqual(result["event"]["level"], "warning")
        steps = "\n".join(step["text"] for step in result["event"]["progress"])
        self.assertIn(f"DDNS 更新失败 {names[0]}：无法读取 A 记录", steps)
        self.assertIn(f"DDNS 更新失败 {names[1]}：写入未确认", steps)
        self.assertIn(f"已更新 DNS {names[2]}", steps)
        self.assertIn("旧 IP 已释放", steps)
        sent.assert_called_once()
        self.assertIn("DDNS 更新失败", sent.call_args.args[2])
        for name in names[:2]:
            self.assertEqual(repo.get_dns_record(name)["last_ip"], old)
            self.assertEqual(repo.get_dns_record(name)["last_status"], ddns.STATUS_UPDATE_FAILED)
        self.assertEqual(repo.get_dns_record(names[2])["last_ip"], result["new_ip"])
        self.assertEqual(aliyun.get_instance(self.account).public_ip, result["new_ip"])
        self.assertIsNone(aliyun.describe_eip(self.account, allocation_id=self.old.eip_id))

    def test_shift_and_balance_domains_only_follow_the_current_server(self):
        for kind in (dns.TARGET_GROUP, dns.TARGET_BALANCE):
            with self.subTest(kind=kind):
                duty_id, _, duty = self.make_server(f"duty-{kind}")
                standby_id, standby, standby_old = self.make_server(f"standby-{kind}")
                payload = {
                    "name": f"group-{kind}", "enabled": True, "members": [
                        *_pair(duty_id, standby_id),
                    ],
                }
                if kind == dns.TARGET_GROUP:
                    group_id = repo.upsert_group(payload)
                    db.execute("UPDATE shift_groups SET anchor_at=? WHERE id=?", (int(time.time()) - 60, group_id))
                else:
                    group_id = repo.upsert_balance_group(payload)
                    repo.upsert_balance_state(group_id, duty_server_id=duty_id)
                domain = f"{kind}.example.com"
                self.bind(domain, kind, group_id, duty.public_ip)
                self.submit_current(standby_id)
                eip.process_one()
                self.assertNotEqual(aliyun.get_instance(standby).public_ip, standby_old.public_ip)
                self.assertEqual(repo.get_dns_record(domain)["last_ip"], duty.public_ip)
                self.submit_current(duty_id)
                eip.process_one()
                self.assertEqual(repo.get_dns_record(domain)["last_ip"], eip.status(duty_id)["new_ip"])

    def test_old_release_failure_is_warning_and_retries_without_rollback(self):
        self.bind("live.example.com")
        with patch.object(aliyun, "release_eip", side_effect=aliyun.EIPRequestError("无释放权限", uncertain=False)):
            self.submit()
            eip.process_one()
        result = self.current()
        new_ip = result["new_ip"]
        self.assertTrue(result["pending"])
        self.assertEqual(result["event"]["status"], "done")
        self.assertEqual(result["event"]["level"], "warning")
        self.assertIn("无释放权限", result["warning"])
        self.assertNotIn(self.server_id, eip.pending_ids(critical=True))
        self.assertEqual(self.submit()["event"]["id"], result["event"]["id"])
        db.execute("UPDATE eip_replacements SET retry_at=0")
        eip.process_one()
        self.assertFalse(self.current()["pending"])
        self.assertEqual(aliyun.get_instance(self.account).public_ip, new_ip)
        self.assertEqual(repo.get_dns_record("live.example.com")["last_ip"], new_ip)
        self.assertEqual(len(aliyun._mock_eips(self.account)), 1)

    def test_restart_after_allocate_before_allocation_id_is_persisted(self):
        real_allocate = aliyun.allocate_eip

        def interrupt(*args):
            real_allocate(*args)
            raise Interrupted

        with patch.object(aliyun, "allocate_eip", side_effect=interrupt):
            self.submit()
            with self.assertRaises(Interrupted):
                eip.process_one()
        self.reload_worker()
        self.assertTrue(eip.process_one())
        self.assertEqual(self.current()["event"]["status"], "error")
        self.assertIn("运行中断", self.current()["event"]["detail"])
        self.assert_old_intact()

    def test_restart_after_dns_write_resumes_with_new_binding(self):
        self.bind("live.example.com")
        real_move = eip._move_dns

        def interrupt(*args, **kwargs):
            real_move(*args, **kwargs)
            raise Interrupted

        with patch.object(eip, "_move_dns", side_effect=interrupt):
            self.submit()
            with self.assertRaises(Interrupted):
                eip.process_one()
        self.reload_worker()
        self.assertTrue(eip.process_one())
        result = self.current()
        self.assertEqual(result["event"]["status"], "done")
        self.assertEqual(repo.get_dns_record("live.example.com")["last_ip"], result["new_ip"])
        self.assertEqual(aliyun.get_instance(self.account).public_ip, result["new_ip"])
        self.assertIsNone(aliyun.describe_eip(self.account, allocation_id=self.old.eip_id))

    def test_old_release_retry_preserves_dns_warning(self):
        self.bind("live.example.com")
        with (
            patch.object(ddns, "snapshot_ip", side_effect=ValueError("A 记录读取失败")),
            patch.object(aliyun, "release_eip", side_effect=aliyun.EIPRequestError("释放失败", uncertain=False)),
        ):
            self.submit()
            eip.process_one()
        self.assertIn("释放未确认", self.current()["warning"])
        self.assertIn("A 记录读取失败", self.current()["warning"])
        db.execute("UPDATE eip_replacements SET retry_at=0")
        self.assertTrue(eip.process_one())
        result = self.current()
        self.assertFalse(result["pending"])
        self.assertEqual(result["event"]["level"], "warning")
        self.assertIn("A 记录读取失败", result["event"]["detail"])
        self.assertNotIn("释放未确认", result["warning"])

    def test_restart_after_commit_only_releases_old(self):
        self.bind("live.example.com")
        with patch.object(aliyun, "release_eip", side_effect=Interrupted):
            self.submit()
            with self.assertRaises(Interrupted):
                eip.process_one()
        self.reload_worker()
        self.assertTrue(eip.process_one())
        result = self.current()
        self.assertEqual(result["event"]["status"], "done")
        self.assertEqual(aliyun.get_instance(self.account).public_ip, result["new_ip"])
        self.assertEqual(repo.get_dns_record("live.example.com")["last_ip"], result["new_ip"])
        self.assertEqual(len(aliyun._mock_eips(self.account)), 1)

    def test_gate_and_pending_operation_block_automation_for_affected_instance(self):
        other_id, _, _ = self.make_server("other")
        self.bind("shared.example.com", ip="1.1.1.1")
        self.submit()
        with eip.shared() as allowed:
            self.assertTrue(allowed)
            self.assertFalse(eip.process_one())
        real_allocate = aliyun.allocate_eip

        def allocate(*args):
            with eip.shared() as allowed:
                self.assertFalse(allowed)
            return real_allocate(*args)

        keepalive = repo.add_keepalive(self.server_id)
        refresh = Mock()
        now = dt.datetime.now(dt.timezone.utc)
        with patch.object(shift, "_refresh", refresh):
            shift.engine.reconcile_keepalives(repo.get_settings(), now, set())
        refresh.assert_not_called()
        repo.delete_keepalive(keepalive)
        self.assertEqual(dns.reconcile(repo.get_settings(), force=True), [])
        group = {"id": 1, "members": [{"server_id": other_id}, {"server_id": self.server_id}]}
        self.assertIn("更换 IP", shift.engine.reconcile_group(group, {}, now, now.timestamp())["skipped"])
        self.assertIn("更换 IP", balance._reconcile(group, {}, now.timestamp())["skipped"])
        with patch.object(aliyun, "allocate_eip", side_effect=allocate):
            self.assertTrue(eip.process_one())

    def test_defer_gives_up_after_consecutive_failures(self):
        """主流程还没走完、事件还在 running 时，连续失败达上限就判失败、解除 pending。

        以前 _defer 永远 30 秒 / 300 秒一轮地重试，事件永远 running、实例永远被锁，
        用户只能手动删记录。现在连续失败 MAX_CONSECUTIVE_FAILURES 次就 _finish(失败)。
        """
        event_id = repo.add_event(eip.KIND, "更换 IP 进行中", status="running", server_id=self.server_id)
        job = {
            "event_id": event_id, "server_id": self.server_id, "stage": "reverting",
            "data": {
                "dry_run": True, "label": "测试机", "instance_id": "i-test",
                "region_id": "cn-hongkong", "old_ip": "1.1.1.1", "new_ip": "2.2.2.2",
            },
        }
        for _ in range(eip.MAX_CONSECUTIVE_FAILURES - 1):
            eip._defer(job, {}, "网络不可达", seconds=0)
            self.assertEqual(job["stage"], "reverting")
        eip._defer(job, {}, "网络不可达", seconds=0)
        self.assertEqual(job["stage"], "finished")
        event = repo.get_event(event_id)
        self.assertEqual(event["status"], "error")
        self.assertEqual(event["title"], "更换 IP 失败（测试机）")

    def test_release_failure_gives_up_after_consecutive_failures(self):
        """换 IP 已成功、只有旧 IP 释放反复失败：达上限后任务判失败，事件保持成功。

        第一次释放失败就 _finish(成功) 关闭了事件，之后的释放重试只在后台跑。
        连续失败达上限时不能再发「失败」通知（IP 确实换成了），只把任务置 finished
        解除互斥，并留一条「自动重试已达上限」让用户去控制台手动收尾。
        """
        self.bind("live.example.com")
        with patch.object(aliyun, "release_eip", side_effect=aliyun.EIPRequestError("无释放权限", uncertain=False)):
            self.submit()
            eip.process_one()
            result = self.current()
            self.assertTrue(result["pending"])
            self.assertEqual(result["event"]["status"], "done")
            for _ in range(eip.MAX_CONSECUTIVE_FAILURES):
                db.execute("UPDATE eip_replacements SET retry_at=0")
                eip.process_one()
                if not self.current()["pending"]:
                    break
        result = self.current()
        self.assertFalse(result["pending"])
        self.assertEqual(result["event"]["status"], "done")
        self.assertIn("自动重试已达上限", result["event"]["progress"][-1]["text"])

    def test_stage_advance_resets_consecutive_failures(self):
        """重试成功推进到下一阶段时，连续失败计数要归零，否则下次失败会被误判成上限。"""
        event_id = repo.add_event(eip.KIND, "更换 IP 进行中", status="running", server_id=self.server_id)
        job = {"event_id": event_id, "server_id": self.server_id, "stage": "reverting",
               "data": {"dry_run": True}}
        eip._defer(job, {}, "网络不可达", seconds=0)
        self.assertEqual(job["data"]["consecutive_failures"], 1)
        eip._save(job, "rollback_cleanup")
        self.assertEqual(job["data"]["consecutive_failures"], 0)


class KeepOldFlow(unittest.TestCase):
    """「换完保留旧 IP」：留退路 → 退回 / 释放 两条出口。"""

    setUp = EIPReplacement.setUp
    make_server = EIPReplacement.make_server
    bind = EIPReplacement.bind
    submit = EIPReplacement.submit
    drain = EIPReplacement.drain
    current = EIPReplacement.current
    reload_worker = EIPReplacement.reload_worker

    def test_keep_old_leaves_old_eip_unbound_and_offers_actions(self):
        self.bind("live.example.com")
        self.submit(keep_old=True)
        result = self.drain()
        self.assertFalse(result["pending"])
        self.assertTrue(result["keep_old"])
        self.assertTrue(result["old_kept"])
        self.assertTrue(result["can_rollback"])
        self.assertTrue(result["can_release_old"])
        # 实例已经在新 IP 上，旧 IP 还挂在账号里但没绑定
        info = aliyun.get_instance(self.account)
        self.assertEqual(info.public_ip, result["new_ip"])
        old = aliyun.describe_eip(self.account, allocation_id=self.old.eip_id)
        self.assertEqual(old["Status"], "Available")
        self.assertEqual(old["InstanceId"], "")
        self.assertEqual(repo.get_dns_record("live.example.com")["last_ip"], result["new_ip"])
        # 保留不是失败：事件按完成收尾
        self.assertEqual(result["event"]["status"], "done")

    def test_second_replace_is_refused_until_old_ip_is_handled(self):
        """旧 IP 没处理就不许再换：再换一次会把当前 IP 也顶掉，退路彻底没了。"""
        self.submit(keep_old=True)
        self.drain()
        reviewed = eip.preview(self.server_id, force=True)["confirmation"]
        with self.assertRaisesRegex(ValueError, "旧 IP 未释放"):
            eip.enqueue(
                self.server_id, uuid.uuid4().hex, aliyun.get_instance(self.account).public_ip, reviewed,
                keep_old=False,
            )
        # 释放掉旧 IP 之后又能换了
        eip.request_release_old(self.server_id)
        self.drain()
        reviewed = eip.preview(self.server_id, force=True)["confirmation"]
        self.assertTrue(reviewed)
        eip.enqueue(
            self.server_id, uuid.uuid4().hex, aliyun.get_instance(self.account).public_ip, reviewed,
        )

    def test_rollback_restores_old_ip_and_releases_new(self):
        self.bind("live.example.com")
        self.submit(keep_old=True)
        swapped = self.drain()
        new_id = aliyun.get_instance(self.account).eip_id
        eip.request_rollback(self.server_id)
        result = self.drain()
        self.assertFalse(result["pending"])
        self.assertFalse(result["old_kept"])
        self.assertFalse(result["can_rollback"])
        # 回到旧 IP，新 IP 被释放
        info = aliyun.get_instance(self.account)
        self.assertEqual(info.public_ip, self.old.public_ip)
        self.assertEqual(info.eip_id, self.old.eip_id)
        self.assertIsNone(aliyun.describe_eip(self.account, allocation_id=new_id))
        self.assertEqual(repo.get_dns_record("live.example.com")["last_ip"], self.old.public_ip)
        self.assertEqual(repo.get_server(self.server_id)["public_ip"], self.old.public_ip)
        # 概览方向跟通知首行一致：回退是「新 → 旧」，不再写「已回退旧 IP」
        self.assertIn(f"{swapped['new_ip']} → {self.old.public_ip}", result["event"]["detail"])
        # 概览的 DDNS 跟换班事件同一句：解析确实改过就写「（已更新）」
        self.assertIn("✅ DDNS已同步（已更新）", result["event"]["detail"])
        # 流程日志要落到「已释放」，不能停在「正在释放」就收尾
        steps = [step["text"] for step in result["event"]["progress"]]
        self.assertIn(f"新 IP 已释放（{new_id}），回退完成", steps)
        self.assertEqual(steps[-1], f"新 IP 已释放（{new_id}），回退完成")
        # 事件标题与通知标题同源：回退 IP 成功，不再写「已退回旧 IP」
        self.assertTrue(result["event"]["title"].startswith("回退 IP 成功"))
        self.assertEqual(swapped["new_ip"], new_id and swapped["new_ip"])

    def test_release_old_after_keep(self):
        self.submit(keep_old=True)
        result = self.drain()
        new_ip = result["new_ip"]
        eip.request_release_old(self.server_id)
        done = self.drain()
        self.assertFalse(done["old_kept"])
        self.assertIsNone(aliyun.describe_eip(self.account, allocation_id=self.old.eip_id))
        self.assertEqual(aliyun.get_instance(self.account).public_ip, new_ip)
        self.assertIn("已释放旧 IP", done["event"]["detail"])
        self.assertTrue(done["event"]["title"].startswith("释放 IP 成功"))

    def test_release_old_frees_shared_package_member(self):
        package_id = EIPReplacement.prepare_package(self)
        self.submit(keep_old=True)
        self.drain()
        eip.request_release_old(self.server_id)
        self.drain()
        self.assertIsNone(aliyun.describe_eip(self.account, allocation_id=self.old.eip_id))
        package = aliyun.describe_bandwidth_package(self.account, package_id)
        members = (package or {}).get("PublicIpAddresses", {}).get("PublicIpAddresse") or []
        self.assertFalse([m for m in members if m.get("IpInstanceId") == self.old.eip_id])

    def test_dns_is_updated_even_when_instance_is_stopped(self):
        """实例停着也要把解析改到新 IP：DDNS 跟的是公网 IP，不是开机状态。"""
        self.bind("live.example.com")
        aliyun._mock_set(self.account, status="Stopped", stopped_mode="")
        repo.update_server_runtime(self.server_id, status="Stopped", public_ip=self.old.public_ip)
        self.submit()
        result = self.drain()
        self.assertFalse(result["pending"])
        self.assertEqual(
            repo.get_dns_record("live.example.com")["last_ip"], result["new_ip"],
        )

    def test_event_and_notification_titles_are_unified(self):
        """事件标题和通知标题同一个来源：更换 IP 成功 / 回退 IP 成功 / 释放 IP 成功。"""
        self.assertEqual(eip._event_title({"data": {}}, True), "更换 IP 成功")
        self.assertEqual(eip._event_title({"data": {}}, False), "更换 IP 失败")
        self.assertEqual(eip._event_title({"data": {"action": "rollback"}}, True), "回退 IP 成功")
        self.assertEqual(eip._event_title({"data": {"action": "rollback"}}, False), "回退 IP 失败")
        self.assertEqual(eip._event_title({"data": {"action": "release"}}, True), "释放 IP 成功")

        note = messages.eip_replace(
            "更换 IP 成功", "测试机", instance_id="i-test", region_id="cn-hongkong",
            from_ip="1.1.1.1", to_ip="2.2.2.2", ip="2.2.2.2",
            ddns="✅ 已同步", bandwidth="EIP 独立带宽 200 Mbps",
            peer_label="旧 IP", peer_ip="1.1.1.1", peer_state="已保留",
        )
        self.assertEqual(note.title, "CDT 更换 IP 成功报告（实例：测试机）")
        self.assertIn("🌐", note.text)
        self.assertIn("1.1.1.1 → 2.2.2.2", note.text)
        self.assertIn("┃ 📦 实例：", note.text)
        self.assertIn("┃ 📍 地域：中国香港", note.text)
        self.assertIn("┃ 🌐 IP：2.2.2.2", note.text)
        self.assertIn("┃ ☁️ DDNS：✅ 已同步", note.text)
        self.assertIn("┃ 📶 带宽：EIP 独立带宽 200 Mbps", note.text)
        # 另一张 IP 的去向：保留用 🔙，不再借用实例的 📦
        self.assertIn("┃ 🔙 旧 IP：1.1.1.1 已保留", note.text)
        self.assertIn("━━━", note.text)
        # 顺序：IP 在 DDNS 之上，带宽在旧 IP 之上
        self.assertLess(note.text.index("┃ 🌐 IP："), note.text.index("┃ ☁️ DDNS："))
        self.assertLess(note.text.index("┃ 📶 带宽："), note.text.index("┃ 🔙 旧 IP："))

        # 包内报包带宽，不把申请用的默认独立带宽写出去
        shared = messages.eip_replace(
            "更换 IP 成功", "测试机", instance_id="i-test", region_id="cn-hongkong",
            from_ip="1.1.1.1", to_ip="2.2.2.2", ip="2.2.2.2",
            bandwidth="共享带宽包 2000 Mbps",
            peer_label="旧 IP", peer_ip="1.1.1.1", peer_state="已释放",
        )
        self.assertIn("┃ 📶 带宽：共享带宽包 2000 Mbps", shared.text)
        self.assertIn("┃ 🗑 旧 IP：1.1.1.1 已释放", shared.text)
        self.assertEqual(eip._bandwidth_text({"bandwidth": "5", "bandwidth_package_id": "cbwp-1",
                                             "package_bandwidth": "2000"}),
                         "共享带宽包 2000 Mbps")
        self.assertEqual(eip._bandwidth_text({"bandwidth": "200"}), "EIP 独立带宽 200 Mbps")
        # DDNS 文案跟换班 / 均衡 / 保活同一套，不带域名条数
        self.assertEqual(eip._ddns_text({"dns_outcomes": {"a.example.com": ""}}), "✅ 已同步")
        self.assertEqual(
            eip._ddns_text({"dns_outcomes": {"a.example.com": "", "b.example.com": "超时"}}),
            "❌ 更新失败",
        )
        self.assertEqual(eip._ddns_text({}), "")

    def test_notify_step_is_written_before_task_is_marked_finished(self):
        """弹窗靠 pending 变 false 的那次轮询收尾：最后一条「通知已发送」必须已经在进度里。

        以前先置 stage=finished 再发通知，前端一看到完成就停轮询，弹窗底部永远少这一行，
        只有刷新事件详情才看得到。
        """
        event_id = repo.add_event(
            eip.KIND, "更换 IP 进行中", status="running", server_id=self.server_id,
        )
        job = {
            "event_id": event_id, "server_id": self.server_id, "stage": "commit",
            "data": {
                "dry_run": False, "label": "测试机", "instance_id": "i-test",
                "region_id": "cn-hongkong", "old_ip": "1.1.1.1", "new_ip": "2.2.2.2",
            },
        }
        with patch.object(notify, "send_all", return_value={"bark": "ok"}):
            eip._finish(job, {}, success=True)
        self.assertEqual(job["stage"], "finished")
        event = repo.get_event(event_id)
        self.assertEqual(event["status"], "done")
        self.assertEqual(event["progress"][-1]["text"], "通知已发送")

    def test_event_brief_says_whether_dns_actually_changed(self):
        """概览跟换班事件同一句：`✅ DDNS已同步（已更新）`，不能只写「已同步」。

        用户在同一份事件列表里看到换班写「（已更新）」、换 IP 只写「已同步」，
        分不清解析到底动没动。通知仍用短句，不带括号说明。
        """
        moved = {"dns_outcomes": {"a.example.com": ""}, "dns_changed": ["a.example.com"]}
        self.assertEqual(eip._ddns_brief(moved), "✅ DDNS已同步（已更新）")
        # 解析本来就指着目标 IP：同步走了但没改记录
        self.assertEqual(
            eip._ddns_brief({"dns_outcomes": {"a.example.com": ""}}),
            "✅ DDNS已同步（IP 未变化）",
        )
        self.assertEqual(
            eip._ddns_brief({
                "dns_outcomes": {"a.example.com": "", "b.example.com": ""},
                "dns_changed": ["a.example.com"],
            }),
            "✅ DDNS已同步（已更新 1 条 / 未变化 1 条）",
        )
        self.assertEqual(
            eip._ddns_brief({"dns_outcomes": {"a.example.com": "超时"}}), "❌ DDNS更新失败",
        )
        # 释放旧 IP 这类不动解析的动作不写这一段，概览不该凭空多一句
        self.assertEqual(eip._ddns_brief({}), "")
        # 通知侧保持短句
        self.assertEqual(eip._ddns_text(moved), "✅ 已同步")

    def test_every_report_has_one_peer_ip_line(self):
        """四类结果都只有「一张生效 IP + 一张另一张的去向」，行数不再忽多忽少。

        回退报告以前比更换报告少一行，用户看不出那张被换掉的新 IP 到底释放了没有。
        """
        cases = [
            ({"old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "old_id": "eip-o", "old_kept": True},
             ("旧 IP", "1.1.1.1", "已保留")),
            ({"old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "old_id": "eip-o", "released": "eip-o"},
             ("旧 IP", "1.1.1.1", "已释放")),
            ({"action": "rollback", "old_ip": "1.1.1.1", "new_ip": "2.2.2.2",
              "new_id": "eip-n", "released": "eip-n"},
             ("新 IP", "2.2.2.2", "已释放")),
            ({"action": "release", "old_ip": "1.1.1.1", "new_ip": "2.2.2.2",
              "old_id": "eip-o", "released": "eip-o"},
             ("旧 IP", "1.1.1.1", "已释放")),
        ]
        for data, expected in cases:
            self.assertEqual(eip._peer(data, True), expected)
        # 释放还没确认时不谎报「已释放」
        self.assertEqual(
            eip._peer({"action": "rollback", "old_ip": "1.1.1.1", "new_ip": "2.2.2.2",
                       "new_id": "eip-n"}, True),
            ("新 IP", "2.2.2.2", "释放未确认"),
        )
        # 失败通知不写这一行：这时两张 IP 的下场都还没定论
        self.assertEqual(eip._peer({"old_ip": "1.1.1.1"}, False), ("", "", ""))

        note = messages.eip_replace(
            "回退 IP 成功", "测试机", from_ip="2.2.2.2", to_ip="1.1.1.1", ip="1.1.1.1",
            ddns="✅ 已同步", bandwidth="共享带宽包 1000 Mbps",
            peer_label="新 IP", peer_ip="2.2.2.2", peer_state="已释放",
        )
        self.assertIn("┃ 🗑 新 IP：2.2.2.2 已释放", note.text)
        # 顺序：带宽 → 另一张 IP 的去向 → 分隔线，三类报告一致
        self.assertLess(note.text.index("┃ 📶 带宽："), note.text.index("┃ 🗑 新 IP："))

    def test_failed_event_does_not_claim_a_direction(self):
        """失败的事件概览不能写「旧 → 新」：IP 没换过去，箭头会让人以为换成了。"""
        data = {
            "old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "reason": "更换失败：实例状态异常 / 已恢复旧 IP",
            "dns_outcomes": {"a.example.com": ""}, "dns_changed": ["a.example.com"],
        }
        failed = eip._detail(data, success=False)
        self.assertNotIn("→", failed)
        self.assertIn("已恢复旧 IP", failed)
        # 成功时才给方向，其它段照旧
        self.assertEqual(
            eip._detail(data, success=True),
            "1.1.1.1 → 2.2.2.2 / 更换失败：实例状态异常 / 已恢复旧 IP / ✅ DDNS已同步（已更新）",
        )

    def test_actions_need_a_kept_old_ip(self):
        self.submit()
        self.drain()
        with self.assertRaisesRegex(ValueError, "旧 IP 已释放"):
            eip.request_rollback(self.server_id)
        with self.assertRaisesRegex(ValueError, "旧 IP 已释放"):
            eip.request_release_old(self.server_id)

    def test_summaries_returns_latest_state_and_skips_broken_rows(self):
        """实例列表靠 summaries() 一次拿全，这里曾经把 row 当成不存在的变量，整页 500。"""
        db.execute(
            "INSERT INTO eip_replacements(request_id, server_id, stage, data) VALUES(?,?,?,?)",
            ("req-keep", self.server_id, "finished", json.dumps({
                "old_ip": "1.1.1.1", "new_ip": "2.2.2.2", "old_kept": True,
            })),
        )
        states = eip.summaries()
        key = (self.account["instance_id"], self.account["region_id"])
        self.assertIn(key, states)
        self.assertEqual(states[key]["old_ip"], "1.1.1.1")
        self.assertEqual(states[key]["new_ip"], "2.2.2.2")
        self.assertTrue(states[key]["old_kept"])
        self.assertFalse(states[key]["pending"])
        # 单条任务数据损坏不能让整个列表抛错，跳过它即可
        db.execute("UPDATE eip_replacements SET data='{broken' WHERE request_id='req-keep'")
        self.assertEqual(eip.summaries(), {})

    def test_rollback_refused_when_old_ip_is_taken(self):
        self.submit(keep_old=True)
        self.drain()
        aliyun._mock_eips(self.account)[self.old.eip_id].update(
            Status="InUse", InstanceId="i-someone-else", InstanceType="EcsInstance",
        )
        eip.request_rollback(self.server_id)
        for _ in range(3):
            eip.process_one()
        current = self.current()
        self.assertTrue(current["pending"])
        self.assertIn("占用", (repo.get_event(current["event"]["id"]) or {}).get("detail", ""))


class CloudRequest(unittest.TestCase):
    def test_shared_package_calls_use_the_same_package_and_idempotency_tokens(self):
        package_id, allocation_id = "cbwp-test", "eip-test"
        package = {"BandwidthPackageId": package_id, "Status": "Available"}
        client = Mock()
        client.do_action_with_exception.side_effect = [
            json.dumps({"TotalCount": 1, "CommonBandwidthPackages": {"CommonBandwidthPackage": [package]}}).encode(),
            b"{}", b"{}",
        ]
        account = {"region_id": "ap-northeast-1"}
        with patch.object(settings, "DRY_RUN", False), patch.object(aliyun, "_client", return_value=client):
            self.assertEqual(aliyun.describe_bandwidth_package(account, package_id), package)
            aliyun.add_bandwidth_package_ip(account, package_id, allocation_id, "join-token")
            aliyun.remove_bandwidth_package_ip(account, package_id, allocation_id, "leave-token")
        requests = [call.args[0] for call in client.do_action_with_exception.call_args_list]
        self.assertEqual([req.get_action_name() for req in requests], [
            "DescribeCommonBandwidthPackages", "AddCommonBandwidthPackageIp", "RemoveCommonBandwidthPackageIp",
        ])
        for req in requests:
            self.assertEqual(req.get_query_params()["BandwidthPackageId"], package_id)
        self.assertEqual(requests[1].get_query_params()["IpType"], "EIP")
        for req, token in zip(requests[1:], ("join-token", "leave-token")):
            self.assertEqual(req.get_query_params()["IpInstanceId"], allocation_id)
            self.assertEqual(req.get_query_params()["ClientToken"], token)

    def test_vpc_ram_rejection_names_the_required_permission(self):
        from aliyunsdkcore.acs_exception.exceptions import ServerException

        client = Mock()
        client.do_action_with_exception.side_effect = ServerException(
            "Forbidden.RAM", "This operation is forbidden by RAM.", 400,
        )
        account = {"region_id": "ap-northeast-1", "instance_id": "i-fake"}
        with (
            patch.object(settings, "DRY_RUN", False),
            patch.object(aliyun, "_client", return_value=client),
            self.assertRaisesRegex(aliyun.EIPRequestError, "vpc:DescribeEipAddresses") as error,
        ):
            aliyun.describe_eip(account, allocation_id="eip-old")
        self.assertFalse(error.exception.uncertain)

    def test_vpc_uses_sdk_with_expected_parameters(self):
        client = Mock()
        client.do_action_with_exception.side_effect = [
            json.dumps({"TotalCount": 1, "EipAddresses": {"EipAddress": [
                {"AllocationId": "eip-old", "Name": "test-marker"},
            ]}}).encode(),
            b'{"AllocationId":"eip-new"}', b'{}', b'{}', b'{}',
        ]
        account = {"region_id": "ap-northeast-1", "instance_id": "i-fake"}
        with patch.object(settings, "DRY_RUN", False), patch.object(aliyun, "_client", return_value=client) as factory:
            self.assertEqual(aliyun.describe_eip(account, name="test-marker")["AllocationId"], "eip-old")
            allocated = aliyun.allocate_eip(account, {
                "Bandwidth": "700", "ISP": "BGP_PRO", "InstanceChargeType": "PostPaid",
                "InternetChargeType": "PayByTraffic",
            }, "marker", "token")
            self.assertEqual(allocated, "eip-new")
            aliyun.unassociate_eip(account, "eip-old", "detach")
            aliyun.associate_eip(account, allocated, "attach")
            aliyun.release_eip(account, "eip-old")
        requests = [call.args[0] for call in client.do_action_with_exception.call_args_list]
        self.assertEqual([req.get_action_name() for req in requests], [
            "DescribeEipAddresses", "AllocateEipAddress", "UnassociateEipAddress",
            "AssociateEipAddress", "ReleaseEipAddress",
        ])
        for request in requests:
            self.assertEqual(request.get_domain(), "vpc.ap-northeast-1.aliyuncs.com")
            self.assertEqual(request.get_protocol_type(), "https")
            self.assertEqual(request.get_query_params()["RegionId"], account["region_id"])
        self.assertEqual(requests[0].get_query_params()["EipName"], "test-marker")
        self.assertEqual(requests[1].get_query_params()["ClientToken"], "token")
        self.assertEqual(requests[1].get_query_params()["ISP"], "BGP_PRO")
        self.assertEqual(requests[1].get_query_params()["Bandwidth"], "700")
        self.assertEqual(requests[2].get_query_params()["InstanceType"], "EcsInstance")
        self.assertEqual(requests[3].get_query_params()["InstanceId"], "i-fake")
        self.assertEqual(requests[4].get_query_params()["AllocationId"], "eip-old")
        self.assertEqual(factory.call_count, 5)
        factory.assert_called_with(account, auto_retry=False)

    def test_ddns_recovers_patch_timeout_by_reading_same_record(self):
        old, new = "1.1.1.1", "8.8.8.8"
        record = {"name": "live.example.com", "zone_id": "zone", "record_id": "record"}
        read = []
        for address in (old, new):
            response = Mock()
            response.json.return_value = {
                "success": True, "result": {"name": record["name"], "type": "A", "content": address},
            }
            read.append(response)
        cfg = {"ddns_cf_token": "mock-token"}
        with (
            patch.object(settings, "DRY_RUN", False),
            patch.object(ddns.requests, "get", side_effect=read) as get,
            patch.object(ddns.requests, "patch", side_effect=ddns.requests.Timeout) as write,
            patch.object(ddns.time, "sleep"),
        ):
            self.assertEqual(ddns.move_ip(cfg, record, old, new, old), new)
        self.assertEqual(get.call_count, 2)
        write.assert_called_once()
        self.assertEqual(write.call_args.kwargs["json"], {"content": new})


if __name__ == "__main__":
    unittest.main(verbosity=2)
