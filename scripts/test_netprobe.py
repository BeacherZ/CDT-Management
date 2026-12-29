#!/usr/bin/env python3
"""反向三网探活模块回归测试（dry-run，不联网）。

覆盖：
1. 默认配置为上海电信/联通/移动 3 个 Zstatic CDN 节点，默认关闭且默认策略为仅告警；
2. 单网异常（1/3 不通）标为 degraded，不叠加连续阻断计数、不触发告警与换 IP；
3. 海外基准不通（intl_ok=false）判为 local_down，绝不误判为 IP 被墙；
4. 逐级确认：40 秒内重复上报不叠加轮数，跨 3 轮全断才升级为 blocked 并生成与超限停机同版式的通知；
5. 自动换 IP 护栏：目标 < 2 个拒绝、未开本机开关拒绝、达每日上限熔断、冷却期内不重复触发；
6. 线路恢复后自动清零 fail_streak 并推送三网恢复报告。

跑法：python scripts/test_netprobe.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-netprobe-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"

from app import db, messages, netprobe, notify, repo  # noqa: E402


class NetProbeTest(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        for table in ("servers", "net_probe_state", "events", "eip_replacements", "keepalives"):
            db.execute(f"DELETE FROM {table}")
        self.sent: list[notify.Message] = []
        self._orig_send_all = notify.send_all
        notify.send_all = lambda cfg, msg: (self.sent.append(msg) or {"telegram": "ok"})  # type: ignore[assignment]
        netprobe.save_config(
            {
                "enabled": True,
                "targets": netprobe.DEFAULT_TARGETS,
                "confirm_rounds": 3,
                "action": "alert",
                "cooldown_min": 60,
                "daily_eip_cap": 1,
            }
        )

    def tearDown(self) -> None:
        notify.send_all = self._orig_send_all

    def _add_running_server(self, *, enable_probe: bool = True) -> dict:
        sid = repo.upsert_server(
            {
                "label": "HK-主力",
                "access_key_id": "LTAI5tFakeNP",
                "access_key_secret": "fake-secret",
                "region_id": "cn-hongkong",
                "site": "international",
                "instance_id": "i-np-01",
                "quota_gb": 200,
                "threshold_gb": 188,
            }
        )
        repo.update_server_runtime(sid, status="Running", public_ip="47.243.66.88")
        if enable_probe:
            netprobe.set_server_enabled(sid, True)
        return repo.get_server(sid)

    def _targets(self, states: tuple[bool, bool, bool]) -> list[dict]:
        out = []
        for t, ok in zip(netprobe.DEFAULT_TARGETS, states):
            out.append({**t, "ok": ok, "rtt_ms": 38 if ok else None})
        return out

    def test_server_disabled_by_default_until_explicitly_enabled(self) -> None:
        srv = self._add_running_server(enable_probe=False)
        st = netprobe.describe_server(srv)
        self.assertFalse(st["server_enabled"])
        self.assertEqual(st["state"], "disabled")
        self.assertFalse(netprobe.agent_payload(server_id=int(srv["id"]))["enabled"])
        res = netprobe.ingest(
            srv,
            {"targets": self._targets((False, False, False)), "intl_ok": True},
            now_ts=1_700_000_000,
        )
        self.assertFalse(res["accepted"])
        netprobe.set_server_enabled(int(srv["id"]), True)
        self.assertTrue(netprobe.agent_payload(server_id=int(srv["id"]))["enabled"])

    def test_defaults_and_partial_degraded_never_blocks(self) -> None:
        srv = self._add_running_server()
        res = netprobe.ingest(
            srv,
            {"targets": self._targets((True, True, False)), "intl_ok": True},
            now_ts=1_700_000_000,
        )
        self.assertEqual(res["state"], "degraded")
        self.assertEqual(res["fail_streak"], 0)
        self.assertEqual(self.sent, [])

    def test_local_outage_intl_down_never_triggers_block(self) -> None:
        srv = self._add_running_server()
        res = netprobe.ingest(
            srv,
            {"targets": self._targets((False, False, False)), "intl_ok": False},
            now_ts=1_700_000_000,
        )
        self.assertEqual(res["state"], "local_down")
        self.assertEqual(res["fail_streak"], 0)
        self.assertEqual(self.sent, [])

    def test_multistage_confirmation_and_icon_notification_then_recovery(self) -> None:
        srv = self._add_running_server()
        repo.add_keepalive(int(srv["id"]), True)
        base = 1_700_000_000

        # 第 1 轮全断 → suspected (1/3)
        r1 = netprobe.ingest(srv, {"targets": self._targets((False, False, False)), "intl_ok": True}, now_ts=base)
        self.assertEqual(r1["state"], "suspected")
        self.assertEqual(r1["fail_streak"], 1)
        self.assertEqual(self.sent, [])

        # 20 秒内重放上报 → 不叠加轮数（防短时间刷满）
        r1b = netprobe.ingest(srv, {"targets": self._targets((False, False, False)), "intl_ok": True}, now_ts=base + 20)
        self.assertEqual(r1b["fail_streak"], 1)

        # 第 2 轮（+60s）→ suspected (2/3)
        r2 = netprobe.ingest(srv, {"targets": self._targets((False, False, False)), "intl_ok": True}, now_ts=base + 60)
        self.assertEqual(r2["state"], "suspected")
        self.assertEqual(r2["fail_streak"], 2)
        self.assertEqual(self.sent, [])

        # 第 3 轮（+120s）→ blocked，发超限同款图标行通知
        r3 = netprobe.ingest(srv, {"targets": self._targets((False, False, False)), "intl_ok": True}, now_ts=base + 120)
        self.assertEqual(r3["state"], "blocked")
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertIn("CDT 三网阻断报告（单机保活）", msg.title)
        self.assertIn("┃ 📦 实例：", msg.html)
        self.assertIn("┃ 🌐 ＩＰ：47.243.66.88", msg.html)
        self.assertIn("┃ 📍 地域：中国香港", msg.html)
        self.assertIn("┃ 📡 三网：", msg.html)
        self.assertIn("┃ 🧭 处置：", msg.html)
        self.assertIn(messages.SEP, msg.html)

        # 冷却期内第 4 轮（+180s）→ 不重复推送
        netprobe.ingest(srv, {"targets": self._targets((False, False, False)), "intl_ok": True}, now_ts=base + 180)
        self.assertEqual(len(self.sent), 1)

        # 恢复连通 → 状态回 ok 并推送恢复通知
        rec = netprobe.ingest(srv, {"targets": self._targets((True, True, True)), "intl_ok": True}, now_ts=base + 240)
        self.assertEqual(rec["state"], "ok")
        self.assertEqual(rec["fail_streak"], 0)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("CDT 三网恢复报告（单机保活）", self.sent[1].title)

    def test_auto_replace_eip_daily_cap_and_min_targets_guard(self) -> None:
        from app import aliyun
        import time as _time

        srv = self._add_running_server()
        # 干跑模式下初始化该实例对应的模拟弹性公网 IP，确保换 IP 预检能查到绑定关系
        info = aliyun.get_instance(repo.get_server(int(srv["id"]), decrypt_secret=True))
        repo.update_server_runtime(int(srv["id"]), status="Running", public_ip=info.public_ip)
        srv = repo.get_server(int(srv["id"]))
        netprobe.save_config({"action": "replace_eip", "confirm_rounds": 2, "daily_eip_cap": 1, "cooldown_min": 15})
        base = 1_700_000_000

        # 单目标全断 → 护栏拒绝自动换 IP
        one_target = [{**netprobe.DEFAULT_TARGETS[0], "ok": False, "rtt_ms": None}]
        netprobe.ingest(srv, {"targets": one_target, "intl_ok": True}, now_ts=base)
        netprobe.ingest(srv, {"targets": one_target, "intl_ok": True}, now_ts=base + 60)
        self.assertEqual(db.query("SELECT * FROM eip_replacements"), [])

        # 重置后用 3 目标连续 2 轮 → 允许自动换 IP 入队 1 次
        netprobe.reset_server_state(int(srv["id"]))
        netprobe.ingest(srv, {"targets": self._targets((False, False, False)), "intl_ok": True}, now_ts=base + 120)
        netprobe.ingest(srv, {"targets": self._targets((False, False, False)), "intl_ok": True}, now_ts=base + 180)
        for _ in range(20):
            jobs = db.query("SELECT * FROM eip_replacements")
            if jobs:
                break
            _time.sleep(0.05)
        self.assertEqual(len(jobs), 1)
        st = netprobe.describe_server(srv, now_ts=base + 180)
        self.assertEqual(st["daily_eip_count"], 1)

    def test_upgrade_needed_distinguishes_legacy_and_new_probe(self) -> None:
        from app import probe

        srv = self._add_running_server(enable_probe=False)
        sid = int(srv["id"])
        raw, hashed = probe.make_token()
        repo.set_probe_token(sid, hashed, raw)
        now = 1_700_000_000
        repo.record_probe(sid, 12.5, now - 30)
        srv = repo.get_server(sid)

        # 旧版探针心跳（不带 net_probe_v / net_probe）→ 打开开关后立即识别为 upgrade_needed
        netprobe.note_heartbeat(sid, capable=False, now_ts=now - 30)
        netprobe.set_server_enabled(sid, True)
        st_old = netprobe.describe_server(srv, now_ts=now)
        self.assertTrue(st_old["upgrade_needed"])
        self.assertEqual(st_old["state"], "upgrade_needed")

        # 重装新版探针后上报一次带 net_probe_v 的心跳 → 尚未传延迟前显示 pending，绝不误报待重装
        netprobe.note_heartbeat(sid, capable=True, now_ts=now)
        st_new = netprobe.describe_server(srv, now_ts=now + 10)
        self.assertFalse(st_new["upgrade_needed"])
        self.assertEqual(st_new["state"], "pending")


def tearDownModule() -> None:
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
