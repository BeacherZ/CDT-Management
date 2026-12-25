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


def tearDownModule() -> None:
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
