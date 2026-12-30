#!/usr/bin/env python3
"""隐形扣费体检子模块回归测试（dry-run + 桩，不碰真实阿里云）。

覆盖：
1. dry-run 扫描返回闲置 EIP、未挂载云盘、免费/付费非镜像快照、KeepCharging 普通停机；
2. 5 GiB 以下账单为 0 的快照正确标为 free_tier=True，不计入持续扣费月损；
3. 本地 bill_daily 中 product_code='oss' 的持续扣费行能自动归类为 oss_billing；
4. 处于 eip_replacements old_kept 状态的 EIP 自动保护，禁止直接释放；
5. 删除云盘/快照必须核对 confirm_id == resource_id，输错拒绝，输对成功并从缓存移除。

跑法：python scripts/test_cost_audit.py
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-cost-audit-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"

from app import cost, cost_audit, db, repo  # noqa: E402


class CostAuditTest(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        for table in ("servers", "bill_daily", "cost_days", "cost_accounts", "eip_replacements", "events"):
            db.execute(f"DELETE FROM {table}")

    def _add_server(self, label: str, site: str, region: str, iid: str, ak: str) -> int:
        return repo.upsert_server(
            {
                "label": label,
                "access_key_id": ak,
                "access_key_secret": "fake-secret",
                "region_id": region,
                "site": site,
                "instance_id": iid,
                "quota_gb": 200,
                "threshold_gb": 188,
            }
        )

    def test_scan_detects_free_snapshot_and_oss_billing(self) -> None:
        cn_id = self._add_server("CN-JP", "china", "ap-northeast-1", "i-cn-1", "LTAI5tAuditCN")
        intl_id = self._add_server("INTL-HK", "international", "cn-hongkong", "i-intl-1", "LTAI5tAuditINTL")
        cn_srv = repo.get_server(cn_id)
        intl_srv = repo.get_server(intl_id)
        yday = (dt.date.today() - dt.timedelta(days=1)).isoformat()

        # 给 CN 账号写一条 0 元快照账单 + 一条 OSS 持续扣费账单
        cn_rows = cost._normalize_rows(
            [
                {
                    "BillingDate": yday,
                    "InstanceID": "ap-northeast-1",
                    "ProductCode": "snapshot",
                    "ProductName": "块存储",
                    "BillingItem": "快照链容量",
                    "BillingItemCode": "Size",
                    "Item": "PayAsYouGoBill",
                    "ServicePeriod": 86400,
                    "PretaxAmount": 0.0,
                    "Currency": "CNY",
                    "SubscriptionType": "PayAsYouGo",
                },
                {
                    "BillingDate": yday,
                    "InstanceID": "my-custom-img-bucket",
                    "ProductCode": "oss",
                    "ProductName": "对象存储 OSS",
                    "BillingItem": "标准存储",
                    "BillingItemCode": "Storage",
                    "Item": "PayAsYouGoBill",
                    "ServicePeriod": 86400,
                    "PretaxAmount": 0.15,
                    "Currency": "CNY",
                    "SubscriptionType": "PayAsYouGo",
                },
            ]
        )
        cost._store_day(cost.account_key(cn_srv), yday, cn_rows, int(dt.datetime.now().timestamp()))
        _ = intl_srv

        res = cost_audit.scan()
        self.assertGreaterEqual(res["total_count"], 4)
        by_kind = {item["kind"]: item for item in res["items"]}
        self.assertIn("orphan_snapshot", by_kind)
        self.assertTrue(by_kind["orphan_snapshot"]["free_tier"])
        self.assertEqual(by_kind["orphan_snapshot"]["monthly_loss"], 0.0)
        self.assertIn("5 GiB", by_kind["orphan_snapshot"]["detail"])

        self.assertIn("oss_billing", by_kind)
        self.assertEqual(by_kind["oss_billing"]["resource_id"], "my-custom-img-bucket")
        self.assertGreater(by_kind["oss_billing"]["monthly_loss"], 0.0)

        # 删除快照：输错 ID 拒绝，输对 ID 成功并从缓存移除
        snap_item = by_kind["orphan_snapshot"]
        with self.assertRaises(ValueError):
            cost_audit.execute_action(
                {
                    "action": "delete_snapshot",
                    "account_key": snap_item["account_key"],
                    "region_id": snap_item["region_id"],
                    "resource_id": snap_item["resource_id"],
                    "confirm_id": "wrong-id",
                }
            )
        done = cost_audit.execute_action(
            {
                "action": "delete_snapshot",
                "account_key": snap_item["account_key"],
                "region_id": snap_item["region_id"],
                "resource_id": snap_item["resource_id"],
                "confirm_id": snap_item["resource_id"],
            }
        )
        self.assertTrue(done["ok"])
        remaining_ids = [i["resource_id"] for i in done["audit"]["items"]]
        self.assertNotIn(snap_item["resource_id"], remaining_ids)

    def test_protected_old_kept_eip_blocked_from_release(self) -> None:
        intl_id = self._add_server("INTL-HK", "international", "cn-hongkong", "i-intl-2", "LTAI5tAuditEip")
        db.execute(
            "INSERT INTO eip_replacements(event_id, request_id, server_id, stage, retry_at, data) "
            "VALUES(1, 'req-1', ?, 'finished', 0, ?)",
            (intl_id, json.dumps({"old_kept": True, "old_id": "eip-demo-idle-ng"})),
        )
        res = cost_audit.scan()
        eip_item = [i for i in res["items"] if i["kind"] == "idle_eip"][0]
        self.assertTrue(eip_item["protected"])
        self.assertEqual(eip_item["action"], "")
        with self.assertRaises(ValueError):
            cost_audit.execute_action(
                {
                    "action": "release_eip",
                    "account_key": eip_item["account_key"],
                    "region_id": eip_item["region_id"],
                    "resource_id": eip_item["resource_id"],
                }
            )

    def test_transient_network_retries_and_distinguishes_from_permission(self) -> None:
        from unittest.mock import patch
        from app import aliyun, settings

        self._add_server("CN-HK", "china", "cn-hongkong", "i-cn-net", "LTAI5tAuditNet")
        orig_dry = settings.DRY_RUN
        settings.DRY_RUN = False
        try:
            # 1) 偶发网络不可达：第 1 次失败，第 2 次成功 → 0 告警
            disk_calls = {"n": 0}

            def _flaky_disks(_acct, _reg):
                disk_calls["n"] += 1
                if disk_calls["n"] == 1:
                    raise aliyun.AliyunError("ECS 接口 DescribeDisks 调用失败：网络不可达", kind="transient")
                return []

            # 2) 持续网络不可达 → 标记 kind=network，绝不带「需 AliyunEIPFullAccess」
            def _dead_eips(_acct, _reg):
                raise aliyun.EIPRequestError("网络不可达（vpc.cn-hongkong.aliyuncs.com）", uncertain=True)

            # 3) 真权限不足 → 立刻失败（仅调用 1 次不重试），标记 kind=auth 且带「需 AliyunECSFullAccess」
            snap_calls = {"n": 0}

            def _denied_snaps(_acct, _reg):
                snap_calls["n"] += 1
                raise aliyun.AliyunError("当前 RAM 凭据未获准执行 ecs:DescribeSnapshots", kind="auth")

            with (
                patch.object(aliyun, "list_region_available_disks", side_effect=_flaky_disks),
                patch.object(aliyun, "list_region_available_eips", side_effect=_dead_eips),
                patch.object(aliyun, "list_region_snapshots", side_effect=_denied_snaps),
                patch.object(aliyun, "list_region_instances", return_value=[]),
                patch("time.sleep", lambda _s: None),
            ):
                res = cost_audit.scan()

            self.assertEqual(disk_calls["n"], 2)
            self.assertEqual(snap_calls["n"], 1)
            by_scope = {w["scope"]: w for w in res["warnings"]}
            self.assertIn("闲置 EIP", by_scope)
            self.assertEqual(by_scope["闲置 EIP"]["kind"], "network")
            self.assertNotIn("需 Aliyun", by_scope["闲置 EIP"]["scope"])
            self.assertIn("孤儿快照（需 AliyunECSFullAccess）", by_scope)
            self.assertEqual(by_scope["孤儿快照（需 AliyunECSFullAccess）"]["kind"], "auth")
        finally:
            settings.DRY_RUN = orig_dry

    def test_idle_eip_in_cbwp_can_remove_and_release(self) -> None:
        from unittest.mock import patch
        from app import aliyun, settings

        self._add_server("CN-CBWP", "china", "cn-hongkong", "i-cn-cbwp", "LTAI5tAuditCbwp")
        orig_dry = settings.DRY_RUN
        settings.DRY_RUN = False
        try:
            eip_row = {
                "AllocationId": "eip-cbwp-idle-1",
                "IpAddress": "8.210.1.2",
                "Status": "Available",
                "ChargeType": "PostPaid",
                "InternetChargeType": "PayByTraffic",
                "BandwidthPackageId": "cbwp-test-999",
                "AllocationTime": "2026-12-01T00:00:00Z",
            }
            state = {"in_pkg": True, "removed": [], "released": []}

            def _desc(_acct, *, allocation_id="", name=""):  # noqa: ARG001
                return {**eip_row, "BandwidthPackageId": "cbwp-test-999" if state["in_pkg"] else ""}

            def _remove(_acct, pkg_id, alloc_id, _tok):
                state["removed"].append((pkg_id, alloc_id))
                state["in_pkg"] = False

            def _release(_acct, alloc_id):
                self.assertFalse(state["in_pkg"], "释放前必须已移出共享带宽包")
                state["released"].append(alloc_id)

            with (
                patch.object(aliyun, "list_region_available_eips", return_value=[eip_row]),
                patch.object(aliyun, "list_region_available_disks", return_value=[]),
                patch.object(aliyun, "list_region_snapshots", return_value=[]),
                patch.object(aliyun, "list_region_instances", return_value=[]),
                patch.object(aliyun, "describe_eip", side_effect=_desc),
                patch.object(aliyun, "remove_bandwidth_package_ip", side_effect=_remove),
                patch.object(aliyun, "release_eip", side_effect=_release),
                patch("time.sleep", lambda _s: None),
            ):
                res = cost_audit.scan()
                item = [i for i in res["items"] if i["resource_id"] == "eip-cbwp-idle-1"][0]
                self.assertEqual(item["action"], "release_eip")
                self.assertEqual(item["action_label"], "移出并释放")
                self.assertFalse(item["protected"])

                done = cost_audit.execute_action(
                    {
                        "action": "release_eip",
                        "account_key": item["account_key"],
                        "region_id": item["region_id"],
                        "resource_id": item["resource_id"],
                    }
                )
                self.assertTrue(done["ok"])
                self.assertIn("cbwp-test-999", done["message"])
                self.assertEqual(state["removed"], [("cbwp-test-999", "eip-cbwp-idle-1")])
                self.assertEqual(state["released"], ["eip-cbwp-idle-1"])
        finally:
            settings.DRY_RUN = orig_dry

    def test_released_eip_trailing_bill_is_not_reported_as_billed_orphan(self) -> None:
        from unittest.mock import patch
        from app import aliyun, settings

        sid = self._add_server("INTL-PM", "international", "cn-hongkong", "i-pm-1", "LTAI5tAuditRel")
        srv = repo.get_server(sid)
        today_s = dt.date.today().isoformat()
        yday_s = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        rows_today = cost._normalize_rows(
            [
                {
                    "BillingDate": today_s,
                    "InstanceID": "eip-released-vtf",
                    "ProductCode": "eip",
                    "ProductName": "Elastic IP Address",
                    "BillingItem": "Public IP Retention Fee",
                    "Item": "PayAsYouGoBill",
                    "ServicePeriod": 3600,
                    "PretaxAmount": 0.005,
                    "Currency": "USD",
                    "SubscriptionType": "PayAsYouGo",
                }
            ]
        )
        rows_yday = cost._normalize_rows(
            [
                {
                    "BillingDate": yday_s,
                    "InstanceID": "i-unmanaged-running",
                    "ProductCode": "ecs",
                    "ProductName": "Elastic Compute Service",
                    "BillingItem": "InstanceType",
                    "Item": "PayAsYouGoBill",
                    "ServicePeriod": 86400,
                    "PretaxAmount": 0.12,
                    "Currency": "USD",
                    "SubscriptionType": "PayAsYouGo",
                }
            ]
        )
        cost._store_day(cost.account_key(srv), today_s, rows_today, int(dt.datetime.now().timestamp()))
        cost._store_day(cost.account_key(srv), yday_s, rows_yday, int(dt.datetime.now().timestamp()))
        orig_dry = settings.DRY_RUN
        settings.DRY_RUN = False
        try:
            # 1) 实时 EIP 扫描成功且为空：已释放的 eip-released-vtf 当日零星尾单不应误报；
            # 2) 但未纳管的运行中 ECS（i-unmanaged-running）仍必须被兜底揪出。
            with (
                patch.object(aliyun, "list_region_available_eips", return_value=[]),
                patch.object(aliyun, "list_region_available_disks", return_value=[]),
                patch.object(aliyun, "list_region_snapshots", return_value=[]),
                patch.object(aliyun, "list_region_instances", return_value=[]),
            ):
                res = cost_audit.scan()
                ids = [it["resource_id"] for it in res["items"]]
                self.assertNotIn("eip-released-vtf", ids)
                self.assertIn("i-unmanaged-running", ids)
        finally:
            settings.DRY_RUN = orig_dry


def tearDownModule() -> None:
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
