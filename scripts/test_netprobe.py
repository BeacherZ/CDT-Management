#!/usr/bin/env python3
"""反向探针模块回归测试（dry-run，不联网）。

覆盖：
1. 默认配置为上海电信/联通/移动 3 个 Zstatic CDN 节点，默认关闭且默认策略为仅告警；
2. 单节点异常（1/3 不通）标为 degraded，不叠加连续阻断计数、不触发告警与换 IP；
3. 海外基准不通（intl_ok=false）判为 local_down，绝不误判为 IP 阻断；
4. 逐级确认：40 秒内重复上报不叠加轮数，跨 3 轮全断才升级为 blocked 并生成与超限停机同版式的通知；
5. 自动换 IP 护栏：目标 < 2 个拒绝、未开本机开关拒绝、达每日上限熔断、冷却期内不重复触发；
6. 线路恢复后自动清零 fail_streak 并推送反向探针恢复报告。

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
        self._orig_mock_delay = None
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
        if self._orig_mock_delay is not None:
            from app import settings
            settings.MOCK_OP_DELAY = self._orig_mock_delay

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
        self.assertIn("CDT 反向探针阻断报告（单机保活）", msg.title)
        self.assertIn("┃ 📦 实例：", msg.html)
        self.assertIn("┃ 🌐 ＩＰ：47.243.66.88", msg.html)
        self.assertIn("┃ 📍 地域：中国香港", msg.html)
        self.assertIn("┃ 📡 探测：", msg.html)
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
        self.assertIn("CDT 反向探针恢复报告（单机保活）", self.sent[1].title)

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

    def _prepare_running_eip_server(
        self,
        *,
        enable_probe: bool = True,
        start_mock: bool = True,
        reported_ago: int | None = 30,
    ) -> int:
        from app import aliyun, eip, probe, settings
        import time as _time

        if self._orig_mock_delay is None:
            self._orig_mock_delay = settings.MOCK_OP_DELAY
        settings.MOCK_OP_DELAY = 0.0
        eip.clear_caches()

        srv = self._add_running_server(enable_probe=enable_probe)
        sid = int(srv["id"])
        raw, hashed = probe.make_token()
        repo.set_probe_token(sid, hashed, raw)
        if reported_ago is not None:
            repo.record_probe(sid, 1.5, int(_time.time()) - reported_ago)
        account = repo.get_server(sid, decrypt_secret=True)
        if start_mock:
            aliyun.start_instance(account)
        else:
            aliyun.stop_instance(account)
        info = aliyun.get_instance(account)
        repo.update_server_runtime(sid, status=info.status, public_ip=info.public_ip)
        return sid

    def test_eip_replace_event_waits_for_first_heartbeat_ok(self) -> None:
        from app import eip
        import uuid

        sid = self._prepare_running_eip_server(enable_probe=True, start_mock=True)

        prev = eip.preview(sid, force=True)
        eip.enqueue(sid, uuid.uuid4().hex, prev["old_ip"], prev["confirmation"], keep_old=False)
        self.assertTrue(eip.process_one())

        # 换 IP 任务本身必须立刻结束（不阻塞弹窗与自动化），但事件保持 running 等首次心跳
        op = eip.status(sid)
        self.assertIsNotNone(op)
        self.assertFalse(op["pending"])
        self.assertTrue(op["awaiting_netprobe"])
        self.assertEqual(eip.pending_ids(), set())
        ev = op["event"]
        self.assertEqual(ev["status"], "running")
        self.assertEqual(ev["pending_kind"], "eip_netprobe")
        self.assertEqual(ev["pending_status"], "")
        self.assertIn("反向探针复核中", ev["detail"])
        self.assertEqual(repo.list_pending_events(), [])

        base = int(ev["pending_ts"] or ev["ts"])
        srv = repo.get_server(sid)
        # 切换后未超过「绑定后单轮探测上界（timeout+4=7s）」的心跳视为可能旧 IP 发起，先不收尾
        netprobe.ingest(srv, {"targets": self._targets((True, True, True)), "intl_ok": True}, now_ts=base + 5)
        self.assertEqual(repo.get_event(ev["id"])["status"], "running")

        # 绑定后下次真实心跳（+10s >= 7s）→ 立刻收尾事件为 done，文案与反向探针模块一致（连通正常）
        netprobe.ingest(srv, {"targets": self._targets((True, True, True)), "intl_ok": True}, now_ts=base + 10)
        done_ev = repo.get_event(ev["id"])
        self.assertEqual(done_ev["status"], "done")
        self.assertIn("反向探针：连通正常", done_ev["detail"])
        self.assertNotIn("反向探针复核中", done_ev["detail"])
        self.assertTrue(any("反向探针复核：连通正常" in p["text"] for p in done_ev["progress"]))

    def test_eip_replace_event_settles_on_first_blocked_round_without_waiting_3_rounds(self) -> None:
        from app import eip
        import uuid

        sid = self._prepare_running_eip_server(enable_probe=True, start_mock=True)

        prev = eip.preview(sid, force=True)
        eip.enqueue(sid, uuid.uuid4().hex, prev["old_ip"], prev["confirmation"], keep_old=True)
        self.assertTrue(eip.process_one())
        ev = eip.status(sid)["event"]
        base = int(ev["pending_ts"] or ev["ts"])
        srv = repo.get_server(sid)

        # +10s 抵达的在途失败心跳被护栏跳过（< 3*timeout+8=17s，可能是旧 IP 时期发起的 Stage-1 复核）
        netprobe.ingest(
            srv,
            {"targets": self._targets((False, False, False)), "intl_ok": True, "rechecked": True},
            now_ts=base + 10,
        )
        self.assertEqual(repo.get_event(ev["id"])["status"], "running")

        # +20s（>= 17s）首次绑定后真实失败心跳 → 不等 3 轮确认，立刻收尾事件并标 warning；探针自身仍保持第 1 轮 suspected
        res = netprobe.ingest(
            srv,
            {"targets": self._targets((False, False, False)), "intl_ok": True, "rechecked": True},
            now_ts=base + 20,
        )
        self.assertEqual(res["state"], "suspected")
        done_ev = repo.get_event(ev["id"])
        self.assertEqual(done_ev["status"], "done")
        self.assertEqual(done_ev["level"], "warning")
        self.assertIn("全部探活节点不通", done_ev["detail"])

    def test_eip_replace_event_expires_when_no_heartbeat_arrives(self) -> None:
        from app import eip
        import uuid

        sid = self._prepare_running_eip_server(enable_probe=True, start_mock=True)

        prev = eip.preview(sid, force=True)
        eip.enqueue(sid, uuid.uuid4().hex, prev["old_ip"], prev["confirmation"], keep_old=False)
        self.assertTrue(eip.process_one())
        ev = eip.status(sid)["event"]
        base = int(ev["pending_ts"] or ev["ts"])

        # 未超时不关闭
        self.assertEqual(netprobe.expire_pending_eip_events(now_ts=base + 120), 0)
        self.assertEqual(repo.get_event(ev["id"])["status"], "running")

        # 满 180s 超时自动收尾，绝不永久转圈
        self.assertEqual(netprobe.expire_pending_eip_events(now_ts=base + 180), 1)
        done_ev = repo.get_event(ev["id"])
        self.assertEqual(done_ev["status"], "done")
        self.assertIn("反向探针：上报超时", done_ev["detail"])

    def test_eip_replace_on_stopped_server_does_not_wait_for_netprobe(self) -> None:
        from app import eip
        import uuid

        sid = self._prepare_running_eip_server(enable_probe=True, start_mock=False)
        prev = eip.preview(sid, force=True)
        eip.enqueue(sid, uuid.uuid4().hex, prev["old_ip"], prev["confirmation"], keep_old=False)
        self.assertTrue(eip.process_one())
        op = eip.status(sid)
        self.assertFalse(op["pending"])
        self.assertFalse(op["awaiting_netprobe"])
        self.assertEqual(op["event"]["status"], "done")

    def test_eip_replace_skips_wait_when_probe_never_reported_or_long_offline(self) -> None:
        from app import eip
        import uuid

        # 仅生成令牌并打开开关，但从未实际在 VPS 安装运行过（probe_last_at==0）→ 不转圈空等
        sid_never = self._prepare_running_eip_server(enable_probe=True, start_mock=True, reported_ago=None)
        prev = eip.preview(sid_never, force=True)
        eip.enqueue(sid_never, uuid.uuid4().hex, prev["old_ip"], prev["confirmation"], keep_old=False)
        self.assertTrue(eip.process_one())
        op_never = eip.status(sid_never)
        self.assertFalse(op_never["awaiting_netprobe"])
        self.assertEqual(op_never["event"]["status"], "done")

        # 脚本已失联超过 24 小时 → 不转圈空等
        sid_old = self._prepare_running_eip_server(enable_probe=True, start_mock=True, reported_ago=25 * 3600)
        prev2 = eip.preview(sid_old, force=True)
        eip.enqueue(sid_old, uuid.uuid4().hex, prev2["old_ip"], prev2["confirmation"], keep_old=False)
        self.assertTrue(eip.process_one())
        op_old = eip.status(sid_old)
        self.assertFalse(op_old["awaiting_netprobe"])
        self.assertEqual(op_old["event"]["status"], "done")


def tearDownModule() -> None:
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
