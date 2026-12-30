#!/usr/bin/env python3
"""费用分析模块回归测试（dry-run，不碰真实阿里云）。

覆盖：
1. 日明细解析：剔除 WipeZero 抹零行、按计费项聚合；
2. 画像：开机 / 停机两个单价（近 N 天窗口，默认 7 天），预测 = MTD + 剩余开机×开机单价 + 剩余停机×停机单价；
3. 单价参考天数 3/7/14/30 与近 7 天无计算小时回退 30 天；
4. 剩余开机小时按托管配置现算：单机保活窗口/日期、换班组一天一轮、一月一轮（含运行窗口）、均衡组 24h、未托管 24h；
5. 托管配置改动后 snapshot() 立即重算（不重新拉账单）；
6. 推荐：目标上限（站点级全局参数）、全月停机也要花、建议每天可开机小时、普通停机不可省；
7. 账号预测 = 账号 MTD + 各实例剩余预测之和。

跑法：python scripts/test_cost.py
"""

from __future__ import annotations

import calendar
import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-cost-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"

from app import cost, db, repo  # noqa: E402

TODAY = dt.date.today()
MONTH_DAYS = calendar.monthrange(TODAY.year, TODAY.month)[1]
DAYS = cost._window_days(TODAY)
CYCLE = TODAY.strftime("%Y-%m")
REMAINING_DAYS = MONTH_DAYS - TODAY.day + 1


def _server(label: str, site: str, iid: str, ak: str | None = None, stop_mode: str = "StopCharging") -> int:
    return repo.upsert_server(
        {
            "label": label,
            "access_key_id": ak or f"LTAI5tFake{label}",
            "access_key_secret": "fake-secret-for-test",
            "region_id": "ap-southeast-1" if site == "international" else "cn-hongkong",
            "site": site,
            "instance_id": iid,
            "quota_gb": 200,
            "threshold_gb": 188,
            "stop_mode": stop_mode,
        }
    )


def _clear() -> None:
    db.init_db()
    for table in (
        "servers",
        "bill_daily",
        "cost_days",
        "cost_accounts",
        "shift_groups",
        "shift_members",
        "balance_groups",
        "balance_members",
        "keepalives",
    ):
        db.execute(f"DELETE FROM {table}")
    db.execute(
        "DELETE FROM settings WHERE key IN "
        "('cost_targets','cost_instance_targets','cost_target_intl','cost_target_cn','cost_refresh_time',"
        "'cost_last_auto_day','cost_price_days')"
    )
    # 用例默认给国际站一条 0.5 目标线（真实默认两站都为空 = 不限制，见 test_no_target_by_default）
    db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('cost_target_intl', '0.5')")


def _raw(day: str, iid: str, item: str, service: float, pay: float, *, name: str = "PayAsYouGoBill", code: str = "") -> dict:
    out = {
        "BillingDate": day,
        "InstanceID": iid,
        "BillingItem": item,
        "Item": name,
        "ServicePeriod": service,
        "Usage": service / 3600,
        "UsageUnit": "Hour",
        "PretaxAmount": pay,
        "PretaxGrossAmount": pay,
        "Currency": "USD",
        "SubscriptionType": "PayAsYouGo",
    }
    if code:
        out["BillingItemCode"] = code
    return out


def _seed_account(
    server: dict,
    per_day: list[dict],
    site: str = "international",
    currency: str = "USD",
    owner_id: str = "",
) -> str:
    key = cost.account_key(server)
    now = int(dt.datetime.now().timestamp())
    by_day: dict[str, list[dict]] = {}
    for raw in per_day:
        by_day.setdefault(raw["BillingDate"], []).append(raw)
    for day, day_rows in by_day.items():
        rows = cost._normalize_rows(day_rows)
        cost._store_day(key, day, rows, now)
        db.execute(
            "INSERT INTO cost_days(account_key, day, fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(account_key, day) DO UPDATE SET fetched_at=excluded.fetched_at",
            (key, day, now),
        )
    cost._save_state(
        key,
        site=site,
        currency=currency,
        fetched_at=now,
        last_day=per_day[-1]["BillingDate"] if per_day else "",
        error="",
        error_at=0,
        owner_id=owner_id,
    )
    return key


def _item(snap: dict, server_id: int) -> dict:
    return [it for it in snap["items"] if it["server_id"] == server_id][0]


