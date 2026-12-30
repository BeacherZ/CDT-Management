"""反向探针与多级阻断确认（复用 60 秒 vnstat 探针心跳，零额外端口）。

核心设计（防误判、慎重换 EIP）：
1. 每次上报并发探测全部配置目标（默认上海电信 / 联通 / 移动 3 个 Zstatic CDN 节点，支持任意自定义），
   既能实时展示各节点延迟，也能区分「部分异常（degraded）」与「全部节点不通」；
2. 四级确认机制：
   - Stage 0 正常巡检：任一国内目标 TCP 握手成功即清零连续失败计数，绝不判被墙；
   - Stage 1 探针端当轮复核：当轮全部国内目标失败时，探针脚本等待 5 秒后立刻做二次全量复核，
     并同步探测海外基准节点（默认 1.1.1.1:443），排除单次瞬断与本机断网；
   - Stage 2 服务端跨轮连续确认：需连续 N 轮（默认 3 轮，且跨越至少 (N-1)*45 秒）
     全部国内目标失败 + 海外基准正常 + 实例 Running，才从 suspected 升级为 blocked；
   - Stage 3 动作分级与硬熔断护栏：默认仅告警（alert）；若用户显式选择自动换 EIP，
     必须同时满足「单机开关允许 + 至少 2 个国内目标 + 海外基准正常 + 冷却期已过 +
     未超单机每日换 IP 熔断上限 + 无未释放旧 IP」，才通过 eip.py 4 步无损状态机执行。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import threading
import time
import uuid
from typing import Any
from zoneinfo import ZoneInfo

from . import db, eip, messages, notify, owners, probe, repo, settings

EIP_VERIFY_PENDING_KIND = "eip_netprobe"
EIP_VERIFY_WAIT_TAG = "反向探针复核中"
EIP_VERIFY_TIMEOUT = 180

log = logging.getLogger("cdt-management.netprobe")
_locks_guard = threading.Lock()
_server_locks: dict[int, threading.Lock] = {}


def _server_lock(server_id: int) -> threading.Lock:
    sid = int(server_id)
    with _locks_guard:
        lock = _server_locks.get(sid)
        if lock is None:
            lock = threading.Lock()
            _server_locks[sid] = lock
        return lock


def _clean_label(raw: Any, fallback: str) -> str:
    text = re.sub(r"[\x00-\x1f\x7f\t\r\n]+", " ", str(raw or "")).strip()
    return (text or fallback)[:24]

DEFAULT_TARGETS: list[dict[str, Any]] = [
    {"id": "sh-ct", "label": "上海电信", "host": "sh-ct-v4.ip.zstaticcdn.com", "port": 80},
    {"id": "sh-cu", "label": "上海联通", "host": "sh-cu-v4.ip.zstaticcdn.com", "port": 80},
    {"id": "sh-cm", "label": "上海移动", "host": "sh-cm-v4.ip.zstaticcdn.com", "port": 80},
]
DEFAULT_INTL_TARGET = "1.1.1.1:443"
VALID_ACTIONS = ("alert", "failover", "replace_eip")

# 严格校验主机名/IP，防止任何 shell 注入字符落进探针目标配置
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,120}[A-Za-z0-9]$")

# 连续轮次之间的最小间隔（秒），防止脚本或异常重放几秒内连发 3 次就凑满确认轮数
_MIN_ROUND_GAP_SEC = 40
# 探活读数过期时间（秒）：与 vnstat 探针一致（5 分钟）
_STALE_AFTER = 5 * 60


def _tz(config: dict[str, str]) -> dt.tzinfo:
    try:
        return ZoneInfo(config.get("timezone") or "Asia/Shanghai")
    except Exception:
        return dt.timezone(dt.timedelta(hours=8))


def _today_str(config: dict[str, str], now: float | None = None) -> str:
    return dt.datetime.fromtimestamp(now if now is not None else time.time(), _tz(config)).strftime("%Y-%m-%d")


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _parse_host_port(text: str) -> tuple[str, int]:
    raw = str(text or "").strip()
    if not raw or ":" not in raw:
        raise ValueError("目标格式应为 域名或IP:端口，例如 sh-ct-v4.ip.zstaticcdn.com:80")
    host, port_s = raw.rsplit(":", 1)
    host = host.strip()
    if not _HOST_RE.match(host):
        raise ValueError(f"目标主机名不合法：{host}")
    try:
        port = int(port_s.strip())
    except ValueError as exc:
        raise ValueError(f"端口号应为 1–65535 的整数：{port_s}") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"端口号应在 1–65535 之间：{port}")
    return host, port


def parse_targets(raw: Any) -> list[dict[str, Any]]:
    """解析目标列表（兼容 JSON 字符串或列表）；损坏/为空时回退默认探活节点。"""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return [dict(item) for item in DEFAULT_TARGETS]
        try:
            parsed = json.loads(text)
        except Exception:
            return [dict(item) for item in DEFAULT_TARGETS]
    elif isinstance(raw, list):
        parsed = raw
    else:
        return [dict(item) for item in DEFAULT_TARGETS]

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for idx, item in enumerate(parsed):
        if not isinstance(item, dict):
            continue
        host = str(item.get("host") or "").strip()
        if not host or not _HOST_RE.match(host):
            continue
        try:
            port = int(item.get("port") or 80)
        except (TypeError, ValueError):
            continue
        if not 1 <= port <= 65535:
            continue
        key = (host.lower(), port)
        if key in seen:
            continue
        seen.add(key)
        label = _clean_label(item.get("label"), f"节点 {idx + 1}")
        tid = str(item.get("id") or f"t{idx + 1}").strip()
        tid = re.sub(r"[^A-Za-z0-9_\-]", "", tid) or f"t{idx + 1}"
        out.append({"id": tid[:24], "label": label, "host": host, "port": port})
        if len(out) >= 8:
            break
    return out if out else [dict(item) for item in DEFAULT_TARGETS]


def validate_targets(items: Any) -> list[dict[str, Any]]:
    """保存配置时的严格校验。"""
    if not isinstance(items, list) or not items:
        raise ValueError("至少需要配置 1 个探活节点（推荐保留 3 个不同线路节点）")
    if len(items) > 8:
        raise ValueError("最多支持配置 8 个探活节点")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError("节点配置格式错误")
        label = _clean_label(item.get("label"), f"节点 {idx + 1}")
        host = str(item.get("host") or "").strip()
        port_raw = item.get("port")
        # 也支持用户把 "host:port" 整串贴到 host 框里
        if ":" in host and (port_raw is None or str(port_raw).strip() == ""):
            host, port = _parse_host_port(host)
        else:
            if not _HOST_RE.match(host):
                raise ValueError(f"第 {idx + 1} 个节点主机名不合法：{host or '空'}")
            try:
                port = int(str(port_raw if port_raw is not None else 80).strip())
            except ValueError as exc:
                raise ValueError(f"第 {idx + 1} 个节点端口应为整数") from exc
            if not 1 <= port <= 65535:
                raise ValueError(f"第 {idx + 1} 个节点端口应在 1–65535 之间")
        key = (host.lower(), port)
        if key in seen:
            raise ValueError(f"节点重复：{host}:{port}")
        seen.add(key)
        tid = re.sub(r"[^A-Za-z0-9_\-]", "", str(item.get("id") or f"t{idx + 1}")) or f"t{idx + 1}"
        out.append(
            {
                "id": tid[:24],
                "label": label,
                "host": host,
                "port": port,
            }
        )
    return out


def config_view(config: dict[str, str] | None = None) -> dict[str, Any]:
    cfg = config if config is not None else repo.get_settings()
    action = str(cfg.get("netprobe_action") or "alert").strip()
    if action not in VALID_ACTIONS:
        action = "alert"
    intl_raw = str(cfg.get("netprobe_intl_target") or DEFAULT_INTL_TARGET).strip()
    try:
        ihost, iport = _parse_host_port(intl_raw)
        intl_target = f"{ihost}:{iport}"
    except ValueError:
        intl_target = DEFAULT_INTL_TARGET
    return {
        "enabled": cfg.get("netprobe_enabled", "1") == "1",
        "targets": parse_targets(cfg.get("netprobe_targets")),
        "intl_target": intl_target,
        "timeout": _clamp_int(cfg.get("netprobe_timeout"), 3, 2, 8),
        "confirm_rounds": _clamp_int(cfg.get("netprobe_confirm_rounds"), 3, 2, 10),
        "action": action,
        "cooldown_min": _clamp_int(cfg.get("netprobe_cooldown_min"), 60, 15, 1440),
        "daily_eip_cap": _clamp_int(cfg.get("netprobe_daily_eip_cap"), 1, 1, 3),
        "keep_old_eip": cfg.get("netprobe_keep_old_eip") == "1",
    }


def save_config(payload: dict[str, Any]) -> dict[str, Any]:
    updates: dict[str, str] = {}
    if "enabled" in payload:
        updates["netprobe_enabled"] = "1" if payload.get("enabled") else "0"
    if "targets" in payload:
        targets = validate_targets(payload.get("targets"))
        updates["netprobe_targets"] = json.dumps(targets, ensure_ascii=False)
    if "intl_target" in payload:
        raw = str(payload.get("intl_target") or "").strip()
        if not raw:
            updates["netprobe_intl_target"] = DEFAULT_INTL_TARGET
        else:
            host, port = _parse_host_port(raw)
            updates["netprobe_intl_target"] = f"{host}:{port}"
    if "timeout" in payload:
        val = _clamp_int(payload.get("timeout"), -1, 1, 99)
        if not 2 <= val <= 8:
            raise ValueError("单次 TCP 超时应在 2–8 秒之间")
        updates["netprobe_timeout"] = str(val)
    if "confirm_rounds" in payload:
        val = _clamp_int(payload.get("confirm_rounds"), -1, 1, 99)
        if not 2 <= val <= 10:
            raise ValueError("连续确认轮数应在 2–10 轮之间（防止瞬断误判）")
        updates["netprobe_confirm_rounds"] = str(val)
    if "action" in payload:
        action = str(payload.get("action") or "").strip()
        if action not in VALID_ACTIONS:
            raise ValueError("处置策略只能是 alert / failover / replace_eip")
        updates["netprobe_action"] = action
    if "cooldown_min" in payload:
        val = _clamp_int(payload.get("cooldown_min"), -1, 1, 9999)
        if not 15 <= val <= 1440:
            raise ValueError("冷却时间应在 15–1440 分钟之间")
        updates["netprobe_cooldown_min"] = str(val)
    if "daily_eip_cap" in payload:
        val = _clamp_int(payload.get("daily_eip_cap"), -1, 0, 99)
        if not 1 <= val <= 3:
            raise ValueError("单机每日自动换 IP 上限应在 1–3 次之间")
        updates["netprobe_daily_eip_cap"] = str(val)
    if "keep_old_eip" in payload:
        updates["netprobe_keep_old_eip"] = "1" if payload.get("keep_old_eip") else "0"

    if updates:
        prev_targets = repo.get_setting("netprobe_targets", "") or ""
        repo.set_settings(updates)
        # 更换探活目标后重置各实例的连续失败计数，避免基于已作废目标继续累加误触发处置
        if "netprobe_targets" in updates and updates["netprobe_targets"] != prev_targets:
            db.execute(
                "UPDATE net_probe_state SET fail_streak=0, first_fail_at=0, "
                "state=CASE WHEN state IN ('suspected','blocked') THEN 'idle' ELSE state END, "
                "updated_at=?",
                (int(time.time()),),
            )
        if updates.get("netprobe_enabled") == "0":
            close_pending_eip_events(
                reason="反向探针总开关已关闭，已结束新 IP 复核等待",
                detail_tag="反向探针已关闭",
            )
    return config_view()


def agent_payload(
    config: dict[str, str] | None = None,
    *,
    server_id: int | None = None,
) -> dict[str, Any]:
    """下发给探针脚本（/api/v1/probe/config 与 /api/v1/probe/report 回执）的精简目标配置。

    同时要求「全局总开关已开」且「该实例已单独开启反向探针（非默认开启）」才下发 enabled=True。
    """
    cfg = config_view(config)
    ihost, iport = _parse_host_port(cfg["intl_target"])
    active = bool(cfg["enabled"])
    if active and server_id is not None:
        active = bool(_get_row(server_id).get("enabled", 0))
    return {
        "enabled": active,
        "targets": cfg["targets"],
        "intl_target": {"host": ihost, "port": iport},
        "timeout": cfg["timeout"],
    }


def _get_row(server_id: int) -> dict[str, Any]:
    row = db.query_one("SELECT * FROM net_probe_state WHERE server_id=?", (int(server_id),))
    if row is None:
        return {
            "server_id": int(server_id),
            "enabled": 0,
            "auto_heal": 1,
            "state": "idle",
            "fail_streak": 0,
            "first_fail_at": 0,
            "intl_ok": 1,
            "results_json": "[]",
            "checked_at": 0,
            "last_alert_at": 0,
            "last_action_at": 0,
            "last_action_note": "",
            "daily_eip_day": "",
            "daily_eip_count": 0,
            "script_cap": 0,
            "updated_at": 0,
        }
    return dict(row)


def _save_row(row: dict[str, Any]) -> None:
    db.execute(
        "INSERT INTO net_probe_state("
        "  server_id, enabled, auto_heal, state, fail_streak, first_fail_at, intl_ok, "
        "  results_json, checked_at, last_alert_at, last_action_at, last_action_note, "
        "  daily_eip_day, daily_eip_count, script_cap, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(server_id) DO UPDATE SET "
        "  enabled=excluded.enabled, auto_heal=excluded.auto_heal, state=excluded.state, "
        "  fail_streak=excluded.fail_streak, first_fail_at=excluded.first_fail_at, "
        "  intl_ok=excluded.intl_ok, results_json=excluded.results_json, "
        "  checked_at=excluded.checked_at, last_alert_at=excluded.last_alert_at, "
        "  last_action_at=excluded.last_action_at, last_action_note=excluded.last_action_note, "
        "  daily_eip_day=excluded.daily_eip_day, daily_eip_count=excluded.daily_eip_count, "
        "  script_cap=excluded.script_cap, updated_at=excluded.updated_at",
        (
            int(row["server_id"]),
            int(row.get("enabled", 0)),
            int(row.get("auto_heal", 1)),
            str(row.get("state") or "idle"),
            int(row.get("fail_streak") or 0),
            int(row.get("first_fail_at") or 0),
            int(row.get("intl_ok", 1)),
            str(row.get("results_json") or "[]"),
            int(row.get("checked_at") or 0),
            int(row.get("last_alert_at") or 0),
            int(row.get("last_action_at") or 0),
            str(row.get("last_action_note") or ""),
            str(row.get("daily_eip_day") or ""),
            int(row.get("daily_eip_count") or 0),
            int(row.get("script_cap") or 0),
            int(row.get("updated_at") or int(time.time())),
        ),
    )


def _ensure_row(server_id: int, now: int) -> None:
    db.execute(
        "INSERT OR IGNORE INTO net_probe_state(server_id, updated_at) VALUES (?, ?)",
        (int(server_id), int(now)),
    )


def note_heartbeat(
    server_id: int,
    *,
    capable: bool,
    now_ts: float | None = None,
) -> None:
    """记录该实例上报探针脚本是否具备反向探针能力（1=新版支持，-1=旧版仅上报流量）。

    只更新 script_cap 单列并受按实例分片锁保护，绝不覆写 daily_eip_count / last_action_at。
    """
    target = 1 if capable else -1
    now = int(now_ts if now_ts is not None else time.time())
    with _server_lock(server_id):
        row = _get_row(server_id)
        if int(row.get("script_cap") or 0) == target:
            return
        _ensure_row(server_id, now)
        db.execute(
            "UPDATE net_probe_state SET script_cap=?, updated_at=? WHERE server_id=?",
            (target, now, int(server_id)),
        )


def set_server_enabled(server_id: int, enabled: bool) -> dict[str, Any]:
    """切换单台实例是否开启反向探针（默认关闭，需逐台开启）。"""
    if repo.get_server(server_id) is None:
        raise ValueError("实例不存在")
    now = int(time.time())
    with _server_lock(server_id):
        _ensure_row(server_id, now)
        if enabled:
            # 重新开启时清零旧 checked_at/results_json，让运行中实例自然进入「等待上报」而非误显已停机/超时
            db.execute(
                "UPDATE net_probe_state SET enabled=1, state='idle', fail_streak=0, first_fail_at=0, "
                "checked_at=0, results_json='[]', updated_at=? WHERE server_id=?",
                (now, int(server_id)),
            )
        else:
            db.execute(
                "UPDATE net_probe_state SET enabled=0, state='idle', fail_streak=0, first_fail_at=0, "
                "updated_at=? WHERE server_id=?",
                (now, int(server_id)),
            )
    if not enabled:
        close_pending_eip_events(
            int(server_id),
            reason="该实例反向探针已关闭，已结束新 IP 复核等待",
            detail_tag="反向探针已关闭",
        )
    return {"server_id": int(server_id), "server_enabled": bool(enabled)}


def set_server_auto_heal(server_id: int, enabled: bool) -> dict[str, Any]:
    if repo.get_server(server_id) is None:
        raise ValueError("实例不存在")
    now = int(time.time())
    with _server_lock(server_id):
        _ensure_row(server_id, now)
        db.execute(
            "UPDATE net_probe_state SET auto_heal=?, updated_at=? WHERE server_id=?",
            (1 if enabled else 0, now, int(server_id)),
        )
    return {"server_id": int(server_id), "auto_heal": bool(enabled)}


EIP_VERIFY_PROBE_ACTIVE_WINDOW = 24 * 3600


def is_enabled_for_server(
    server_id: int,
    config: dict[str, str] | None = None,
    *,
    now_ts: float | None = None,
) -> bool:
    """判断该实例当前是否具备接收反向探针首次心跳的条件（用于换 IP 后决定事件是否等待复核）。"""
    if not config_view(config)["enabled"]:
        return False
    row = _get_row(server_id)
    if not bool(row.get("enabled", 0)):
        return False
    # 明确识别为旧版仅上报流量脚本（script_cap == -1）的实例不会上报反向探针数据，无需干等
    if int(row.get("script_cap") or 0) == -1:
        return False
    server = repo.get_server(server_id)
    if server is None:
        return False
    if not str(server.get("probe_token_hash") or "").strip():
        return False
    if str(server.get("instance_status") or "") != "Running":
        return False
    # 仅生成过令牌但从未在 VPS 装过脚本（last_seen==0），或脚本已长期失联（>24h）→ 不空等 180 秒；
    # 放宽到 24 小时而非 5 分钟，避免国内面板在旧 IP 被阻断失联数十分钟后换 IP 时误跳过复核。
    last_seen = max(int(server.get("probe_last_at") or 0), int(row.get("checked_at") or 0))
    if last_seen <= 0:
        return False
    now = int(now_ts if now_ts is not None else time.time())
    return (now - last_seen) <= EIP_VERIFY_PROBE_ACTIVE_WINDOW


def _replace_wait_tag(detail: str, replacement: str) -> str:
    text = str(detail or "").strip()
    parts = [p.strip() for p in text.split(" / ") if p.strip() and p.strip() != EIP_VERIFY_WAIT_TAG]
    if replacement:
        parts.append(replacement)
    return " / ".join(parts)


def _format_probe_brief(targets: list[dict[str, Any]]) -> str:
    return " · ".join(
        f"{t['label']} {t['rtt_ms']}ms" if (t.get("ok") and t.get("rtt_ms") is not None)
        else (f"{t['label']} ✓" if t.get("ok") else f"{t['label']} ✗")
        for t in targets
    )


def close_pending_eip_events(
    server_id: int | None = None,
    *,
    reason: str = "",
    detail_tag: str = "",
) -> int:
    """收尾指定实例（或全服）正在等待反向探针复核的换 IP 事件，避免永久转圈。"""
    if server_id is None:
        rows = db.query(
            "SELECT id, detail FROM events WHERE status='running' AND pending_kind=?",
            (EIP_VERIFY_PENDING_KIND,),
        )
    else:
        rows = db.query(
            "SELECT id, detail FROM events WHERE server_id=? AND status='running' AND pending_kind=?",
            (int(server_id), EIP_VERIFY_PENDING_KIND),
        )
    closed = 0
    for row in rows:
        eid = int(row["id"])
        if reason:
            repo.add_event_progress(eid, reason)
        new_detail = _replace_wait_tag(str(row["detail"] or ""), detail_tag)
        repo.finish_event(eid, "done", new_detail)
        closed += 1
    return closed


def _eip_bound_at(event_id: int) -> int:
    """查出对应换 IP / 回退任务确认新 IP 绑定到 ECS 的时间戳，确保只认绑定后发起的新心跳。"""
    row = db.query_one("SELECT data FROM eip_replacements WHERE event_id=?", (int(event_id),))
    if row is None:
        return 0
    try:
        data = json.loads(row["data"] or "{}")
    except (TypeError, ValueError):
        return 0
    try:
        return max(0, int(data.get("bound_at") or 0))
    except (TypeError, ValueError):
        return 0


def _settle_eip_verify_events(
    server_id: int,
    targets: list[dict[str, Any]],
    intl_ok: bool,
    now: int,
    *,
    timeout_sec: int = 3,
    rechecked: bool = False,
) -> int:
    """收到新 IP 绑定后的首次反向探针真实心跳时立即收尾事件（绝不等满 3 轮确认）。

    探针脚本单轮耗时上界：
    - 正常（单轮并发探测）：timeout_sec + HTTP 开销（保守留 +4s）；
    - 全不通（Stage-1：首轮 timeout + sleep 5 + 二次复核 timeout + 海外基准 timeout）：3 * timeout_sec + 8s。
    只有当心跳抵达时刻严格晚于事件进入等待（now > finish_ts）且距新 IP 绑定（bound_at）已超过该上界，
    才能数学保证本轮探测是在新 IP 绑上实例之后才发起的真实结果；否则跳过，继续等下一轮心跳。
    """
    rows = db.query(
        "SELECT id, detail, pending_ts, ts FROM events "
        "WHERE server_id=? AND status='running' AND pending_kind=? ORDER BY id",
        (int(server_id), EIP_VERIFY_PENDING_KIND),
    )
    if not rows:
        return 0
    ok_count = sum(1 for t in targets if t["ok"])
    total_count = len(targets)
    to = max(2, min(8, int(timeout_sec or 3)))
    need_after_bound = (3 * to + 8) if (rechecked or ok_count == 0) else (to + 4)
    probe_line = _format_probe_brief(targets)
    settled = 0
    for row in rows:
        eid = int(row["id"])
        finish_ts = int(row["pending_ts"] or row["ts"] or 0)
        if finish_ts > 0 and now <= finish_ts:
            continue
        bound_at = _eip_bound_at(eid) or finish_ts
        if bound_at > 0 and now - bound_at < need_after_bound:
            # 该心跳可能是在新 IP 绑定之前（旧 IP 时期）就已发起的在途探测，跳过等下一次真实心跳
            continue
        old_detail = str(row["detail"] or "")
        if ok_count > 0:
            if ok_count == total_count:
                tag = "反向探针：连通正常"
                step = f"反向探针复核：连通正常（{probe_line}）" if probe_line else "反向探针复核：连通正常"
            else:
                tag = "反向探针：部分异常"
                step = f"反向探针复核：部分异常（{probe_line}）" if probe_line else "反向探针复核：部分异常"
            repo.add_event_progress(eid, step)
            repo.finish_event(eid, "done", _replace_wait_tag(old_detail, tag))
        elif not intl_ok:
            tag = "反向探针：本机外网异常"
            repo.add_event_progress(
                eid,
                "反向探针复核：本机外网异常（海外基准暂不通），暂无法判定新 IP 连通性，请稍后在反向探针页确认",
            )
            repo.update_event(eid, level="warning")
            repo.finish_event(eid, "done", _replace_wait_tag(old_detail, tag))
        else:
            tag = "反向探针：全部探活节点不通"
            step = (
                f"反向探针复核：全部探活节点不通（海外基准正常，{probe_line}），建议观察或回退"
                if probe_line
                else "反向探针复核：全部探活节点不通（海外基准正常），建议观察或回退"
            )
            repo.add_event_progress(eid, step)
            repo.update_event(eid, level="warning")
            repo.finish_event(eid, "done", _replace_wait_tag(old_detail, tag))
        settled += 1
    return settled


def expire_pending_eip_events(
    now_ts: float | None = None,
    *,
    timeout: int = EIP_VERIFY_TIMEOUT,
) -> int:
    """定时兜底：换 IP 事件等反向探针心跳超时（或实例停机/关闭探针）后自动收尾。"""
    rows = db.query(
        "SELECT id, server_id, detail, pending_ts, ts FROM events "
        "WHERE status='running' AND pending_kind=?",
        (EIP_VERIFY_PENDING_KIND,),
    )
    if not rows:
        return 0
    now = int(now_ts if now_ts is not None else time.time())
    cfg = repo.get_settings()
    closed = 0
    for row in rows:
        eid = int(row["id"])
        sid = int(row["server_id"] or 0)

        def _expire_one() -> int:
            cur = db.query_one(
                "SELECT id, detail, pending_ts, ts FROM events "
                "WHERE id=? AND status='running' AND pending_kind=?",
                (eid, EIP_VERIFY_PENDING_KIND),
            )
            if cur is None:
                return 0
            old_detail = str(cur["detail"] or "")
            base = int(cur["pending_ts"] or cur["ts"] or now)
            if not sid or not is_enabled_for_server(sid, cfg, now_ts=now):
                repo.add_event_progress(eid, "实例已停机或反向探针已关闭，已结束新 IP 复核等待")
                repo.finish_event(eid, "done", _replace_wait_tag(old_detail, ""))
                return 1
            if now - base >= int(timeout):
                repo.add_event_progress(eid, "超时未收到反向探针心跳，已结束等待（可稍后在反向探针页查看）")
                repo.finish_event(eid, "done", _replace_wait_tag(old_detail, "反向探针：上报超时"))
                return 1
            return 0

        if sid > 0:
            with _server_lock(sid):
                closed += _expire_one()
        else:
            closed += _expire_one()
    return closed


def reset_server_state(server_id: int) -> dict[str, Any]:
    """手动清零该实例的连续阻断计数与冷却状态（保留 daily_eip_count 防绕过熔断，清 checked_at 使其自然等下次上报）。"""
    if repo.get_server(server_id) is None:
        raise ValueError("实例不存在")
    now = int(time.time())
    with _server_lock(server_id):
        _ensure_row(server_id, now)
        db.execute(
            "UPDATE net_probe_state SET state='idle', fail_streak=0, first_fail_at=0, "
            "checked_at=0, results_json='[]', last_alert_at=0, last_action_at=0, "
            "last_action_note='', updated_at=? WHERE server_id=?",
            (now, int(server_id)),
        )
    return {"ok": True}


def _parse_report_targets(raw_targets: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_targets, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_targets[:8]:
        if not isinstance(item, dict):
            continue
        host = str(item.get("host") or "").strip()
        if not host:
            continue
        try:
            port = int(item.get("port") or 80)
        except (TypeError, ValueError):
            port = 80
        ok = bool(item.get("ok"))
        rtt_raw = item.get("rtt_ms")
        rtt_ms: int | None
        try:
            rtt_ms = int(round(float(rtt_raw))) if (ok and rtt_raw is not None) else None
            if rtt_ms is not None and rtt_ms < 0:
                rtt_ms = 0
        except (TypeError, ValueError):
            rtt_ms = None
        out.append(
            {
                "id": str(item.get("id") or "")[:24],
                "label": (str(item.get("label") or host))[:24],
                "host": host[:128],
                "port": port,
                "ok": ok,
                "rtt_ms": rtt_ms,
            }
        )
    return out


def _scope_for(server_id: int) -> tuple[str, str]:
    """返回 (scope, group_name)，让反向探针通知标题括号与超限停机完全一致。"""
    owner = owners.managed_map().get(server_id)
    if not owner:
        return messages.SCOPE_IDLE, ""
    kind = str(owner.get("kind") or "")
    name = str(owner.get("name") or "")
    if kind == "group":
        return messages.SCOPE_GROUP, name
    if kind == "balance":
        return messages.SCOPE_BALANCE, name
    if kind == "keepalive":
        return messages.SCOPE_KEEPALIVE, ""
    return messages.SCOPE_IDLE, ""


def _ddns_for_server(server_id: int) -> str:
    """查出这台实例（或其所属换班组 / 均衡组）绑定的 DDNS 域名，供通知 IP 行下方展示。"""
    try:
        owner = owners.managed_map().get(server_id)
        recs: list[str] = []
        for row in repo.list_dns_records():
            tk = str(row.get("target_kind") or "")
            tid = int(row.get("target_id") or 0)
            rec = str(row.get("record") or "").strip()
            if not rec:
                continue
            if tk == "server" and tid == server_id:
                recs.append(rec)
            elif owner and tk == "group" and owner.get("kind") == "group" and tid == int(owner.get("group_id") or 0):
                recs.append(rec)
            elif owner and tk == "balance" and owner.get("kind") == "balance" and tid == int(owner.get("group_id") or 0):
                recs.append(rec)
        return "、".join(dict.fromkeys(recs))
    except Exception:  # noqa: BLE001
        return ""


def _notify_block(
    config: dict[str, str],
    server: dict[str, Any],
    targets: list[dict[str, Any]],
    *,
    title: str,
    summary: str,
    action_note: str = "",
    streak: int = 0,
    recovered: bool = False,
    level: str = "warning",
) -> None:
    server_id = int(server["id"])
    label = str(server.get("label") or f"#{server_id}")
    ip = str(server.get("public_ip") or "—")
    scope, group_name = _scope_for(server_id)
    if scope == messages.SCOPE_GROUP and group_name:
        ev_obj = messages.obj_duty(group_name, label)
    elif scope == messages.SCOPE_BALANCE and group_name:
        ev_obj = messages.obj_balance_duty(group_name, label)
    else:
        ev_obj = messages.obj_server(label)
    probe_line = " · ".join(
        f"{t['label']} {t['rtt_ms']}ms" if (t.get("ok") and t.get("rtt_ms") is not None)
        else (f"{t['label']} ✓" if t.get("ok") else f"{t['label']} ✗")
        for t in targets
    )
    lead = "已恢复联通" if recovered else (action_note or summary)
    detail_tail = f"IP {ip}" + (f" · {probe_line}" if probe_line else "")
    event_id = repo.add_event(
        "netprobe",
        messages.ev(title, ev_obj),
        f"{lead} / {detail_tail}",
        server_id=server_id,
        level=level,
    )
    iid = str(server.get("instance_id") or "—")
    used = messages._used(server)
    quota = float(server.get("quota_gb") or 0)
    threshold = float(server.get("threshold_gb") or 0)
    repo.add_event_progress(
        event_id,
        f"实例 {iid} · IP {ip} · 已用 {used:.2f} / {quota:.0f} GB（阈值 {threshold:.0f} GB）",
    )
    if probe_line:
        repo.add_event_progress(event_id, f"探活节点：{probe_line}")
    if action_note and not recovered:
        repo.add_event_progress(event_id, f"处置：{action_note}")
    elif recovered:
        repo.add_event_progress(event_id, "探活节点已恢复连通，连续阻断计数已清零")
    if config.get("notify_enabled", "1") == "1" and (
        config.get("notify_on_limit_stop", "1") == "1" or config.get("notify_on_error", "1") == "1"
    ):
        try:
            ddns_text = _ddns_for_server(server_id)
            msg = (
                messages.netprobe_recovered(
                    server,
                    targets,
                    group_name=group_name,
                    scope=scope,
                    ddns_status=ddns_text,
                )
                if recovered
                else messages.netprobe_blocked(
                    server,
                    targets,
                    streak=streak,
                    action_note=action_note or summary,
                    group_name=group_name,
                    scope=scope,
                    ddns_status=ddns_text,
                )
            )
            results = notify.send_all(config, msg)
            notify.note_notify(event_id, results)
        except Exception:  # noqa: BLE001
            log.exception("反向探针通知发送失败")
    repo.finish_event(event_id, "done")


def _dispatch_notify(
    cfg_raw: dict[str, str],
    server: dict[str, Any],
    targets: list[dict[str, Any]],
    *,
    title: str,
    summary: str,
    action_note: str = "",
    streak: int = 0,
    recovered: bool = False,
    level: str = "warning",
) -> None:
    """在锁外发送事件与通知；生产环境放到后台线程避免外部 HTTP/SMTP 超时阻塞 60s 心跳。"""
    if settings.DRY_RUN:
        _notify_block(
            cfg_raw, server, targets,
            title=title, summary=summary, action_note=action_note,
            streak=streak, recovered=recovered, level=level,
        )
        return
    threading.Thread(
        target=_notify_block,
        args=(cfg_raw, server, targets),
        kwargs={
            "title": title,
            "summary": summary,
            "action_note": action_note,
            "streak": streak,
            "recovered": recovered,
            "level": level,
        },
        name=f"netprobe-notify-{server.get('id')}",
        daemon=True,
    ).start()


def _execute_failover(
    cfg_raw: dict[str, str],
    server: dict[str, Any],
    targets: list[dict[str, Any]],
    *,
    detail_prefix: str,
    streak: int,
) -> None:
    """实际执行组内故障转移，并按真实成败落盘 note 与发送通知（绝不先报成功、后台静默失败）。"""
    from . import balance
    from .shift import engine

    server_id = int(server["id"])
    owner = owners.managed_map().get(server_id)
    ok_act = False
    act_note = "单机保活无备用机可切，已退回仅告警"
    if not owner or not owner.get("active"):
        act_note = "实例未加入启用的换班组或均衡组，已退回仅告警"
    else:
        kind = str(owner.get("kind") or "")
        gid = int(owner.get("group_id") or 0)
        gname = str(owner.get("name") or f"#{gid}")
        if kind in ("group", "balance") and gid:
            if not owner.get("duty"):
                act_note = "实例当前非当班，无需故障转移"
            elif server_id in eip.pending_ids():
                act_note = "该实例正在更换 IP，暂缓组内故障转移"
            else:
                try:
                    with eip.shared() as allowed:
                        if not allowed:
                            act_note = "系统正在执行更换 IP，暂缓组内故障转移"
                        elif kind == "group":
                            engine.failover_switch(gid, server_id, reason="netprobe")
                            ok_act = True
                            act_note = f"已自动触发换班组「{gname}」组内故障转移"
                        else:
                            balance.failover_switch(gid, server_id, reason="netprobe")
                            ok_act = True
                            act_note = f"已自动触发均衡组「{gname}」组内故障转移"
                except Exception as exc:  # noqa: BLE001
                    log.warning("反向探针触发组内故障转移失败 kind=%s group=%s: %s", kind, gid, exc)
                    act_note = f"组内故障转移失败（{exc}），已退回仅告警"

    note = f"{detail_prefix}；{act_note}"
    with _server_lock(server_id):
        db.execute(
            "UPDATE net_probe_state SET last_action_note=?, updated_at=? WHERE server_id=?",
            (note, int(time.time()), server_id),
        )
    _notify_block(
        cfg_raw,
        server,
        targets,
        title="反向探针确认阻断，已故障转移" if ok_act else "反向探针确认阻断（故障转移失败，仅告警）",
        summary=note,
        action_note=act_note,
        streak=streak,
        level="warning" if ok_act else "error",
    )


def _execute_replace_eip(
    cfg_raw: dict[str, str],
    cfg: dict[str, Any],
    server: dict[str, Any],
    targets: list[dict[str, Any]],
    *,
    today: str,
    used_before: int,
    cap: int,
    detail_prefix: str,
    streak: int,
) -> None:
    """在锁外执行 eip.preview + eip.enqueue；失败时回退预占的 daily_eip_count 并推送准确告警。"""
    server_id = int(server["id"])
    ok_act = False
    try:
        if server_id in eip.pending_ids():
            act_note = "该实例已有换 IP 任务在执行中，跳过重复触发"
        else:
            preview = eip.preview(server_id, force=True)
            if preview.get("problem") or not preview.get("confirmation") or not preview.get("old_ip"):
                reason = str(preview.get("problem") or "无法确认当前 EIP 配置")
                act_note = f"换 IP 预检未通过（{reason}），已退回仅告警"
            else:
                eip.enqueue(
                    server_id,
                    uuid.uuid4().hex,
                    str(preview["old_ip"]),
                    str(preview["confirmation"]),
                    keep_old=bool(cfg["keep_old_eip"]),
                )
                ok_act = True
                act_note = f"已自动触发无损换 IP（旧 IP {preview['old_ip']}，今日第 {used_before + 1}/{cap} 次）"
    except Exception as exc:  # noqa: BLE001
        act_note = f"自动换 IP 入队失败（{exc}），已退回仅告警"

    note = f"{detail_prefix}；{act_note}"
    with _server_lock(server_id):
        if ok_act:
            db.execute(
                "UPDATE net_probe_state SET last_action_note=?, updated_at=? WHERE server_id=?",
                (note, int(time.time()), server_id),
            )
        else:
            # 预检/入队未成功，回退刚才预占的每日次数
            db.execute(
                "UPDATE net_probe_state SET daily_eip_count=CASE WHEN daily_eip_day=? AND daily_eip_count>0 "
                "THEN daily_eip_count-1 ELSE daily_eip_count END, last_action_note=?, updated_at=? WHERE server_id=?",
                (today, note, int(time.time()), server_id),
            )
    _notify_block(
        cfg_raw,
        server,
        targets,
        title="反向探针确认阻断，已自动换 IP" if ok_act else "反向探针确认阻断（未换 IP）",
        summary=note,
        action_note=act_note,
        streak=streak,
        level="warning" if ok_act else "error",
    )


def ingest(
    server: dict[str, Any],
    net_data: Any,
    config: dict[str, str] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """接收探针脚本上报的反向 TCP 探测结果，推进逐级确认状态机。

    锁粒度按 server_id 分片，且所有外部 RPC（eip.preview/failover）与通知均在锁外执行，
    避免任一实例触发阻断时拖慢全服 vnstat 流量心跳。
    """
    cfg_raw = config if config is not None else repo.get_settings()
    cfg = config_view(cfg_raw)
    if not cfg["enabled"] or not isinstance(net_data, dict):
        return {"accepted": False}

    targets = _parse_report_targets(net_data.get("targets"))
    if not targets:
        return {"accepted": False}

    # 若脚本刚切换过目标、上报内容与当前配置的目标集完全无交集，忽略旧目标结果并让回执带回新目标
    configured_pairs = {(str(t["host"]).lower(), int(t["port"])) for t in cfg["targets"]}
    reported_pairs = {(str(t["host"]).lower(), int(t["port"])) for t in targets}
    if configured_pairs and reported_pairs.isdisjoint(configured_pairs):
        return {"accepted": False, "reason": "stale_targets"}

    now = int(now_ts if now_ts is not None else time.time())
    server_id = int(server["id"])
    with _server_lock(server_id):
        result, deferred = _ingest_locked(server, net_data, cfg_raw, cfg, targets, now, server_id)

    if deferred is not None:
        kind = deferred["kind"]
        if kind == "notify":
            _dispatch_notify(
                cfg_raw, server, targets,
                title=deferred["title"],
                summary=deferred["summary"],
                action_note=deferred.get("action_note", ""),
                streak=deferred.get("streak", 0),
                recovered=deferred.get("recovered", False),
                level=deferred.get("level", "warning"),
            )
        elif kind == "failover":
            if settings.DRY_RUN:
                _execute_failover(
                    cfg_raw, server, targets,
                    detail_prefix=deferred["detail_prefix"],
                    streak=deferred["streak"],
                )
            else:
                threading.Thread(
                    target=_execute_failover,
                    args=(cfg_raw, server, targets),
                    kwargs={"detail_prefix": deferred["detail_prefix"], "streak": deferred["streak"]},
                    name=f"netprobe-failover-{server_id}",
                    daemon=True,
                ).start()
        elif kind == "replace_eip":
            if settings.DRY_RUN:
                _execute_replace_eip(
                    cfg_raw, cfg, server, targets,
                    today=deferred["today"],
                    used_before=deferred["used_before"],
                    cap=deferred["cap"],
                    detail_prefix=deferred["detail_prefix"],
                    streak=deferred["streak"],
                )
            else:
                threading.Thread(
                    target=_execute_replace_eip,
                    args=(cfg_raw, cfg, server, targets),
                    kwargs={
                        "today": deferred["today"],
                        "used_before": deferred["used_before"],
                        "cap": deferred["cap"],
                        "detail_prefix": deferred["detail_prefix"],
                        "streak": deferred["streak"],
                    },
                    name=f"netprobe-eip-{server_id}",
                    daemon=True,
                ).start()
    return result


def _ingest_locked(
    server: dict[str, Any],
    net_data: dict[str, Any],
    cfg_raw: dict[str, str],
    cfg: dict[str, Any],
    targets: list[dict[str, Any]],
    now: int,
    server_id: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    row = _get_row(server_id)
    if not bool(row.get("enabled", 0)):
        return {"accepted": False}, None
    prev_state = str(row.get("state") or "idle")
    prev_checked = int(row.get("checked_at") or 0)
    was_blocked = prev_state == "blocked" or (
        int(row.get("first_fail_at") or 0) > 0
        and int(row.get("last_alert_at") or 0) >= int(row.get("first_fail_at") or 0)
        and int(row.get("fail_streak") or 0) >= int(cfg["confirm_rounds"])
    )

    ok_count = sum(1 for t in targets if t["ok"])
    total_count = len(targets)
    intl_ok_raw = net_data.get("intl_ok")
    intl_ok = True if intl_ok_raw is None else bool(intl_ok_raw)
    rechecked = bool(net_data.get("rechecked"))
    probe_timeout = int(cfg.get("timeout") or 3)

    row["results_json"] = json.dumps(targets, ensure_ascii=False)
    row["intl_ok"] = 1 if intl_ok else 0
    row["script_cap"] = 1
    row["updated_at"] = now

    # ---- 分支 A：至少 1 个探活节点联通 → 绝不判阻断，立即清零连续失败 ----
    if ok_count > 0:
        row["checked_at"] = now
        new_state = "ok" if ok_count == total_count else "degraded"
        row["state"] = new_state
        row["fail_streak"] = 0
        row["first_fail_at"] = 0
        row["last_action_note"] = ""
        _save_row(row)
        _settle_eip_verify_events(
            server_id, targets, intl_ok, now, timeout_sec=probe_timeout, rechecked=rechecked,
        )
        deferred = None
        if was_blocked:
            ok_names = "、".join(t["label"] for t in targets if t["ok"])
            deferred = {
                "kind": "notify",
                "title": "反向探针已恢复",
                "summary": f"探活节点已恢复连通（{ok_names}）",
                "recovered": True,
                "level": "info",
            }
        return {"accepted": True, "state": new_state, "fail_streak": 0}, deferred

    # ---- 分支 B：全部探活节点失败 → 逐级验证防误判 ----
    # 护栏：本机海外基准也不通，说明是 VPS 自身断网/网卡异常，绝不当作 IP 阻断
    if not intl_ok:
        # 长时间本机断网期间不续命旧的 suspected 连续失败计数，避免恢复外网后单次抖动直接误判阻断
        if prev_state != "blocked" and prev_checked > 0 and now - prev_checked > _STALE_AFTER:
            row["fail_streak"] = 0
            row["first_fail_at"] = 0
        row["state"] = "local_down"
        row["last_action_note"] = "海外基准节点同时不通，判定为本机外网异常（非 IP 阻断），不触发处置"
        _save_row(row)
        _settle_eip_verify_events(
            server_id, targets, False, now, timeout_sec=probe_timeout, rechecked=True,
        )
        return {"accepted": True, "state": "local_down", "fail_streak": int(row["fail_streak"])}, None

    # 实例不在 Running 或没有公网 IP：不累积阻断计数
    if str(server.get("instance_status") or "") not in ("Running", "") or not str(server.get("public_ip") or "").strip():
        row["checked_at"] = now
        row["state"] = "idle"
        row["fail_streak"] = 0
        row["first_fail_at"] = 0
        _save_row(row)
        return {"accepted": True, "state": "idle", "fail_streak": 0}, None

    if server_id in eip.pending_ids():
        row["checked_at"] = now
        # 换 IP 期间保留原有 blocked 状态（不降级为 suspected），确保新 IP 联通后正常发出恢复通知
        row["state"] = "blocked" if prev_state == "blocked" else "suspected"
        row["last_action_note"] = "正在更换公网 IP，暂缓阻断计数"
        _save_row(row)
        return {"accepted": True, "state": row["state"], "fail_streak": int(row["fail_streak"])}, None

    # 换 IP 成功后的首次真实心跳：不等满 3 轮，立刻把「全部探活节点不通」回写给正在等待的换 IP 事件
    _settle_eip_verify_events(
        server_id, targets, True, now, timeout_sec=probe_timeout, rechecked=True,
    )

    # 跨轮间隔保护：
    # - 距上次有效失败超过 _STALE_AFTER（5 分钟）说明是孤立新故障，重置 streak=1 防止跨天残留凑满确认；
    # - 距上次不足 _MIN_ROUND_GAP_SEC（40 秒）不叠加轮数，也不前推 checked_at。
    streak = int(row.get("fail_streak") or 0)
    first_fail = int(row.get("first_fail_at") or 0)
    if streak == 0 or (prev_checked > 0 and now - prev_checked > _STALE_AFTER):
        streak = 1
        first_fail = now
        row["checked_at"] = now
    elif now - prev_checked >= _MIN_ROUND_GAP_SEC:
        streak += 1
        row["checked_at"] = now
    row["fail_streak"] = streak
    row["first_fail_at"] = first_fail

    need_rounds = int(cfg["confirm_rounds"])
    min_span = max(0, (need_rounds - 1) * 45)
    confirmed = streak >= need_rounds and (now - first_fail) >= min_span

    if not confirmed:
        row["state"] = "suspected"
        row["last_action_note"] = f"全部 {total_count} 个探活节点不通，逐级复核中（第 {streak}/{need_rounds} 轮）"
        _save_row(row)
        return {"accepted": True, "state": "suspected", "fail_streak": streak}, None

    # ---- 已通过全部多级验证：升级为 blocked ----
    row["state"] = "blocked"
    cooldown_sec = int(cfg["cooldown_min"]) * 60
    last_action = int(row.get("last_action_at") or 0)
    in_cooldown = last_action > 0 and (now - last_action) < cooldown_sec

    if in_cooldown:
        left_min = max(1, (cooldown_sec - (now - last_action) + 59) // 60)
        row["last_action_note"] = f"确认阻断（第 {streak} 轮），处于冷却期（约 {left_min} 分钟后可再次处置）"
        _save_row(row)
        return {"accepted": True, "state": "blocked", "fail_streak": streak}, None

    action = cfg["action"]
    auto_heal_allowed = bool(row.get("auto_heal", 1))
    today = _today_str(cfg_raw, now)
    detail_prefix = f"连续 {streak} 轮全部 {total_count} 个探活节点 TCP 不可达（海外基准正常）"

    if action == "replace_eip" and auto_heal_allowed:
        used_today = int(row.get("daily_eip_count") or 0) if row.get("daily_eip_day") == today else 0
        cap = int(cfg["daily_eip_cap"])
        if total_count < 2:
            act_note = "配置的目标不足 2 个，为防误判已禁止自动换 IP，改为仅告警"
            note = f"{detail_prefix}；{act_note}"
            row["last_alert_at"] = now
            row["last_action_at"] = now
            row["last_action_note"] = note
            _save_row(row)
            return {"accepted": True, "state": "blocked", "fail_streak": streak}, {
                "kind": "notify",
                "title": "反向探针确认阻断（仅告警）",
                "summary": note,
                "action_note": act_note,
                "streak": streak,
                "level": "warning",
            }
        if used_today >= cap:
            act_note = f"已达单机每日自动换 IP 上限（{used_today}/{cap} 次），今日熔断改为仅告警"
            note = f"{detail_prefix}；{act_note}"
            row["last_alert_at"] = now
            row["last_action_at"] = now
            row["last_action_note"] = note
            _save_row(row)
            return {"accepted": True, "state": "blocked", "fail_streak": streak}, {
                "kind": "notify",
                "title": "反向探针确认阻断（未换 IP）",
                "summary": note,
                "action_note": act_note,
                "streak": streak,
                "level": "error",
            }
        # 锁内先预占冷却与当日次数，避免并发请求穿透熔断；真正 RPC 放锁外执行，失败自动回退计数
        row["daily_eip_day"] = today
        row["daily_eip_count"] = used_today + 1
        row["last_alert_at"] = now
        row["last_action_at"] = now
        row["last_action_note"] = f"{detail_prefix}；正在执行换 IP 预检…"
        _save_row(row)
        return {"accepted": True, "state": "blocked", "fail_streak": streak}, {
            "kind": "replace_eip",
            "today": today,
            "used_before": used_today,
            "cap": cap,
            "detail_prefix": detail_prefix,
            "streak": streak,
        }
    elif action == "failover" and auto_heal_allowed:
        row["last_alert_at"] = now
        row["last_action_at"] = now
        row["last_action_note"] = f"{detail_prefix}；正在尝试组内故障转移…"
        _save_row(row)
        return {"accepted": True, "state": "blocked", "fail_streak": streak}, {
            "kind": "failover",
            "detail_prefix": detail_prefix,
            "streak": streak,
        }
    else:
        act_note = "未开启本机自动处置，仅推送告警" if (action != "alert" and not auto_heal_allowed) else "当前策略为仅告警，请视情况手动换 IP 或切班"
        note = f"{detail_prefix}；{act_note}"
        row["last_alert_at"] = now
        row["last_action_at"] = now
        row["last_action_note"] = note
        _save_row(row)
        return {"accepted": True, "state": "blocked", "fail_streak": streak}, {
            "kind": "notify",
            "title": "反向探针确认阻断（仅告警）",
            "summary": note,
            "action_note": act_note,
            "streak": streak,
            "level": "warning",
        }


def describe_server(
    server: dict[str, Any],
    row: dict[str, Any] | None = None,
    config: dict[str, str] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """单台实例的反向探针状态摘要（供 NodeDetailModal 与 NetProbeView 共用）。"""
    cfg = config_view(config)
    now = int(now_ts if now_ts is not None else time.time())
    today = _today_str(config if config is not None else repo.get_settings(), now)
    server_id = int(server["id"])
    st = row if row is not None else _get_row(server_id)

    probe_info = probe.describe(server, now=now)
    checked_at = int(st.get("checked_at") or 0)
    try:
        targets = json.loads(st.get("results_json") or "[]")
        if not isinstance(targets, list):
            targets = []
    except Exception:
        targets = []

    server_enabled = bool(st.get("enabled", 0))
    raw_state = str(st.get("state") or "idle")
    script_cap = int(st.get("script_cap") or 0)
    updated_at = int(st.get("updated_at") or 0)
    stale = checked_at > 0 and (now - checked_at) > _STALE_AFTER
    # 精准识别旧版探针：
    # - script_cap == -1：已观测到该实例的旧版脚本心跳（无 net_probe_v 且无 net_probe），立刻提示待重装；
    # - script_cap == 1：已确认新版脚本，刚开开关后最多等 2 轮心跳，绝不误报待重装；
    # - script_cap == 0：面板刚升级还未见过新版心跳：
    #   · 运行中（active）：宽限 150 秒（约 2 轮心跳）后再判待重装；
    #   · 停机/离线但历史曾上报过旧探针（stale 且 last_at > 0）：直接判待重装（开机后跑的仍是旧脚本）。
    upgrade_needed = bool(
        cfg["enabled"]
        and server_enabled
        and probe_info["enabled"]
        and probe_info["state"] in ("active", "stale")
        and checked_at == 0
        and (
            script_cap == -1
            or (
                script_cap == 0
                and (
                    (probe_info["state"] == "stale" and int(probe_info.get("last_at") or 0) > 0)
                    or (updated_at > 0 and (now - updated_at) >= 150)
                )
            )
        )
    )
    inst_status = str(server.get("instance_status") or "")
    is_stopped = inst_status in ("Stopped", "Stopping")
    if not cfg["enabled"] or not server_enabled:
        effective_state = "disabled"
    elif not probe_info["enabled"]:
        effective_state = "no_probe"
    elif upgrade_needed:
        effective_state = "upgrade_needed"
    elif is_stopped:
        effective_state = "idle"
    elif checked_at == 0:
        effective_state = "pending"
    elif stale:
        effective_state = "stale"
    else:
        effective_state = raw_state

    daily_used = int(st.get("daily_eip_count") or 0) if st.get("daily_eip_day") == today else 0
    action_note = str(st.get("last_action_note") or "")
    # 兼容老版本残留：此前手动重置会在库里留下「已手动重置状态」且恢复/停机也不清，升级后直接隐藏
    if action_note == "已手动重置状态":
        action_note = ""
    return {
        "enabled": cfg["enabled"],
        "server_enabled": server_enabled,
        "state": effective_state,
        "fail_streak": int(st.get("fail_streak") or 0),
        "confirm_rounds": cfg["confirm_rounds"],
        "intl_ok": bool(st.get("intl_ok", 1)),
        "auto_heal": bool(st.get("auto_heal", 1)),
        "targets": targets,
        "checked_at": checked_at,
        "last_action_at": int(st.get("last_action_at") or 0),
        "last_action_note": action_note,
        "daily_eip_count": daily_used,
        "daily_eip_cap": cfg["daily_eip_cap"],
        "upgrade_needed": upgrade_needed,
    }


def snapshot(config: dict[str, str] | None = None, now_ts: float | None = None) -> dict[str, Any]:
    """反向探针模块页完整快照。"""
    cfg_raw = config if config is not None else repo.get_settings()
    cfg = config_view(cfg_raw)
    now = int(now_ts if now_ts is not None else time.time())
    rows = {int(r["server_id"]): dict(r) for r in db.query("SELECT * FROM net_probe_state")}
    managed = owners.managed_map()
    items: list[dict[str, Any]] = []
    for server in repo.list_servers():
        sid = int(server["id"])
        pinfo = probe.describe(server)
        np = describe_server(server, rows.get(sid), cfg_raw, now)
        items.append(
            {
                "server_id": sid,
                "label": server.get("label") or "",
                "instance_id": server.get("instance_id") or "",
                "region_id": server.get("region_id") or "",
                "site": repo.normalize_site(server.get("site")),
                "instance_status": server.get("instance_status") or "Unknown",
                "public_ip": server.get("public_ip") or "",
                "probe_enabled": pinfo["enabled"],
                "probe_state": pinfo["state"],
                "managed": managed.get(sid),
                **np,
            }
        )
    return {
        "now_ts": now,
        "config": cfg,
        "defaults": {
            "targets": DEFAULT_TARGETS,
            "intl_target": DEFAULT_INTL_TARGET,
        },
        "items": items,
    }
