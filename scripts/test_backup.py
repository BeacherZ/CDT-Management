#!/usr/bin/env python3
"""备份 / 恢复回归测试（dry-run，不碰真实阿里云）。

覆盖：
1. 导出加密 → 预览 → 恢复往返：费用参数（全局目标 / 单价天数 / 实例目标）、DNS 记录账本
   （zone_id / cloud_record_id / source / last_ip 等）、近 35 天费用缓存完整还原；
2. 超过 35 天的账单不导出；
3. 旧版备份（无开支缓存字段）恢复时不替换目标机现有费用缓存，DNS 记录沿旧兜底值。

跑法：python scripts/test_backup.py
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-backup-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"

from app import backup, db, repo, security  # noqa: E402

TODAY = dt.date.today()


def _clear() -> None:
    db.init_db()
    for table in (
        "servers",
        "keepalives",
        "shift_groups",
        "shift_members",
        "balance_groups",
        "balance_members",
        "dns_records",
        "traffic_samples",
        "bill_daily",
        "cost_days",
        "cost_accounts",
        "eip_replacements",
        "flags",
    ):
        db.connect().execute(f"DELETE FROM {table}")
    db.connect().execute("DELETE FROM settings WHERE key <> 'admin_username'")
    db.connect().commit()


class BackupUpgradeTest(unittest.TestCase):
    def setUp(self) -> None:
        _clear()

    def test_round_trip_includes_dns_ledger_and_cost_cache(self) -> None:
        sid = repo.upsert_server(
            {
                "label": "ABC",
                "access_key_id": "LTAI5tFakeBackup",
                "access_key_secret": "fake-secret-for-test",
                "region_id": "cn-hongkong",
                "site": "international",
                "instance_id": "i-fake0001",
                "quota_gb": 200,
                "threshold_gb": 188,
            }
        )
        repo.set_settings(
            {
                "cost_target_intl": "0.5",
                "cost_target_cn": "3",
                "cost_price_days": "14",
                "cost_refresh_time": "07:30",
                "cost_instance_targets": '{"%d": 2.5}' % sid,
                "ddns_providers": "",
                "ddns_dnspod_secret_key": "fake-dnspod-secret",
            }
        )
        # DNS 记录账本：多服务商 + 云端 ID + 来源
        conn = db.connect()
        conn.execute(
            "INSERT INTO dns_records(record, provider, target_kind, target_id, last_ip, "
            "last_status, last_at, updated_at, sort_order, zone_id, cloud_record_id, source, "
            "created_at, last_detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "api.example.com",
                "dnspod",
                "server",
                sid,
                "203.0.113.10",
                "✅ 已同步",
                1700000000,
                1700000001,
                3,
                "zone-fake-1",
                "record-fake-1",
                "auto",
                1690000000,
                "同步成功",
            ),
        )
        conn.commit()

        recent = TODAY.isoformat()
        old = (TODAY - dt.timedelta(days=40)).isoformat()
        for day in (recent, old):
            conn.execute(
                "INSERT INTO bill_daily(account_key, billing_date, instance_id, billing_item, "
                "item_name, service_seconds, usage, usage_unit, pretax_amount, "
                "pretax_gross_amount, currency, subscription_type, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("acct-fake", day, "i-fake0001", "云服务器配置", "后付费账单", 43200, 1, "小时",
                 0.014, 0.02, "USD", "PayAsYouGo", 1700000002),
            )
            conn.execute(
                "INSERT INTO cost_days(account_key, day, fetched_at) VALUES (?, ?, ?)",
                ("acct-fake", day, 1700000002),
            )
        conn.execute(
            "INSERT INTO cost_accounts(account_key, site, currency, fetched_at, last_day, "
            "error, error_at, owner_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("acct-fake", "international", "USD", 1700000002, recent, "", 0, ""),
        )
        conn.commit()

        envelope, summary = backup.export_encrypted("passphrase-123")
        self.assertEqual(summary["counts"]["dns_records"], 1)
        self.assertEqual(summary["counts"]["bill_daily"], 1)
        self.assertEqual(summary["counts"]["cost_days"], 1)
        self.assertEqual(summary["counts"]["cost_accounts"], 1)
        self.assertEqual(backup.preview_encrypted(envelope, "passphrase-123")["counts"]["bill_daily"], 1)

        # 恢复前篡改目标机：换设置、清 DNS、塞一条脏缓存
        repo.set_settings({"cost_target_intl": "9", "cost_price_days": "3"})
        repo.delete_dns_record("api.example.com")
        bad_day = (TODAY - dt.timedelta(days=2)).isoformat()
        conn.execute(
            "INSERT INTO bill_daily(account_key, billing_date, instance_id, billing_item, "
            "item_name, pretax_amount, currency) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("acct-stale", bad_day, "i-old", "云服务器配置", "后付费账单", 99, "USD"),
        )
        conn.execute(
            "INSERT INTO cost_days(account_key, day, fetched_at) VALUES (?, ?, ?)",
            ("acct-stale", bad_day, 1),
        )
        conn.commit()

        backup.restore_encrypted(envelope, "passphrase-123")

        settings = repo.get_settings()
        self.assertEqual(settings["cost_target_intl"], "0.5")
        self.assertEqual(settings["cost_target_cn"], "3")
        self.assertEqual(settings["cost_price_days"], "14")
        self.assertEqual(settings["cost_refresh_time"], "07:30")
        self.assertEqual(settings["cost_instance_targets"], '{"%d": 2.5}' % sid)
        # 敏感项用目标机密钥重新加密存储
        raw_secret = db.query_one("SELECT value FROM settings WHERE key='ddns_dnspod_secret_key'")["value"]
        self.assertNotEqual(raw_secret, "fake-dnspod-secret")
        self.assertEqual(security.decrypt(raw_secret), "fake-dnspod-secret")

        dns = repo.get_dns_record("api.example.com")
        self.assertIsNotNone(dns)
        assert dns is not None
        self.assertEqual(dns["provider"], "dnspod")
        self.assertEqual(dns["zone_id"], "zone-fake-1")
        self.assertEqual(dns["cloud_record_id"], "record-fake-1")
        self.assertEqual(dns["source"], "auto")
        self.assertEqual(dns["last_ip"], "203.0.113.10")
        self.assertEqual(dns["last_status"], "✅ 已同步")
        self.assertEqual(dns["last_at"], 1700000000)
        self.assertEqual(dns["created_at"], 1690000000)
        self.assertEqual(dns["last_detail"], "同步成功")
        self.assertEqual(dns["target_kind"], "server")
        self.assertEqual(dns["target_id"], sid)

        # 费用缓存：只留近 35 天，恢复前塞的脏缓存被整体替换
        bills = db.query("SELECT * FROM bill_daily ORDER BY billing_date")
        self.assertEqual(len(bills), 1)
        self.assertEqual(bills[0]["account_key"], "acct-fake")
        self.assertEqual(bills[0]["billing_date"], recent)
        self.assertAlmostEqual(bills[0]["pretax_amount"], 0.014)
        days = db.query("SELECT * FROM cost_days ORDER BY day")
        self.assertEqual(len(days), 1)
        self.assertEqual(days[0]["day"], recent)
        accts = db.query("SELECT * FROM cost_accounts")
        self.assertEqual(len(accts), 1)
        self.assertEqual(accts[0]["account_key"], "acct-fake")

    def test_old_backup_keeps_cost_cache_and_defaults_dns(self) -> None:
        repo.upsert_server(
            {
                "label": "DEF",
                "access_key_id": "LTAI5tFakeOld",
                "access_key_secret": "fake-secret-for-test",
                "region_id": "cn-hongkong",
                "site": "china",
                "instance_id": "i-fake0002",
            }
        )
        conn = db.connect()
        # 目标机现有一条费用缓存：旧备份不含费用字段，恢复后应保留
        day = TODAY.isoformat()
        conn.execute(
            "INSERT INTO bill_daily(account_key, billing_date, instance_id, billing_item, "
            "item_name, pretax_amount, currency) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("acct-keep", day, "i-keep", "云服务器配置", "后付费账单", 0.5, "CNY"),
        )
        conn.commit()

        # 手工构造旧版 payload（无 bill_daily / cost_days / cost_accounts，dns_records 仅旧字段）
        old_payload = {
            "schema_version": 1,
            "app_version": "1.8.10",
            "exported_at": 1700000000,
            "settings": {"cost_target_cn": "5"},
            "servers": [
                {
                    "id": 1,
                    "label": "ABC",
                    "access_key_id": "LTAI5tLegacy",
                    "access_key_secret": "fake-secret-for-test",
                    "region_id": "cn-hongkong",
                    "site": "china",
                    "instance_id": "i-legacy",
                }
            ],
            "dns_records": [
                {
                    "record": "legacy.example.com",
                    "provider": "cloudflare",
                    "target_kind": "server",
                    "target_id": 1,
                    "sort_order": 0,
                }
            ],
        }
        envelope = security.encrypt_backup_blob(old_payload, "passphrase-123")
        backup.restore_encrypted(envelope, "passphrase-123")

        # 旧备份：费用缓存保留，设置按备份恢复
        self.assertEqual(repo.get_setting("cost_target_cn"), "5")
        bills = db.query("SELECT * FROM bill_daily")
        self.assertEqual(len(bills), 1)
        self.assertEqual(bills[0]["account_key"], "acct-keep")
        # DNS 记录按旧兜底值恢复
        dns = repo.get_dns_record("legacy.example.com")
        assert dns is not None
        self.assertEqual(dns["zone_id"], "")
        self.assertEqual(dns["cloud_record_id"], "")
        self.assertEqual(dns["source"], "manual")
        self.assertEqual(dns["last_ip"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