class CostTest(unittest.TestCase):
    def setUp(self) -> None:
        _clear()

    def test_normalize_skips_wipezero_and_aggregates(self) -> None:
        raw = [
            _raw("2026-12-01", "i-a", "云服务器配置", 12 * 3600, 0.00816),
            _raw("2026-12-01", "i-a", "云服务器配置", 12 * 3600, 0.00816),
            _raw("2026-12-01", "i-a", "云服务器配置", 0, -0.01632, name="WipeZero"),
            _raw("2026-12-01", "i-a", "系统盘大小", 86400, 0.0033432),
        ]
        rows = cost._normalize_rows(raw)
        self.assertEqual(len(rows), 2)
        compute = [r for r in rows if r["billing_item"] == "云服务器配置"][0]
        self.assertAlmostEqual(compute["service_seconds"], 24 * 3600)
        self.assertAlmostEqual(compute["pretax_amount"], 0.01632)
        disk = [r for r in rows if r["billing_item"] == "系统盘大小"][0]
        self.assertAlmostEqual(disk["pretax_amount"], 0.0033432)
        self.assertTrue(all(r["item_name"] != "WipeZero" for r in rows))

    def test_dry_run_refresh_and_snapshot(self) -> None:
        a = _server("A", "international", "i-aaa")
        b = _server("B", "china", "i-bbb")
        result = cost.refresh_all(force=True)
        self.assertGreaterEqual(result["fetched_days"], cost.WINDOW_DAYS)
        snap = cost.snapshot()
        self.assertTrue(snap["has_data"])
        self.assertEqual(snap["params"]["price_days"], 7)
        intl = _item(snap, a)
        self.assertEqual(intl["site"], "international")
        self.assertEqual(intl["currency"], "USD")
        # 近 30 天完整账单 + 当天部分日共 31 天；单价样本仍只用 7 个完整日
        self.assertEqual(intl["days_observed"], cost.WINDOW_DAYS + 1)
        self.assertEqual(intl["price_days_used"], 7)
        self.assertGreater(intl["open_hourly"], 0.0005)
        self.assertGreaterEqual(intl["open_hourly_p90"], intl["open_hourly"])
        self.assertLess(intl["idle_hourly"], intl["open_hourly"])
        self.assertNotIn("fixed_monthly", intl)
        self.assertGreater(intl["projected_month"], 0)
        # 没有托管配置：未出账小时从当天账本截至时刻算到 24 点，再加上未来整日
        self.assertEqual(intl["hosting_mode"], "none")
        today_rows = [
            dict(r)
            for r in db.query(
                "SELECT * FROM bill_daily WHERE account_key=? AND billing_date=?",
                (cost.account_key(repo.get_server(a)), TODAY.isoformat()),
            )
        ]
        cutoff_hours = cost._fixed_seconds_by_day(today_rows).get(TODAY.isoformat(), 0.0) / 3600.0
        expected_open = (REMAINING_DAYS - 1) * 24.0 + max(0.0, 24.0 - cutoff_hours)
        self.assertAlmostEqual(intl["remaining_open_hours"], expected_open, places=2)
        china = _item(snap, b)
        self.assertEqual(china["currency"], "CNY")
        self.assertGreater(china["open_hourly"], intl["open_hourly"])
        # 国际站账号带 0.5 线，国内站没有
        lines = {acc["site"]: acc["target_line"] for acc in snap["accounts"]}
        self.assertEqual(lines["international"], 0.5)
        self.assertIsNone(lines["china"])

    def test_recommend_per_account_and_line(self) -> None:
        a = _server("A", "international", "i-aaa")
        b = _server("B", "international", "i-bbb")
        c = _server("C", "china", "i-ccc")
        # 固定在当月 15 日：避免月底 29–31 日干跑模拟账单自然超出 $0.50 免单线导致日期相关误报
        orig_today = cost._today
        mid_day = dt.date(TODAY.year, TODAY.month, 15)
        cost._today = lambda _cfg=None: mid_day  # type: ignore[assignment]
        try:
            cost.refresh_all(force=True)
            rec = cost.recommend([a, b, c])
            intl_accounts = [acct for acct in rec["accounts"] if acct["site"] == "international"]
            self.assertEqual(len(intl_accounts), 2)
            for acct in intl_accounts:
                self.assertTrue(acct["feasible"])
                self.assertEqual(acct["target_line"], 0.5)
                self.assertEqual(acct["price_days"], 7)
                member = acct["members"][0]
                self.assertGreater(member["recommended_hours"], 0)
                self.assertLessEqual(member["recommended_hours"], 24)
                # 按推荐时长估算的月费不能超过 0.5 线
                self.assertLessEqual(member["estimated_monthly"], 0.5 + 1e-6)
                self.assertEqual(member["reason"], "")
            china = [acct for acct in rec["accounts"] if acct["site"] == "china"][0]
            self.assertIsNone(china["feasible"])
            self.assertIsNone(china["target_line"])
            self.assertEqual(china["limit_source"], "none")
            # 未设上限即不限制：每日最长 24 小时
            self.assertEqual(china["members"][0]["recommended_hours"], 24.0)
            # 留空 = 不限制
            # 国内站通过全局参数设自定义目标后可反推（费用分析与组队建议共用同一份）
            cost.save_params({"target_cn": 3.0})
            rec_custom = cost.recommend([c])
            cn = [acct for acct in rec_custom["accounts"] if acct["site"] == "china"][0]
            self.assertTrue(cn["feasible"])
            self.assertEqual(cn["target_line"], 3.0)
            self.assertGreater(cn["members"][0]["recommended_hours"], 0)
            self.assertEqual(cost.snapshot()["params"]["target_cn"], 3.0)
            # 国际站也可自定义；留空 = 不限制（不是恢复默认 0.5）
            cost.save_params({"target_intl": "1.2"})
        finally:
            cost._today = orig_today
        self.assertEqual(cost.global_params()["target_intl"], 1.2)
        cost.save_params({"target_intl": ""})
        self.assertIsNone(cost.global_params()["target_intl"])
        self.assertIsNone(cost.target_line_for("k", "international", "USD"))
        rec_open = [acct for acct in cost.recommend([a])["accounts"] if acct["site"] == "international"][0]
        self.assertIsNone(rec_open["target_line"])
        # 国际站不设目标上限时，按账号整月 < $0.50 免单线给每日最长开机时长
        self.assertEqual(rec_open["limit_source"], "waiver")
        self.assertEqual(rec_open["waiver_threshold"], 0.5)
        self.assertTrue(rec_open["feasible"])
        self.assertGreater(rec_open["members"][0]["recommended_hours"], 0)
        self.assertEqual(rec_open["members"][0]["target_source"], "waiver")
        # 国内站清空同样 = 不限制
        cost.save_params({"target_cn": ""})
        self.assertIsNone(cost.global_params()["target_cn"])

    def test_price_days_setting_and_validation(self) -> None:
        cost.save_params({"price_days": 14})
        self.assertEqual(cost.global_params()["price_days"], 14)
        cost.save_params({"price_days": "3"})
        snap = cost.snapshot()
        self.assertEqual(snap["params"]["price_days"], 3)
        with self.assertRaises(ValueError):
            cost.save_params({"price_days": 5})
        self.assertEqual(cost.global_params()["price_days"], 3)

    def test_price_window_uses_recent_days_and_fallback(self) -> None:
        a = _server("A", "international", "i-a", ak="LTAI5tWindow")
        rows: list[dict] = []
        # 30 天窗口：前 23 天 $0.001/h，最近 7 天 $0.002/h（每天 10h 开机 + $0.0048 盘）
        for index, day in enumerate(DAYS):
            unit = 0.002 if index >= len(DAYS) - 7 else 0.001
            rows.append(_raw(day, "i-a", "云服务器配置", 10 * 3600, round(10 * unit, 6)))
            rows.append(_raw(day, "i-a", "系统盘大小", 86400, 0.0048))
        _seed_account(repo.get_server(a), rows, site="international", currency="USD")
        snap = cost.snapshot()
        item = _item(snap, a)
        # 开机单价 = 计算项 0.002/h + 固定项摊到每小时 0.0048/24=0.0002
        self.assertAlmostEqual(item["open_hourly"], 0.002 + 0.0002, places=6)
        self.assertEqual(item["price_days_used"], 7)
        self.assertFalse(item["price_fallback"])
        # 停机单价 = 盘费 0.0048 / 24 = 0.0002
        self.assertAlmostEqual(item["idle_hourly"], 0.0002, places=6)
        # 切到 30 天参考窗口：计算项均价被旧的 23 天拉低，固定项仍是 0.0002
        cost.save_params({"price_days": 30})
        item30 = _item(cost.snapshot(), a)
        expected = (23 * 10 * 0.001 + 7 * 10 * 0.002) / 300.0 + 0.0002
        self.assertAlmostEqual(item30["open_hourly"], expected, places=6)
        self.assertEqual(item30["price_days_used"], 30)

        # 最近 7 天全部停机（计算小时为 0）→ 回退 30 天取单价
        rows2: list[dict] = []
        for index, day in enumerate(DAYS):
            if index >= len(DAYS) - 7:
                rows2.append(_raw(day, "i-a", "系统盘大小", 86400, 0.0048))
            else:
                rows2.append(_raw(day, "i-a", "云服务器配置", 10 * 3600, 10 * 0.001))
                rows2.append(_raw(day, "i-a", "系统盘大小", 86400, 0.0048))
        _seed_account(repo.get_server(a), rows2, site="international", currency="USD")
        cost.save_params({"price_days": 7})
        fallback_item = _item(cost.snapshot(), a)
        self.assertTrue(fallback_item["price_fallback"])
        self.assertAlmostEqual(fallback_item["open_hourly"], 0.001 + 0.0002, places=6)

    def test_state_based_pricing_classifies_running_and_stopped_days(self) -> None:
        """按天拆开机/停机时段：开机时段取计算项，停机时段取固定项（普通停机取实际停机日）。"""
        a = _server("MIX", "international", "i-mix", ak="LTAI5tMixState", stop_mode="Stop")
        rows: list[dict] = []
        for index, day in enumerate(DAYS):
            if index >= len(DAYS) - 7:
                recent_index = index - (len(DAYS) - 7)
                # 最近 7 天：前 3 天开机 10h@0.001，后 4 天停机（0 小时）但照收规格费 0.002 + 盘 0.003
                if recent_index < 3:
                    rows.append(_raw(day, "i-mix", "云服务器配置", 10 * 3600, 0.01))
                    rows.append(_raw(day, "i-mix", "系统盘大小", 86400, 0.003))
                else:
                    rows.append(_raw(day, "i-mix", "云服务器配置", 0, 0.002))
                    rows.append(_raw(day, "i-mix", "系统盘大小", 86400, 0.003))
            else:
                rows.append(_raw(day, "i-mix", "云服务器配置", 10 * 3600, 0.005))
                rows.append(_raw(day, "i-mix", "系统盘大小", 86400, 0.003))
        _seed_account(repo.get_server(a), rows, site="international", currency="USD")
        item = _item(cost.snapshot(), a)
        self.assertEqual(item["days_observed"], cost.WINDOW_DAYS)
        self.assertEqual(item["price_days_used"], 7)
        self.assertEqual(item["open_days_used"], 3)
        # 有停机时段的天 = 混用日（开机 10h / 停机 14h）3 天 + 整天停机 4 天 = 7 天
        self.assertEqual(item["idle_days_used"], 7)
        # 开机单价只算 3 个开机日：0.01 × 3 ÷ 30h = 0.001（停机日的 0.002 不再摊进来）；
        # 再加固定项（盘 0.003/天 ÷ 24 = 0.000125）摊到每小时
        self.assertAlmostEqual(item["open_hourly"], 0.001 + 0.003 / 24.0, places=6)
        # 停机单价只算 4 个停机日：(0.002 + 0.003) ÷ 24
        self.assertAlmostEqual(item["idle_hourly"], 0.005 / 24.0, places=6)
        self.assertFalse(item["price_fallback"])

        # 新开账号只有 2 天账单：实测天数、参考窗口都按真实天数显示，不硬凑 7 天
        b = _server("NEW", "international", "i-new", ak="LTAI5tNewAccount")
        rows_new: list[dict] = []
        for day in DAYS[-2:]:
            rows_new.append(_raw(day, "i-new", "云服务器配置", 10 * 3600, 10 * 0.001))
            rows_new.append(_raw(day, "i-new", "系统盘大小", 86400, 0.003))
        _seed_account(repo.get_server(b), rows_new, site="international", currency="USD")
        new_item = _item(cost.snapshot(), b)
        self.assertEqual(new_item["days_observed"], 2)
        self.assertEqual(new_item["price_days_used"], 2)
        self.assertEqual(new_item["open_days_used"], 2)
        self.assertAlmostEqual(new_item["open_hourly"], 0.001 + 0.003 / 24.0, places=6)

    def test_is_compute_recognizes_english_billing_item(self) -> None:
        """国际站账单的实例规格计费项是英文，也要识别为计算项（否则国际站实例算不出开机单价）。"""
        self.assertTrue(cost.is_compute({"billing_item": "云服务器配置"}))
        self.assertTrue(cost.is_compute({"billing_item": "Cloud server configuration"}))
        self.assertTrue(cost.is_compute({"billing_item": "CLOUD SERVER CONFIGURATION"}))
        self.assertFalse(cost.is_compute({"billing_item": "System Disk Size"}))
        self.assertFalse(cost.is_compute({"billing_item": "ImageOS"}))

        # 端到端：英文账单也能算出开机单价，不再显示「暂无开机样本」
        a = _server("INTL-EN", "international", "i-intl-en", ak="LTAI5tIntlEn")
        rows = []
        for day in DAYS[-2:]:
            rows.append(_raw(day, "i-intl-en", "Cloud server configuration", 12 * 3600, 12 * 0.001))
            rows.append(_raw(day, "i-intl-en", "System Disk Size", 86400, 0.003))
        _seed_account(repo.get_server(a), rows, site="international", currency="USD")
        item = _item(cost.snapshot(), a)
        self.assertIsNotNone(item["open_hourly"])
        self.assertAlmostEqual(item["open_hourly"], 0.001 + 0.003 / 24.0, places=6)

    def test_is_compute_uses_billing_item_code_regardless_of_language(self) -> None:
        """BillingItemCode=InstanceType 是稳定标识，名称语言无关也要认成计算项（根治漏判）。"""
        # 名称是任意语言（这里用无意义串），只要 code=InstanceType 就认
        self.assertTrue(cost.is_compute({"billing_item": "Nubecfg", "billing_item_code": "InstanceType"}))
        self.assertTrue(cost.is_compute({"billing_item": "Nubecfg", "BillingItemCode": "InstanceType"}))
        self.assertTrue(cost.is_compute({"billing_item": "Nubecfg", "billing_item_code": "INSTANCETYPE"}))
        # 非计算项的 code 不误判
        self.assertFalse(cost.is_compute({"billing_item": "System Disk Size", "billing_item_code": "SystemDiskSize"}))
        self.assertFalse(cost.is_compute({"billing_item": "ImageOS", "billing_item_code": "ImageOS"}))

        # 端到端：名称语言无关、仅靠 code 也能算出开机单价
        a = _server("INTL-CODE", "international", "i-intl-code", ak="LTAI5tIntlCode")
        rows = []
        for day in DAYS[-2:]:
            rows.append(_raw(day, "i-intl-code", "Nubecfg", 12 * 3600, 12 * 0.001, code="InstanceType"))
            rows.append(_raw(day, "i-intl-code", "System Disk Size", 86400, 0.003, code="SystemDiskSize"))
        _seed_account(repo.get_server(a), rows, site="international", currency="USD")
        item = _item(cost.snapshot(), a)
        self.assertIsNotNone(item["open_hourly"])
        self.assertAlmostEqual(item["open_hourly"], 0.001 + 0.003 / 24.0, places=6)

    def test_instance_target_overrides_global(self) -> None:
        day = DAYS[-1]
        a = _server("OWN", "international", "i-own", ak="LTAI5tOwnTarget")
        rows = [
            _raw(day, "i-own", "云服务器配置", 10 * 3600, 10 * 0.001),
            _raw(day, "i-own", "系统盘大小", 86400, 0.003),
        ]
        _seed_account(repo.get_server(a), rows, site="international", currency="USD")
        # 全局目标 0.5；未设实例目标时跟随全局
        item = _item(cost.snapshot(), a)
        self.assertEqual(item["global_target"], 0.5)
        self.assertIsNone(item["instance_target"])
        self.assertEqual(item["target_line"], 0.5)

        # 设更低的实例目标：权重高于全局
        saved = cost.save_instance_targets({str(a): "0.2"})
        self.assertEqual(saved[a], 0.2)
        item2 = _item(cost.snapshot(), a)
        self.assertEqual(item2["instance_target"], 0.2)
        self.assertEqual(item2["global_target"], 0.5)
        self.assertEqual(item2["target_line"], 0.2)

        # 推荐按实例目标单独算：成员目标 0.1、来源 instance；账号层不参与预算池
        rec = cost.recommend([a])
        acct = rec["accounts"][0]
        self.assertTrue(acct["instance_targets_only"])
        self.assertIsNone(acct["target_line"])
        self.assertIsNone(acct["base_monthly"])
        self.assertIsNone(acct["budget_monthly"])
        member = acct["members"][0]
        self.assertEqual(member["target_line"], 0.2)
        self.assertEqual(member["target_source"], "instance")
        self.assertIsNotNone(member["recommended_hours"])
        self.assertGreater(member["recommended_hours"], 0)
        self.assertLessEqual(member["estimated_monthly"], 0.2 + 1e-6)

        # 清空实例目标 → 回到跟随全局
        cost.save_instance_targets({str(a): ""})
        item3 = _item(cost.snapshot(), a)
        self.assertIsNone(item3["instance_target"])
        self.assertEqual(item3["target_line"], 0.5)
        with self.assertRaises(ValueError):
            cost.save_instance_targets({str(a): "-1"})
        # 未知实例忽略
        self.assertEqual(cost.save_instance_targets({"999999": "1.0"}), {})

    def test_projection_uses_hosting_schedule_and_recomputes(self) -> None:
        day = DAYS[-1]
        # 统一单价：开机 $0.001/h；盘费 $0.048/天 → 固定小时费 $0.002/h；节省停机
        def seed_one(label: str, iid: str, ak: str | None = None) -> int:
            sid = _server(label, "international", iid, ak=ak)
            rows = [
                _raw(day, iid, "云服务器配置", 10 * 3600, 10 * 0.001),
                _raw(day, iid, "系统盘大小", 86400, 0.048),
            ]
            _seed_account(repo.get_server(sid), rows, site="international", currency="USD")
            return sid

        # 1) 单机保活：每天 08:00–20:00（12h）
        ka_sid = seed_one("KEEP", "i-keep", ak="LTAI5tKeep")
        ka_id = repo.add_keepalive(ka_sid, True, start_time="08:00", end_time="20:00")
        snap = cost.snapshot()
        item = _item(snap, ka_sid)
        self.assertEqual(item["hosting_mode"], "keepalive")
        self.assertAlmostEqual(item["remaining_open_hours"], 12.0 * REMAINING_DAYS)
        self.assertAlmostEqual(item["remaining_idle_hours"], 12.0 * REMAINING_DAYS)
        # 开机单价 = 计算 0.001 + 盘费摊到每小时 0.002 = 0.003；停机单价 = 0.002
        self.assertAlmostEqual(item["open_hourly"], 0.003, places=6)
        expected = item["month_to_date"] + 12.0 * REMAINING_DAYS * 0.003 + 12.0 * REMAINING_DAYS * 0.002
        self.assertAlmostEqual(item["projected_month"], expected, places=5)

        # 实时性：把窗口改成 08:00–14:00（6h）→ 不重新拉账单，剩余小时与预测立即重算
        repo.update_keepalive(ka_id, enabled=True, start_time="08:00", end_time="14:00")
        item2 = _item(cost.snapshot(), ka_sid)
        self.assertAlmostEqual(item2["remaining_open_hours"], 6.0 * REMAINING_DAYS)
        expected2 = item2["month_to_date"] + 6.0 * REMAINING_DAYS * 0.003 + 18.0 * REMAINING_DAYS * 0.002
        self.assertAlmostEqual(item2["projected_month"], expected2, places=5)
        self.assertNotAlmostEqual(item2["projected_month"], item["projected_month"], places=4)

    def test_projection_shift_balance_and_unhosted(self) -> None:
        day = DAYS[-1]

        def seed_pair(prefix: str, ak: str) -> tuple[int, int]:
            ids = []
            rows = []
            for suffix in ("1", "2"):
                iid = f"i-{prefix}{suffix}"
                sid = _server(f"{prefix}{suffix}", "international", iid, ak=ak)
                rows.extend(
                    [
                        _raw(day, iid, "云服务器配置", 12 * 3600, 12 * 0.001),
                        _raw(day, iid, "系统盘大小", 86400, 0.048),
                    ]
                )
                ids.append(sid)
            # 同账号两条实例的日明细要一起写入（_store_day 会整账号整天替换）
            _seed_account(repo.get_server(ids[0]), rows, site="international", currency="USD")
            return ids[0], ids[1]

        # 一天一轮换班组：00–12 / 12–24，各 12h/天
        d1, d2 = seed_pair("DAY", "LTAI5tShiftDay")
        repo.upsert_group(
            {
                "name": "一天一轮",
                "enabled": True,
                "cycle": "day",
                "members": [
                    {"server_id": d1, "start_time": "00:00", "end_time": "12:00", "hours": 12},
                    {"server_id": d2, "start_time": "12:00", "end_time": "00:00", "hours": 12},
                ],
            }
        )
        snap = cost.snapshot()
        for sid in (d1, d2):
            item = _item(snap, sid)
            self.assertEqual(item["hosting_mode"], "shift")
            self.assertAlmostEqual(item["remaining_open_hours"], 12.0 * REMAINING_DAYS)

        # 一月一轮换班组 + 运行窗口 08:00–20:00（12h/天）：1–15 号 / 16–月末
        m1, m2 = seed_pair("MON", "LTAI5tShiftMon")
        repo.upsert_group(
            {
                "name": "一月一轮",
                "enabled": True,
                "cycle": "month",
                "window_start": "08:00",
                "window_end": "20:00",
                "members": [
                    {"server_id": m1, "start_day": 1, "end_day": 15, "enabled": True},
                    {"server_id": m2, "start_day": 16, "end_day": MONTH_DAYS, "enabled": True},
                ],
            }
        )
        snap = cost.snapshot()
        days1 = sum(1 for d in range(TODAY.day, MONTH_DAYS + 1) if d <= 15)
        days2 = sum(1 for d in range(TODAY.day, MONTH_DAYS + 1) if d >= 16)
        item_m1 = _item(snap, m1)
        item_m2 = _item(snap, m2)
        self.assertEqual(item_m1["hosting_mode"], "shift")
        self.assertAlmostEqual(item_m1["remaining_open_hours"], days1 * 12.0)
        self.assertAlmostEqual(item_m2["remaining_open_hours"], days2 * 12.0)
        # 未当班的日子按停机单价算
        self.assertAlmostEqual(
            item_m2["remaining_idle_hours"],
            REMAINING_DAYS * 24.0 - days2 * 12.0,
        )
        expected_m2 = (
            item_m2["month_to_date"]
            + days2 * 12.0 * 0.003
            + (REMAINING_DAYS * 24.0 - days2 * 12.0) * 0.002
        )
        self.assertAlmostEqual(item_m2["projected_month"], expected_m2, places=5)

        # 均衡组：按 24h/天
        b1, b2 = seed_pair("BAL", "LTAI5tBalance")
        repo.upsert_balance_group(
            {
                "name": "均衡",
                "enabled": True,
                "interval_minutes": 60,
                "diff_gb": 10,
                "min_duty_minutes": 30,
                "members": [
                    {"server_id": b1, "off_action": "stop"},
                    {"server_id": b2, "off_action": "stop"},
                ],
            }
        )
        snap = cost.snapshot()
        for sid in (b1, b2):
            item = _item(snap, sid)
            self.assertEqual(item["hosting_mode"], "balance")
            self.assertAlmostEqual(item["remaining_open_hours"], REMAINING_DAYS * 24.0)
            self.assertEqual(item["remaining_idle_hours"], 0)

        # 未托管：24h/天
        u = _server("FREE", "international", "i-free", ak="LTAI5tFree")
        rows = [
            _raw(day, "i-free", "云服务器配置", 24 * 3600, 24 * 0.001),
            _raw(day, "i-free", "系统盘大小", 86400, 0.048),
        ]
        _seed_account(repo.get_server(u), rows, site="international", currency="USD")
        item_u = _item(cost.snapshot(), u)
        self.assertEqual(item_u["hosting_mode"], "none")
        self.assertAlmostEqual(item_u["remaining_open_hours"], REMAINING_DAYS * 24.0)
        self.assertAlmostEqual(
            item_u["projected_month"],
            item_u["month_to_date"] + REMAINING_DAYS * 24.0 * 0.003,
            places=5,
        )

    def test_keepalive_day_range_limits_remaining_days(self) -> None:
        day = DAYS[-1]
        sid = _server("RANGE", "international", "i-range", ak="LTAI5tRange")
        rows = [
            _raw(day, "i-range", "云服务器配置", 10 * 3600, 10 * 0.001),
            _raw(day, "i-range", "系统盘大小", 86400, 0.048),
        ]
        _seed_account(repo.get_server(sid), rows, site="international", currency="USD")
        # 只在 1–10 日运行：今天已过 10 号时应为 0 小时
        repo.add_keepalive(sid, True, start_time="00:00", end_time="00:00", start_day=1, end_day=10)
        item = _item(cost.snapshot(), sid)
        expected_days = sum(1 for d in range(TODAY.day, MONTH_DAYS + 1) if d <= 10)
        self.assertAlmostEqual(item["remaining_open_hours"], expected_days * 24.0)

    def test_account_projection_equals_members_sum(self) -> None:
        a = _server("A", "international", "i-a", ak="LTAI5tAcctSum")
        b = _server("B", "international", "i-b", ak="LTAI5tAcctSum")
        rows = []
        for iid in ("i-a", "i-b"):
            rows.extend(
                [
                    _raw(DAYS[-1], iid, "云服务器配置", 12 * 3600, 0.012),
                    _raw(DAYS[-1], iid, "系统盘大小", 86400, 0.003),
                ]
            )
        _seed_account(repo.get_server(a), rows)
        snap = cost.snapshot()
        acct = [acc for acc in snap["accounts"] if acc["site"] == "international"][0]
        items = [_item(snap, a), _item(snap, b)]
        expected = acct["month_to_date"] + sum(
            it["projected_month"] - it["month_to_date"] for it in items
        )
        self.assertAlmostEqual(acct["projected_month"], expected, places=5)

    def test_shared_account_and_group_floor(self) -> None:
        day = DAYS[-1]
        a = _server("A", "international", "i-a", ak="LTAI5tSameAccount")
        b = _server("B", "international", "i-b", ak="LTAI5tSameAccount")
        out = _server("OUT", "international", "i-out", ak="LTAI5tOther")
        # 手写账单：A 每天 12h @ $0.0007、B 每天 12h @ $0.0007、组外实例 OUT 每天 4h @ $0.0007、账号固定盘费 $0.003/天
        rows = []
        for server in (repo.get_server(a), repo.get_server(b), repo.get_server(out)):
            iid = server["instance_id"]
            hours = 4 if iid == "i-out" else 12
            pay = round(hours * 0.0007, 6)
            rows.append(_raw(day, iid, "云服务器配置", hours * 3600, pay))
        rows.append(_raw(day, "i-out", "系统盘大小", 86400, 0.003))
        _seed_account(repo.get_server(a), rows, site="international", currency="USD")

        rec = cost.recommend([a, b])
        self.assertEqual(len(rec["accounts"]), 1)
        acct = rec["accounts"][0]
        # 月中口径：保底 = (盘 0.003 + 组外计算 4h×0.0007) × 到月底剩余天数（今日账本截至时刻 + 之后整日）
        rem_days = acct["future_days"] + acct["remaining_today_hours"] / 24.0
        self.assertAlmostEqual(acct["base_monthly"], (0.003 + 4 * 0.0007) * rem_days, places=5)
        self.assertAlmostEqual(
            acct["budget_monthly"], 0.5 - acct["month_to_date"] - acct["base_monthly"], places=5
        )
        self.assertTrue(acct["feasible"])
        self.assertEqual(len(acct["members"]), 2)
        expected_raw = cost._max_daily_hours(
            acct["budget_monthly"], 2 * 0.0007, acct["remaining_today_hours"], acct["future_days"]
        )
        expected = min(24.0, int(expected_raw * 10) / 10.0)
        for member in acct["members"]:
            self.assertLessEqual(member["estimated_monthly"], 0.5)
            self.assertAlmostEqual(member["recommended_hours"], expected, delta=0.11)
            self.assertAlmostEqual(
                member["recommended_month_hours"],
                round(min(expected, acct["remaining_today_hours"]) + expected * acct["future_days"], 2),
                places=2,
            )

    def test_duplicate_instance_not_double_counted(self) -> None:
        day = DAYS[-1]
        a = _server("A", "international", "i-dup", ak="LTAI5tDupInstance")
        b = _server("B", "international", "i-dup", ak="LTAI5tDupInstance")
        rows = [
            _raw(day, "i-dup", "云服务器配置", 12 * 3600, 0.0084),
            _raw(day, "i-dup", "系统盘大小", 86400, 0.003),
        ]
        _seed_account(repo.get_server(a), rows)
        snap = cost.snapshot()
        acct = [acc for acc in snap["accounts"] if acc["site"] == "international"][0]
        item_a = _item(snap, a)
        # 账号预测只算一份：等于单条实例预测（不双算剩余小时）
        self.assertEqual(acct["instance_count"], 1)
        self.assertAlmostEqual(acct["projected_month"], item_a["projected_month"], places=6)
        self.assertAlmostEqual(acct["global_pool_projected"], item_a["projected_month"], places=6)
        # 组队建议里重复添加同一实例：预算与建议时长和只选一台完全一致
        single = cost.recommend([a])
        both = cost.recommend([a, b])
        self.assertEqual(len(both["accounts"]), 1)
        self.assertAlmostEqual(both["accounts"][0]["budget_monthly"], single["accounts"][0]["budget_monthly"], places=6)
        self.assertEqual(len(both["members"]), 2)
        self.assertEqual(both["members"][0]["recommended_hours"], single["members"][0]["recommended_hours"])
        self.assertEqual(both["members"][1]["recommended_hours"], single["members"][0]["recommended_hours"])

    def test_owner_id_merges_same_cloud_account_and_global_target_is_account_level(self) -> None:
        day = DAYS[-1]
        a = _server("A", "international", "i-ak1", ak="LTAI5tGovAccountAk1")
        b = _server("B", "international", "i-ak2", ak="LTAI5tGovAccountAk2")
        rows = [
            _raw(day, "i-ak1", "云服务器配置", 12 * 3600, 0.0084),
            _raw(day, "i-ak1", "系统盘大小", 86400, 0.003),
            _raw(day, "i-ak2", "云服务器配置", 12 * 3600, 0.0084),
            _raw(day, "i-ak2", "系统盘大小", 86400, 0.003),
        ]
        # 两个 AK 属于同一个阿里云账号（OwnerID 相同），各自拉到的是同一份账号账单
        _seed_account(repo.get_server(a), rows, owner_id="99887766")
        _seed_account(repo.get_server(b), rows, owner_id="99887766")
        snap = cost.snapshot()
        accts = [acc for acc in snap["accounts"] if acc["site"] == "international"]
        self.assertEqual(len(accts), 1)
        acct = accts[0]
        item_a, item_b = _item(snap, a), _item(snap, b)
        expected_mtd = (item_a["month_to_date"] or 0) + (item_b["month_to_date"] or 0)
        self.assertAlmostEqual(acct["month_to_date"], expected_mtd, places=6)
        expected_proj = expected_mtd + (item_a["projected_month"] - item_a["month_to_date"]) + (
            item_b["projected_month"] - item_b["month_to_date"]
        )
        self.assertAlmostEqual(acct["projected_month"], expected_proj, places=6)
        self.assertAlmostEqual(acct["global_pool_projected"], expected_proj, places=6)
        # 两个 AK 的组队建议合并成一个账号预算池
        rec = cost.recommend([a, b])
        self.assertEqual(len(rec["accounts"]), 1)
        self.assertEqual(len(rec["accounts"][0]["members"]), 2)

        # 全局目标是账号级预算：两台各自低于目标线但合计超线 → 两行都标超上限
        each = min(item_a["projected_month"] or 0.0, item_b["projected_month"] or 0.0)
        total = expected_proj
        cost.save_params({"target_intl": round(each + (total - each) / 2.0, 4)})
        snap2 = cost.snapshot()
        a2, b2 = _item(snap2, a), _item(snap2, b)
        self.assertEqual(a2["target_source"], "global")
        self.assertEqual(b2["target_source"], "global")
        self.assertTrue(a2["over_target"])
        self.assertTrue(b2["over_target"])
        self.assertGreater(a2["global_pool_projected"], a2["target_line"])
        self.assertLess(a2["projected_month"], a2["target_line"])  # 单看自己并未超线

        # 给 B 单独设实例目标后：B 按实例目标判定，A 跟随全局的池子不再含 B 的费用
        own_line = round(float(b2["projected_month"] or 0.0) + 1.0, 4)
        cost.save_instance_targets({str(b): own_line})
        snap3 = cost.snapshot()
        a3, b3 = _item(snap3, a), _item(snap3, b)
        self.assertEqual(b3["target_source"], "instance")
        self.assertFalse(b3["over_target"])
        self.assertEqual(a3["target_source"], "global")
        self.assertAlmostEqual(a3["global_pool_projected"], a3["projected_month"], places=6)
        self.assertFalse(a3["over_target"])

    def test_mixed_targets_floor_excludes_instance_target_fixed_cost(self) -> None:
        day = DAYS[-1]
        a = _server("A", "international", "i-shared", ak="LTAI5tMixedFloor")
        b = _server("B", "international", "i-own", ak="LTAI5tMixedFloor")
        rows = [
            _raw(day, "i-shared", "云服务器配置", 12 * 3600, 0.0084),
            _raw(day, "i-shared", "系统盘大小", 86400, 0.003),
            _raw(day, "i-own", "云服务器配置", 12 * 3600, 0.0084),
            _raw(day, "i-own", "系统盘大小", 86400, 0.03),
        ]
        _seed_account(repo.get_server(a), rows)
        cost.save_instance_targets({str(b): 1.5})
        rec = cost.recommend([a, b])
        acct = rec["accounts"][0]
        # 全局地板只含跟随全局的 A 的固定项（$0.003/天），不再混入 B 的 $0.03/天盘费
        rem_days = acct["future_days"] + acct["remaining_today_hours"] / 24.0
        self.assertAlmostEqual(acct["base_monthly"], 0.003 * rem_days, places=5)
        self.assertAlmostEqual(
            acct["budget_monthly"], 0.5 - acct["month_to_date"] - acct["base_monthly"], places=5
        )
        self.assertTrue(acct["feasible"])
        members = {m["label"]: m for m in acct["members"]}
        self.assertEqual(members["A"]["target_source"], "global")
        self.assertEqual(members["B"]["target_source"], "instance")
        self.assertAlmostEqual(members["B"]["target_line"], 1.5, places=4)
        self.assertIsNotNone(members["B"]["recommended_hours"])
        self.assertLessEqual(members["B"]["estimated_monthly"], 1.5)

    def test_infeasible_when_floor_over_line(self) -> None:
        day = DAYS[-1]
        a = _server("A", "international", "i-a", ak="LTAI5tRichDisk")
        rows = [
            _raw(day, "i-a", "云服务器配置", 12 * 3600, 0.0084),
            # 每天 $0.60 盘费：哪怕在 1 号或月末最后一天，仅保底盘费也必然超过 $0.50 免单线
            _raw(day, "i-a", "系统盘大小", 86400, 0.60),
        ]
        _seed_account(repo.get_server(a), rows, site="international", currency="USD")
        rec = cost.recommend([a])
        acct = rec["accounts"][0]
        self.assertFalse(acct["feasible"])
        self.assertIn("到月底保底", acct["reason"])
        self.assertGreater(acct["month_to_date"] + acct["base_monthly"], 0.5)
        self.assertEqual(acct["members"][0]["recommended_hours"], 0)

    def test_stop_mode_idle_hourly_and_normal_stop_floor(self) -> None:
        day = DAYS[-1]
        # 节省停机：停机小时费只算盘等固定项
        a = _server("SAVE", "international", "i-save", ak="LTAI5tStopModeA", stop_mode="StopCharging")
        rows_save = [
            _raw(day, "i-save", "云服务器配置", 12 * 3600, 0.0084),
            _raw(day, "i-save", "系统盘大小", 86400, 0.003),
        ]
        _seed_account(repo.get_server(a), rows_save, site="international", currency="USD")
        # 普通停机：停机小时费 = 开机小时费 + 固定项 ÷ 24；整月计算费并入全月停机也要花
        b = _server("STOP", "international", "i-stop", ak="LTAI5tStopModeB", stop_mode="Stop")
        rows_stop = [
            _raw(day, "i-stop", "云服务器配置", 12 * 3600, 0.0048),
            _raw(day, "i-stop", "系统盘大小", 86400, 0.001),
        ]
        _seed_account(repo.get_server(b), rows_stop, site="international", currency="USD")

        snap = cost.snapshot()
        save_item = _item(snap, a)
        stop_item = _item(snap, b)
        self.assertEqual(save_item["stop_mode"], "StopCharging")
        self.assertEqual(stop_item["stop_mode"], "Stop")
        self.assertAlmostEqual(save_item["idle_hourly"], 0.003 / 24.0, places=6)
        self.assertAlmostEqual(stop_item["idle_hourly"], 0.0004 + 0.001 / 24.0, places=6)
        self.assertGreater(stop_item["idle_hourly"], save_item["idle_hourly"])

        # 普通停机单台：到月底剩余保底 = (盘 0.001 + 计算 0.0004×24) × 到月底剩余天数
        stop_acct = [acct for acct in cost.recommend([b])["accounts"]][0]
        rem_days = stop_acct["future_days"] + stop_acct["remaining_today_hours"] / 24.0
        self.assertAlmostEqual(
            stop_acct["base_monthly"], (0.001 + 0.0004 * 24) * rem_days, places=5
        )
        self.assertIsNone(stop_acct["feasible"])
        self.assertIn("普通停机", stop_acct["reason"])
        member = stop_acct["members"][0]
        self.assertIsNone(member["recommended_hours"])
        self.assertIn("普通停机", member["reason"])
        self.assertEqual(member["stop_mode"], "Stop")

    def test_wipezero_not_counted_as_spend(self) -> None:
        day = DAYS[-1]
        a = _server("A", "international", "i-a", ak="LTAI5tWipe")
        rows = [
            _raw(day, "i-a", "云服务器配置", 12 * 3600, 0.0084),
            _raw(day, "i-a", "系统盘大小", 86400, 0.003),
            _raw(day, "i-a", "云服务器配置", 0, -0.0114, name="WipeZero"),
        ]
        _seed_account(repo.get_server(a), rows, site="international", currency="USD")
        snap = cost.snapshot()
        item = _item(snap, a)
        self.assertGreater(item["month_to_date"], 0)
        self.assertAlmostEqual(item["month_to_date"], 12 * 0.0007 + 0.003, places=4)


    def test_today_partial_ledger_keeps_prediction_stable_any_refresh_time(self) -> None:
        """当天部分日：已出 MTD 含当天已出账部分，剩余从账本截至时刻算起，
        不同时刻重新分析（账本截至 12 点 vs 20 点）预测到月底的值不变，不会重复计当天。"""
        sid = _server("PART", "international", "i-part", ak="LTAI5tPartialToday")
        # 7 个完整历史日：开机 16h @ 0.001 + 盘 24h @ 0.002 → 固定小时费 0.002/h
        base_rows: list[dict] = []
        for offset in range(1, 8):
            day = (TODAY - dt.timedelta(days=offset)).isoformat()
            base_rows.extend(
                [
                    _raw(day, "i-part", "云服务器配置", 16 * 3600, 0.016),
                    _raw(day, "i-part", "系统盘大小", 86400, 0.048),
                ]
            )
        # 只运行 08:00–24:00（16h/天）
        repo.add_keepalive(sid, True, start_time="08:00", end_time="00:00")
        future_days = MONTH_DAYS - TODAY.day

        def seed_partial(cutoff_hours: float, compute_hours: float) -> dict:
            today_rows = [
                _raw(TODAY.isoformat(), "i-part", "云服务器配置", compute_hours * 3600, compute_hours * 0.001),
                _raw(
                    TODAY.isoformat(),
                    "i-part",
                    "系统盘大小",
                    cutoff_hours * 3600,
                    0.048 * cutoff_hours / 24.0,
                ),
            ]
            _seed_account(repo.get_server(sid), base_rows + today_rows, site="international", currency="USD")
            snap = cost.snapshot()
            return _item(snap, sid)

        # 12:00 账本截至：当天已开机 4h（08–12）；剩余窗口 12h、剩余固定 12h
        item_noon = seed_partial(12.0, 4.0)
        self.assertEqual(item_noon["price_days_used"], 7)  # 当天部分日不进单价样本
        self.assertAlmostEqual(item_noon["open_hourly"], 0.003, places=6)
        self.assertAlmostEqual(item_noon["remaining_open_hours"], 12.0 + future_days * 16.0, places=2)
        self.assertAlmostEqual(
            item_noon["projected_month"],
            item_noon["month_to_date"] + (12.0 + future_days * 16.0) * 0.001 + (12.0 + future_days * 24.0) * 0.002,
            places=5,
        )

        # 20:00 账本截至：当天已开机 12h；剩余窗口 4h、剩余固定 4h
        item_evening = seed_partial(20.0, 12.0)
        self.assertAlmostEqual(item_evening["remaining_open_hours"], 4.0 + future_days * 16.0, places=2)
        self.assertAlmostEqual(
            item_evening["projected_month"],
            item_evening["month_to_date"] + (4.0 + future_days * 16.0) * 0.001 + (4.0 + future_days * 24.0) * 0.002,
            places=5,
        )
        # 两个刷新时刻的最终预测一致（12h 的部分日已出与剩余互补）
        self.assertAlmostEqual(item_noon["projected_month"], item_evening["projected_month"], places=6)

    def test_incomplete_yesterday_rollover_counts_remainder(self) -> None:
        """跨 0 点还没刷新到昨天终账时：昨天的部分日按未出全处理，剩余小时补进预测。"""
        if TODAY.day == 1:
            self.skipTest("月初 1 号昨天属于上个月，不参与本月预测")
        sid = _server("ROLL", "international", "i-roll", ak="LTAI5tRolloverMidnight")
        base_rows: list[dict] = []
        for offset in range(2, 9):
            day = (TODAY - dt.timedelta(days=offset)).isoformat()
            base_rows.extend(
                [
                    _raw(day, "i-roll", "云服务器配置", 16 * 3600, 16 * 0.001),
                    _raw(day, "i-roll", "系统盘大小", 86400, 0.048),
                ]
            )
        yesterday = (TODAY - dt.timedelta(days=1)).isoformat()
        partial_yesterday = [
            _raw(yesterday, "i-roll", "云服务器配置", 15 * 3600, 15 * 0.001),
            _raw(yesterday, "i-roll", "系统盘大小", 23 * 3600, 0.048 * 23 / 24.0),
        ]
        _seed_account(
            repo.get_server(sid),
            base_rows + partial_yesterday,
            site="international",
            currency="USD",
        )
        repo.add_keepalive(sid, True, start_time="08:00", end_time="00:00", start_day=1, end_day=31)
        item = _item(cost.snapshot(), sid)
        # 昨天剩 1h 窗口（23–24）+ 今天整天 16h + 未来天；固定项昨天剩 1h + 今天 24h + 未来天
        future_days = MONTH_DAYS - TODAY.day
        self.assertEqual(item["price_days_used"], 7)  # 昨天的部分日不参与单价
        self.assertAlmostEqual(item["remaining_open_hours"], 1.0 + 16.0 + future_days * 16.0, places=2)
        self.assertAlmostEqual(
            item["remaining_open_hours"] + item["remaining_idle_hours"],
            1.0 + 24.0 + future_days * 24.0,
            places=2,
        )
        expected = (
            item["month_to_date"]
            + (1.0 + 16.0 + future_days * 16.0) * 0.001
            + (1.0 + 24.0 + future_days * 24.0) * 0.002
        )
        self.assertAlmostEqual(item["projected_month"], expected, places=5)

    def test_international_waiver_projection_fields(self) -> None:
        """国际站账号折前预测低于 $0.5 时预计实付为 0，超过后等于折前预测。"""
        sid = _server("WAI", "international", "i-wai", ak="LTAI5tWaiverThreshold")
        day = (TODAY - dt.timedelta(days=1)).isoformat()
        tiny = [
            _raw(day, "i-wai", "云服务器配置", 12 * 3600, 12 * 0.000001),
            _raw(day, "i-wai", "系统盘大小", 86400, 0.000001),
        ]
        _seed_account(repo.get_server(sid), tiny, site="international", currency="USD")
        acct = [a for a in cost.snapshot()["accounts"] if a["site"] == "international"][0]
        self.assertEqual(acct["waiver_threshold"], 0.5)
        self.assertLess(acct["projected_month"], 0.5)
        self.assertEqual(acct["projected_payable"], 0.0)
        item = [it for it in cost.snapshot()["items"] if it["server_id"] == sid][0]
        self.assertEqual(item["waiver_threshold"], 0.5)
        self.assertEqual(item["projected_payable"], 0.0)
        self.assertIn("ledger_cutoff_hours", item)
        self.assertIn("today_billed", item)
        proj = cost.projections_map()[sid]
        self.assertEqual(proj["projected_payable"], 0.0)
        self.assertEqual(proj["waiver_threshold"], 0.5)
        # 加一笔大额当日费用让预测越过 0.5：预计实付 = 折前预测
        big = tiny + [
            _raw(TODAY.isoformat(), "i-wai", "云服务器配置", 12 * 3600, 1.2),
        ]
        _seed_account(repo.get_server(sid), big, site="international", currency="USD")
        acct2 = [a for a in cost.snapshot()["accounts"] if a["site"] == "international"][0]
        self.assertGreater(acct2["projected_month"], 0.5)
        self.assertAlmostEqual(acct2["projected_payable"], acct2["projected_month"], places=6)
        item2 = [it for it in cost.snapshot()["items"] if it["server_id"] == sid][0]
        self.assertAlmostEqual(item2["projected_payable"], item2["projected_month"], places=6)
        # 国内站没有免单口径
        cn = _server("CN", "china", "i-cn", ak="LTAI5tWaiverCn")
        cost.refresh_all(force=True)
        cn_acct = [a for a in cost.snapshot()["accounts"] if a["site"] == "china"][0]
        self.assertIsNone(cn_acct["waiver_threshold"])
        self.assertEqual(cn_acct["projected_payable"], cn_acct["projected_month"])

    def test_recommend_mid_month_uses_billed_and_remaining_hours(self) -> None:
        """月中口径：本月已出账单（含今天）与到月底剩余小时共同决定每日最长开机时长。"""
        if TODAY.day < 10:
            self.skipTest("月初无法构造足够的已出账单差异")
        a = _server("FULL", "international", "i-full", ak="LTAI5tMidFull")
        b = _server("LATE", "international", "i-late", ak="LTAI5tMidLate")
        # 本月 1 号到昨天每天 12h 计算 0.0152 + 盘 0.001
        full_rows: list[dict] = []
        d = TODAY.replace(day=1)
        while d < TODAY:
            ds = d.isoformat()
            full_rows.extend(
                [
                    _raw(ds, "i-full", "云服务器配置", 12 * 3600, 0.0152),
                    _raw(ds, "i-full", "系统盘大小", 86400, 0.001),
                ]
            )
            d += dt.timedelta(days=1)
        _seed_account(repo.get_server(a), full_rows, site="international", currency="USD")
        yday = (TODAY - dt.timedelta(days=1)).isoformat()
        late_rows = [
            _raw(yday, "i-late", "云服务器配置", 12 * 3600, 0.0152),
            _raw(yday, "i-late", "系统盘大小", 86400, 0.001),
        ]
        _seed_account(repo.get_server(b), late_rows, site="international", currency="USD")

        rec = cost.recommend([a, b])
        self.assertEqual(len(rec["accounts"]), 2)
        full_acct = [acct for acct in rec["accounts"] if acct["key"] == cost.account_key(repo.get_server(a))][0]
        late_acct = [acct for acct in rec["accounts"] if acct["key"] == cost.account_key(repo.get_server(b))][0]

        # 已出账单（含今天账本）+ 到月底剩余保底 → 剩余可用于开机的预算
        self.assertAlmostEqual(full_acct["month_to_date"], 0.0162 * (TODAY.day - 1), places=5)
        self.assertAlmostEqual(late_acct["month_to_date"], 0.0162, places=5)
        for acct in (full_acct, late_acct):
            rem_days = acct["future_days"] + acct["remaining_today_hours"] / 24.0
            self.assertAlmostEqual(acct["base_monthly"], 0.001 * rem_days, places=5)
            self.assertAlmostEqual(
                acct["budget_monthly"],
                0.5 - acct["month_to_date"] - acct["base_monthly"],
                places=5,
            )
        self.assertLess(full_acct["budget_monthly"], late_acct["budget_monthly"])

        # 已出越多的账号每日最长开机时长越短；剩余天多、已出少的可全天开机
        full_member = full_acct["members"][0]
        late_member = late_acct["members"][0]
        self.assertGreater(full_member["recommended_hours"], 0)
        self.assertLess(full_member["recommended_hours"], 24.0)
        self.assertEqual(late_member["recommended_hours"], 24.0)
        self.assertLess(full_member["recommended_hours"], late_member["recommended_hours"])
        self.assertLessEqual(full_member["estimated_monthly"], 0.5 + 1e-6)
        # 预估月费 = 该实例本月已出 + 剩余时段按建议时长估算
        self.assertAlmostEqual(full_member["month_to_date"], full_acct["month_to_date"], places=6)
        # 剩余可开机小时 = min(每日最长, 今日剩余) + 每日最长 × 之后整日天数
        expected_month_hours = round(
            min(full_member["recommended_hours"], full_acct["remaining_today_hours"])
            + full_member["recommended_hours"] * full_acct["future_days"],
            2,
        )
        self.assertAlmostEqual(full_member["recommended_month_hours"], expected_month_hours, places=2)

    def test_fixed_seconds_ignores_cdt_partial_traffic_on_complete_day(self) -> None:
        """历史完整日里 CDT 流量行 ServicePeriod < 86400，不应把整天误判为部分日。"""
        yday = (TODAY - dt.timedelta(days=1)).isoformat()
        rows = [
            {"billing_date": yday, "billing_item": "系统盘", "billing_item_code": "SystemDiskSize", "service_seconds": 86400.0, "subscription_type": "PayAsYouGo"},
            {"billing_date": yday, "billing_item": "弹性公网IP出方向流量费", "billing_item_code": "Eip_Out_Bytes", "service_seconds": 61200.0, "subscription_type": "PayAsYouGo"},
            {"billing_date": TODAY.isoformat(), "billing_item": "系统盘", "billing_item_code": "SystemDiskSize", "service_seconds": 43200.0, "subscription_type": "PayAsYouGo"},
            {"billing_date": TODAY.isoformat(), "billing_item": "弹性公网IP出方向流量费", "billing_item_code": "Eip_Out_Bytes", "service_seconds": 14400.0, "subscription_type": "PayAsYouGo"},
        ]
        res = cost._fixed_seconds_by_day(rows)
        self.assertEqual(res[yday], 86400.0)
        self.assertEqual(res[TODAY.isoformat()], 43200.0)

    def test_max_daily_hours_on_last_day_of_month_respects_budget(self) -> None:
        """月末最后一天（future_days=0）仍应按 budget / unit_sum 限制可开机时长。"""
        self.assertAlmostEqual(cost._max_daily_hours(0.01, 0.002, 24.0, 0), 5.0, places=6)
        self.assertAlmostEqual(cost._max_daily_hours(0.01, 0.002, 3.0, 0), 3.0, places=6)

    def test_today_compute_only_does_not_double_count_compute_or_drop_disk(self) -> None:
        """当日仅出计算项、固定项尚未入账时：已出计算小时不重复算，固定项仍按 24h 补足。"""
        sid = _server("COMP", "international", "i-comp", ak="LTAI5tComputeOnlyToday")
        base_rows: list[dict] = []
        for offset in range(1, 8):
            day = (TODAY - dt.timedelta(days=offset)).isoformat()
            base_rows.extend(
                [
                    _raw(day, "i-comp", "云服务器配置", 16 * 3600, 0.016),
                    _raw(day, "i-comp", "系统盘大小", 86400, 0.048),
                ]
            )
        today_compute_only = [
            _raw(TODAY.isoformat(), "i-comp", "云服务器配置", 6 * 3600, 0.006),
        ]
        repo.add_keepalive(sid, True, start_time="08:00", end_time="00:00")
        _seed_account(repo.get_server(sid), base_rows + today_compute_only, site="international", currency="USD")
        item = _item(cost.snapshot(), sid)
        future_days = MONTH_DAYS - TODAY.day
        self.assertTrue(item["today_billed"])
        self.assertEqual(item["today_compute_hours"], 6.0)
        self.assertEqual(item["ledger_status"], "today_partial")
        # 今天窗口 16h 已出 6h → 剩 10h 开机；盘未出 → 剩 24h 固定
        self.assertAlmostEqual(item["remaining_open_hours"], 10.0 + future_days * 16.0, places=2)
        self.assertAlmostEqual(
            item["remaining_open_hours"] + item["remaining_idle_hours"],
            24.0 + future_days * 24.0,
            places=2,
        )

    def test_unbilled_gap_days_included_in_projection_and_curve(self) -> None:
        """面板离线漏拉前 2 天时，缺失的完整日应补入预测与曲线且标为 stale_gap。"""
        if TODAY.day <= 3:
            self.skipTest("月初前 3 天不足以构造同月 2 天断档")
        sid = _server("GAP", "international", "i-gap", ak="LTAI5tGapDays")
        base_rows: list[dict] = []
        for offset in range(3, 10):
            day = (TODAY - dt.timedelta(days=offset)).isoformat()
            base_rows.extend(
                [
                    _raw(day, "i-gap", "云服务器配置", 12 * 3600, 0.012),
                    _raw(day, "i-gap", "系统盘大小", 86400, 0.024),
                ]
            )
        repo.add_keepalive(sid, True, start_time="08:00", end_time="20:00")
        _seed_account(repo.get_server(sid), base_rows, site="international", currency="USD")
        item = _item(cost.snapshot(), sid)
        future_days = MONTH_DAYS - TODAY.day
        self.assertEqual(item["unbilled_gap_days"], 2)
        self.assertEqual(item["ledger_status"], "stale_gap")
        # 2 天断档 + 今天 + 未来天
        self.assertAlmostEqual(item["remaining_open_hours"], (2 + 1 + future_days) * 12.0, places=2)
        self.assertAlmostEqual(
            item["remaining_open_hours"] + item["remaining_idle_hours"],
            (2 + 1 + future_days) * 24.0,
            places=2,
        )
        curve = cost.item_curve(sid)
        self.assertEqual(curve["unbilled_gap_days"], 2)
        self.assertEqual(curve["ledger_status"], "stale_gap")
        self.assertAlmostEqual(curve["forecast"][-1]["value"], item["projected_month"], places=5)

    def test_cost_over_alerts_dual_tier_dedup_recovery_and_switch(self) -> None:
        """费用目标超限：预测预警 → 已出破线兜底 → 重复不刷屏 → 回落复位 → 开关关闭仅记事件。"""
        from unittest.mock import patch
        from app import notify

        sid = _server("HK-Budget", "international", "i-budget-1", ak="LTAI5tBudget1")
        sent: list = []

        def fake_send(_cfg, msg):
            sent.append(msg)
            return {"Telegram": "ok"}

        def make_snap(payg_mtd: float, payg_proj: float, *, cycle: str = "2026-12", prepaid: float = 0.0) -> dict:
            return {
                "cycle": cycle,
                "items": [
                    {
                        "server_id": sid,
                        "label": "HK-Budget",
                        "site": "international",
                        "currency": "USD",
                        "account_key": "international:LTAI5tBudget1",
                        "target_source": "instance",
                        "target_line": 0.45,
                        "payg_month_to_date": payg_mtd,
                        "payg_projected_month": payg_proj,
                        "prepaid_month_to_date": prepaid,
                    }
                ],
                "accounts": [],
            }

        cfg_on = {"billing_enabled": "1", "notify_enabled": "1", "notify_on_cost_over": "1"}
        with patch.object(notify, "send_all", side_effect=fake_send):
            # 0. 微小浮点尾差（0.450002 vs 上限 0.45）两位小数同为 $0.45 → 不应触发「超额 $0.00」误报
            r0 = cost.check_cost_over_alerts(make_snap(0.30, 0.450002), cfg_on)
            self.assertEqual(r0, {"triggered": 0, "recovered": 0})
            self.assertEqual(len(sent), 0)

            # 1. 预测超限（0.58 > 0.45），已出未超（0.30 <= 0.45）→ 发 1 次预警
            r1 = cost.check_cost_over_alerts(make_snap(0.30, 0.58), cfg_on)
            self.assertEqual(r1, {"triggered": 1, "recovered": 0})
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0].title, "CDT 费用超限预警报告（实例：HK-Budget）")
            self.assertNotIn("DDNS", sent[0].html)

            # 2. 同账期再次巡检仍预测超限 → 去重不重复发
            r2 = cost.check_cost_over_alerts(make_snap(0.35, 0.60), cfg_on)
            self.assertEqual(r2, {"triggered": 0, "recovered": 0})
            self.assertEqual(len(sent), 1)

            # 3. 已出也破线（0.48 > 0.45）→ 补发 1 次已超限提醒
            r3 = cost.check_cost_over_alerts(make_snap(0.48, 0.62), cfg_on)
            self.assertEqual(r3, {"triggered": 1, "recovered": 0})
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1].title, "CDT 费用已超限报告（实例：HK-Budget）")

            # 4. 再次巡检已出仍破线 → 去重不重复发
            r4 = cost.check_cost_over_alerts(make_snap(0.51, 0.65), cfg_on)
            self.assertEqual(r4, {"triggered": 0, "recovered": 0})
            self.assertEqual(len(sent), 2)

            # 5. 调排班回落至目标内 → 记恢复事件并复位标记（不推打扰通知）
            r5 = cost.check_cost_over_alerts(make_snap(0.20, 0.40), cfg_on)
            self.assertEqual(r5, {"triggered": 0, "recovered": 1})
            self.assertEqual(len(sent), 2)

            # 6. 首次直接已出破线（跨月新账期）→ 合并只发 1 条已超限，不发两条
            r6 = cost.check_cost_over_alerts(make_snap(0.50, 0.70, cycle="2027-01"), cfg_on)
            self.assertEqual(r6, {"triggered": 1, "recovered": 0})
            self.assertEqual(len(sent), 3)
            self.assertEqual(sent[2].title, "CDT 费用已超限报告（实例：HK-Budget）")

            # 7. 关闭 notify_on_cost_over → 仍记事件但不推送渠道，且事件归类为 cost_over（超限）
            cfg_off = {"billing_enabled": "1", "notify_enabled": "1", "notify_on_cost_over": "0"}
            r7 = cost.check_cost_over_alerts(make_snap(0.30, 0.58, cycle="2027-02"), cfg_off)
            self.assertEqual(r7, {"triggered": 1, "recovered": 0})
            self.assertEqual(len(sent), 3)
            ev_kinds = [e["kind"] for e in repo.list_events(limit=20) if "费用" in e["title"]]
            self.assertTrue(ev_kinds and all(k == "cost_over" for k in ev_kinds))

    def test_refresh_all_event_only_for_auto_with_modal_steps(self) -> None:
        """每日定时自动分析写入事件且带完整进度步骤；手动重新分析仅走弹窗不落事件。"""
        _server("AutoEv", "international", "i-autoev", ak="LTAI5tAutoEv")
        before = len(repo.list_events(limit=50))
        res_manual = cost.refresh_all(force=True, source="manual")
        self.assertEqual(res_manual.get("event_id"), 0)
        self.assertEqual(len(repo.list_events(limit=50)), before)

        res_auto = cost.refresh_all(force=True, source="auto")
        ev_id = int(res_auto.get("event_id") or 0)
        self.assertGreater(ev_id, 0)
        evs = [e for e in repo.list_events(limit=50) if e["id"] == ev_id]
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual(ev["kind"], "cost")
        self.assertEqual(ev["status"], "done")
        self.assertIn("每日费用自动分析完成", ev["title"])
        step_texts = [s["text"] for s in (ev.get("progress") or [])]
        self.assertTrue(any("增量拉取" in t for t in step_texts))
        self.assertTrue(any("分析完毕" in t for t in step_texts))


if __name__ == "__main__":
    unittest.main(verbosity=2)
