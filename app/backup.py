"""配置一键加密备份与原子恢复。

设计原则：
- 备份文件使用用户提供的口令（PBKDF2-HMAC-SHA256 + AES-256-GCM）加密，不绑定源机器 master.key，
  可直接跨服务器 / 跨容器导入恢复；
- 恢复时自动用目标机器自己的 master.key 重新加密所有敏感字段（AK/SK、DNS Token、通知密钥）；
- 刻意不覆盖目标机器的管理员登录凭据与 2FA 配置，防止迁移到新环境后把自己锁在门外；
- 运行态瞬时表（shift_runs / balance_state / flags / eip_replacements / events）恢复时清空，
  避免带入旧宿主机残留锁，下一轮巡检自动对齐真实状态；
- 费用分析缓存（bill_daily / cost_days / cost_accounts）只带近 35 天，恢复时整体替换；
  DNS 记录账本连同云端 ID 与来源一并备份，恢复后删除/展示行为与备份前一致。
"""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import Any

from . import aliyun, cost_audit, db, ddns, probe, repo, security, settings

# 这些键属于目标宿主机的登录/会话/内部状态，导出和恢复都跳过
_SKIP_SETTINGS = {
    "admin_username",
    "admin_password",
    "initialized",
    "session_epoch",
    "totp_enabled",
    "totp_secret",
    "totp_recovery_codes",
    "last_login_ip",
}


def _collect_payload() -> dict[str, Any]:
    # 显式解密敏感配置：master.key 不匹配或密文损坏时必须明确报错，绝不能静默导出空密钥
    raw_rows = db.query("SELECT key, value FROM settings")
    all_settings: dict[str, str] = {}
    for row in raw_rows:
        k = str(row["key"])
        v = str(row["value"] or "")
        if k in _SKIP_SETTINGS:
            continue
        if k in repo.SENSITIVE_SETTINGS and v:
            try:
                v = security.decrypt(v)
            except Exception as exc:
                raise ValueError(
                    f"配置项「{k}」无法解密，请检查主密钥文件 master.key"
                ) from exc
        all_settings[k] = v
    export_settings = all_settings

    servers: list[dict[str, Any]] = []
    for row in db.query("SELECT * FROM servers ORDER BY sort_order ASC, id ASC"):
        item = dict(row)
        secret_plain = ""
        if item.get("access_key_secret"):
            try:
                secret_plain = security.decrypt(str(item["access_key_secret"]))
            except Exception as exc:
                raise ValueError(
                    f"实例「{item.get('label') or item['id']}」的 AccessKey Secret 无法解密，请检查主密钥文件 master.key"
                ) from exc
        servers.append(
            {
                "id": int(item["id"]),
                "label": str(item.get("label") or ""),
                "access_key_id": str(item.get("access_key_id") or ""),
                "access_key_secret": secret_plain,
                "region_id": str(item.get("region_id") or ""),
                "site": str(item.get("site") or "china"),
                "instance_id": str(item.get("instance_id") or ""),
                "quota_gb": float(item.get("quota_gb") or 200),
                "threshold_gb": float(item.get("threshold_gb") or 188),
                "remark": str(item.get("remark") or ""),
                "sort_order": int(item.get("sort_order") or 0),
                "stop_mode": str(item.get("stop_mode") or "StopCharging"),
                "net_mode": str(item.get("net_mode") or "eip"),
                "probe_token_hash": str(item.get("probe_token_hash") or ""),
                "probe_token": str(item.get("probe_token") or ""),
                "probe_last_at": int(item.get("probe_last_at") or 0),
                "traffic_used": item.get("traffic_used"),
                "traffic_api_gb": item.get("traffic_api_gb"),
                "traffic_probe_gb": item.get("traffic_probe_gb"),
                "traffic_checked_at": int(item.get("traffic_checked_at") or 0),
                "monthly_cost": item.get("monthly_cost"),
                "balance_amount": item.get("balance_amount"),
                "billing_currency": str(item.get("billing_currency") or ""),
                "billing_cycle": str(item.get("billing_cycle") or ""),
                "billing_updated_at": int(item.get("billing_updated_at") or 0),
                "cpu_cores": int(item.get("cpu_cores") or 0),
                "memory_mb": int(item.get("memory_mb") or 0),
                "disk_gb": int(item.get("disk_gb") or 0),
                "bandwidth_mbps": int(item.get("bandwidth_mbps") or 0),
                "bandwidth_type": str(item.get("bandwidth_type") or ""),
                "bandwidth_package_id": str(item.get("bandwidth_package_id") or ""),
                "charge_type": str(item.get("charge_type") or ""),
            }
        )

    keepalives = [
        {
            "id": int(r["id"]),
            "server_id": int(r["server_id"]),
            "enabled": int(r["enabled"] or 0),
            "start_time": str(r["start_time"] or ""),
            "end_time": str(r["end_time"] or ""),
            "start_day": int(r["start_day"] or 0),
            "end_day": int(r["end_day"] or 0),
            "created_at": int(r["created_at"] or 0),
        }
        for r in db.query("SELECT * FROM keepalives ORDER BY id ASC")
    ]

    shift_groups = [
        {
            "id": int(r["id"]),
            "name": str(r["name"] or ""),
            "enabled": int(r["enabled"] or 0),
            "failover_enabled": int(r["failover_enabled"] or 0),
            "ddns_record": str(r["ddns_record"] or ""),
            "anchor_at": int(r["anchor_at"] or 0),
            "created_at": int(r["created_at"] or 0),
            "cycle": str(r["cycle"] or "day"),
            "switch_time": str(r["switch_time"] or "00:00"),
            "window_start": str(r["window_start"] or "00:00"),
            "window_end": str(r["window_end"] or "00:00"),
        }
        for r in db.query("SELECT * FROM shift_groups ORDER BY id ASC")
    ]

    shift_members = [
        {
            "group_id": int(r["group_id"]),
            "server_id": int(r["server_id"]),
            "position": int(r["position"] or 0),
            "hours": float(r["hours"] or 12),
            "enabled": int(r["enabled"] or 0),
            "slot_name": str(r["slot_name"] or ""),
            "start_time": str(r["start_time"] or ""),
            "end_time": str(r["end_time"] or ""),
            "days": int(r["days"] or 0),
            "start_day": int(r["start_day"] or 0),
            "end_day": int(r["end_day"] or 0),
        }
        for r in db.query("SELECT * FROM shift_members ORDER BY group_id ASC, position ASC")
    ]

    balance_groups = [
        {
            "id": int(r["id"]),
            "name": str(r["name"] or ""),
            "enabled": int(r["enabled"] or 0),
            "failover_enabled": int(r["failover_enabled"] or 0),
            "interval_minutes": int(r["interval_minutes"] or 60),
            "diff_gb": float(r["diff_gb"] or 10),
            "min_duty_minutes": int(r["min_duty_minutes"] or 30),
            "created_at": int(r["created_at"] or 0),
        }
        for r in db.query("SELECT * FROM balance_groups ORDER BY id ASC")
    ]

    balance_members = [
        {
            "group_id": int(r["group_id"]),
            "server_id": int(r["server_id"]),
            "position": int(r["position"] or 0),
            "off_action": str(r["off_action"] or "keep"),
            "enabled": int(r["enabled"] or 0),
        }
        for r in db.query("SELECT * FROM balance_members ORDER BY group_id ASC, position ASC")
    ]

    dns_records = [
        {
            "record": str(r["record"] or ""),
            "provider": str(r["provider"] or ""),
            "target_kind": str(r["target_kind"] or ""),
            "target_id": int(r["target_id"] or 0),
            "sort_order": int(r["sort_order"] or 0),
            "zone_id": str(r["zone_id"] or ""),
            "cloud_record_id": str(r["cloud_record_id"] or ""),
            "source": str(r["source"] or "manual"),
            "created_at": int(r["created_at"] or 0),
            "last_ip": str(r["last_ip"] or ""),
            "last_status": str(r["last_status"] or ""),
            "last_at": int(r["last_at"] or 0),
            "last_detail": str(r["last_detail"] or ""),
        }
        for r in db.query("SELECT * FROM dns_records ORDER BY sort_order ASC, record ASC")
    ]

    # 费用分析缓存：近 35 天账单（按配置时区对齐，覆盖 30 天单价窗口 + 当月账期）
    from . import shift as _shift

    tz_name = str(export_settings.get("timezone") or "Asia/Shanghai")
    today_local = dt.datetime.now(_shift._timezone(tz_name)).date()  # noqa: SLF001
    bill_cutoff = (today_local - dt.timedelta(days=35)).isoformat()
    bill_daily = [
        {
            "account_key": str(r["account_key"] or ""),
            "billing_date": str(r["billing_date"] or ""),
            "instance_id": str(r["instance_id"] or ""),
            "billing_item": str(r["billing_item"] or ""),
            "billing_item_code": str(r["billing_item_code"] or ""),
            "product_code": str(r["product_code"] or ""),
            "product_name": str(r["product_name"] or ""),
            "item_name": str(r["item_name"] or ""),
            "service_seconds": float(r["service_seconds"] or 0),
            "usage": float(r["usage"] or 0),
            "usage_unit": str(r["usage_unit"] or ""),
            "pretax_amount": float(r["pretax_amount"] or 0),
            "pretax_gross_amount": float(r["pretax_gross_amount"] or 0),
            "currency": str(r["currency"] or ""),
            "subscription_type": str(r["subscription_type"] or ""),
            "fetched_at": int(r["fetched_at"] or 0),
        }
        for r in db.query(
            "SELECT * FROM bill_daily WHERE billing_date >= ? "
            "ORDER BY account_key ASC, billing_date ASC, instance_id ASC, billing_item ASC, item_name ASC",
            (bill_cutoff,),
        )
    ]
    cost_days = [
        {
            "account_key": str(r["account_key"] or ""),
            "day": str(r["day"] or ""),
            "fetched_at": int(r["fetched_at"] or 0),
        }
        for r in db.query(
            "SELECT * FROM cost_days WHERE day >= ? ORDER BY account_key ASC, day ASC",
            (bill_cutoff,),
        )
    ]
    cost_accounts = [
        {
            "account_key": str(r["account_key"] or ""),
            "site": str(r["site"] or ""),
            "currency": str(r["currency"] or ""),
            "fetched_at": int(r["fetched_at"] or 0),
            "last_day": str(r["last_day"] or ""),
            "error": str(r["error"] or ""),
            "error_at": int(r["error_at"] or 0),
            "owner_id": str(r["owner_id"] or ""),
            "overview_mtd": r["overview_mtd"],
            "overview_cycle": str(r["overview_cycle"] or ""),
            "analysis_overview_mtd": r["analysis_overview_mtd"],
            "analysis_cycle": str(r["analysis_cycle"] or ""),
        }
        for r in db.query("SELECT * FROM cost_accounts ORDER BY account_key ASC")
    ]

    # 反向探针：只备份每台实例的开关、自动处置策略与探针能力标记，不带瞬时告警/延迟态
    net_probe_state = [
        {
            "server_id": int(r["server_id"]),
            "enabled": int(r["enabled"] or 0),
            "auto_heal": int(r["auto_heal"] if r["auto_heal"] is not None else 1),
            "script_cap": int(r["script_cap"] or 0),
        }
        for r in db.query("SELECT * FROM net_probe_state ORDER BY server_id ASC")
    ]

    cutoff_30d = int(time.time()) - 30 * 86400
    traffic_samples = [
        {
            "server_id": int(r["server_id"]),
            "ts": int(r["ts"] or 0),
            "used": float(r["used"] or 0),
            "status": str(r["status"] or ""),
            "source": str(r["source"] or "api"),
        }
        for r in db.query(
            "SELECT server_id, ts, used, status, source FROM traffic_samples "
            "WHERE ts >= ? ORDER BY ts DESC LIMIT 5000",
            (cutoff_30d,),
        )
    ]

    return {
        "schema_version": 3,
        "app_version": settings.VERSION,
        "exported_at": int(time.time()),
        "settings": export_settings,
        "servers": servers,
        "keepalives": keepalives,
        "shift_groups": shift_groups,
        "shift_members": shift_members,
        "balance_groups": balance_groups,
        "balance_members": balance_members,
        "dns_records": dns_records,
        "traffic_samples": traffic_samples,
        "bill_daily": bill_daily,
        "cost_days": cost_days,
        "cost_accounts": cost_accounts,
        "net_probe_state": net_probe_state,
    }


def _summarize(payload: dict[str, Any], envelope: dict[str, Any]) -> dict[str, Any]:
    np_rows = payload.get("net_probe_state") or []
    return {
        "app_version": str(payload.get("app_version") or envelope.get("app_version") or ""),
        "exported_at": int(payload.get("exported_at") or envelope.get("created_at") or 0),
        "counts": {
            "servers": len(payload.get("servers") or []),
            "keepalives": len(payload.get("keepalives") or []),
            "shift_groups": len(payload.get("shift_groups") or []),
            "balance_groups": len(payload.get("balance_groups") or []),
            "dns_records": len(payload.get("dns_records") or []),
            "net_probe": sum(1 for r in np_rows if int(r.get("enabled") or 0)),
            "bill_daily": len(payload.get("bill_daily") or []),
            "cost_days": len(payload.get("cost_days") or []),
            "cost_accounts": len(payload.get("cost_accounts") or []),
            "settings": len(payload.get("settings") or {}),
        },
    }


def _parse_envelope(content: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    text = str(content or "").strip()
    if not text:
        raise ValueError("请选择备份文件")
    try:
        parsed = json.loads(text)
    except Exception as exc:
        raise ValueError("备份文件不是合法的 JSON 格式") from exc
    if not isinstance(parsed, dict):
        raise ValueError("备份文件格式无效")
    return parsed


def export_encrypted(passphrase: str) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = _collect_payload()
    envelope = security.encrypt_backup_blob(payload, passphrase)
    return envelope, _summarize(payload, envelope)


def preview_encrypted(content: str | dict[str, Any], passphrase: str) -> dict[str, Any]:
    envelope = _parse_envelope(content)
    payload = security.decrypt_backup_blob(envelope, passphrase)
    return _summarize(payload, envelope)


def restore_encrypted(content: str | dict[str, Any], passphrase: str) -> dict[str, Any]:
    envelope = _parse_envelope(content)
    payload = security.decrypt_backup_blob(envelope, passphrase)

    servers = payload.get("servers") or []
    keepalives = payload.get("keepalives") or []
    shift_groups = payload.get("shift_groups") or []
    shift_members = payload.get("shift_members") or []
    balance_groups = payload.get("balance_groups") or []
    balance_members = payload.get("balance_members") or []
    dns_records = payload.get("dns_records") or []
    traffic_samples = payload.get("traffic_samples") or []
    # 旧版备份没有费用缓存：保留目标机现有缓存，不替换
    has_cost_cache = any(k in payload for k in ("bill_daily", "cost_days", "cost_accounts"))
    bill_daily = payload.get("bill_daily") or []
    cost_days = payload.get("cost_days") or []
    cost_accounts = payload.get("cost_accounts") or []
    net_probe_state = payload.get("net_probe_state") or []
    in_settings = payload.get("settings") or {}
    if not isinstance(in_settings, dict):
        raise ValueError("备份中的设置项格式异常")

    now = int(time.time())
    conn = db.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 清理业务配置表与运行态瞬时表（含 events 与 mock_eip_resources，避免残留旧主机 running 事件误匹配同 ID 实例）
        wipe_tables = [
            "shift_members",
            "shift_groups",
            "shift_runs",
            "balance_members",
            "balance_groups",
            "balance_state",
            "keepalives",
            "dns_records",
            "net_probe_state",
            "servers",
            "flags",
            "events",
            "eip_replacements",
            "mock_eip_resources",
            "traffic_samples",
        ]
        # 新版备份（含费用缓存字段，即使为空）清空旧缓存再写入；旧版备份不含这些字段时保留目标机现有缓存
        if has_cost_cache:
            wipe_tables.extend(("bill_daily", "cost_days", "cost_accounts"))
        for table in wipe_tables:
            conn.execute(f"DELETE FROM {table}")

        # 恢复 settings（先清掉目标机除登录/2FA 外的旧配置，再写入备份值并补齐新版本默认项，
        # 避免目标机残留配置污染恢复结果，同时保护当前管理员登录会话与 2FA）
        skip_placeholders = ",".join("?" for _ in _SKIP_SETTINGS)
        conn.execute(
            f"DELETE FROM settings WHERE key NOT IN ({skip_placeholders})",
            tuple(_SKIP_SETTINGS),
        )
        for key, raw_val in in_settings.items():
            k = str(key or "").strip()
            if not k or k in _SKIP_SETTINGS:
                continue
            v = "" if raw_val is None else str(raw_val)
            # 域名配置统一规范为小写去尾点，与下方 dns_records 表主键保持一致，防止恢复后 sync_registry 误删绑定
            if k == "ddns_records" and v.strip():
                try:
                    parsed = json.loads(v)
                except json.JSONDecodeError:
                    parsed = v.splitlines()
                if isinstance(parsed, list):
                    normed: list[str] = []
                    seen_rec: set[str] = set()
                    for rec_item in parsed:
                        rec_name = str(rec_item or "").strip().lower().rstrip(".")
                        if rec_name and rec_name not in seen_rec:
                            seen_rec.add(rec_name)
                            normed.append(rec_name)
                    v = json.dumps(normed, ensure_ascii=False)
            elif k == "ddns_record":
                v = v.strip().lower().rstrip(".")
            stored = security.encrypt(v) if k in repo.SENSITIVE_SETTINGS else v
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, stored),
            )
        for def_k, def_v in db.DEFAULTS.items():
            if def_k in _SKIP_SETTINGS:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                (def_k, def_v),
            )

        # 恢复 servers（保留原 ID，保证外键关系完整；用目标主密钥重新加密 AK Secret）
        for item in servers:
            sk_plain = str(item.get("access_key_secret") or "")
            sk_enc = security.encrypt(sk_plain) if sk_plain else ""
            conn.execute(
                "INSERT INTO servers("
                "  id, label, access_key_id, access_key_secret, region_id, site, "
                "  instance_id, quota_gb, threshold_gb, remark, sort_order, stop_mode, "
                "  net_mode, probe_token_hash, probe_token, probe_last_at, "
                "  traffic_used, traffic_api_gb, traffic_probe_gb, traffic_checked_at, "
                "  monthly_cost, balance_amount, billing_currency, billing_cycle, billing_updated_at, "
                "  cpu_cores, memory_mb, disk_gb, bandwidth_mbps, bandwidth_type, bandwidth_package_id, "
                "  charge_type, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["id"]),
                    str(item.get("label") or ""),
                    str(item.get("access_key_id") or ""),
                    sk_enc,
                    str(item.get("region_id") or ""),
                    repo.normalize_site(item.get("site")),
                    str(item.get("instance_id") or ""),
                    float(item.get("quota_gb") or 200),
                    float(item.get("threshold_gb") or 188),
                    str(item.get("remark") or ""),
                    int(item.get("sort_order") or 0),
                    str(item.get("stop_mode") or "StopCharging"),
                    str(item.get("net_mode") or "eip"),
                    str(item.get("probe_token_hash") or ""),
                    str(item.get("probe_token") or ""),
                    int(item.get("probe_last_at") or 0),
                    item.get("traffic_used"),
                    item.get("traffic_api_gb"),
                    item.get("traffic_probe_gb"),
                    int(item.get("traffic_checked_at") or 0),
                    item.get("monthly_cost"),
                    item.get("balance_amount"),
                    str(item.get("billing_currency") or ""),
                    str(item.get("billing_cycle") or ""),
                    int(item.get("billing_updated_at") or 0),
                    int(item.get("cpu_cores") or 0),
                    int(item.get("memory_mb") or 0),
                    int(item.get("disk_gb") or 0),
                    int(item.get("bandwidth_mbps") or 0),
                    str(item.get("bandwidth_type") or ""),
                    str(item.get("bandwidth_package_id") or ""),
                    str(item.get("charge_type") or ""),
                    now,
                ),
            )

        for item in keepalives:
            conn.execute(
                "INSERT INTO keepalives("
                "  id, server_id, enabled, start_time, end_time, start_day, end_day, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["id"]),
                    int(item["server_id"]),
                    int(item.get("enabled") or 0),
                    str(item.get("start_time") or ""),
                    str(item.get("end_time") or ""),
                    int(item.get("start_day") or 0),
                    int(item.get("end_day") or 0),
                    int(item.get("created_at") or now),
                ),
            )

        for item in shift_groups:
            conn.execute(
                "INSERT INTO shift_groups("
                "  id, name, enabled, failover_enabled, ddns_record, anchor_at, "
                "  created_at, cycle, switch_time, window_start, window_end"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["id"]),
                    str(item.get("name") or ""),
                    int(item.get("enabled") or 0),
                    int(item.get("failover_enabled") or 0),
                    str(item.get("ddns_record") or ""),
                    int(item.get("anchor_at") or 0),
                    int(item.get("created_at") or now),
                    str(item.get("cycle") or "day"),
                    str(item.get("switch_time") or "00:00"),
                    str(item.get("window_start") or "00:00"),
                    str(item.get("window_end") or "00:00"),
                ),
            )

        for item in shift_members:
            conn.execute(
                "INSERT INTO shift_members("
                "  group_id, server_id, position, hours, enabled, slot_name, start_time, end_time, days, start_day, end_day"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["group_id"]),
                    int(item["server_id"]),
                    int(item.get("position") or 0),
                    float(item.get("hours") or 12),
                    int(item.get("enabled") or 0),
                    str(item.get("slot_name") or ""),
                    str(item.get("start_time") or ""),
                    str(item.get("end_time") or ""),
                    int(item.get("days") or 0),
                    int(item.get("start_day") or 0),
                    int(item.get("end_day") or 0),
                ),
            )

        for item in balance_groups:
            conn.execute(
                "INSERT INTO balance_groups("
                "  id, name, enabled, failover_enabled, interval_minutes, diff_gb, min_duty_minutes, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(item["id"]),
                    str(item.get("name") or ""),
                    int(item.get("enabled") or 0),
                    int(item.get("failover_enabled") or 0),
                    int(item.get("interval_minutes") or 60),
                    float(item.get("diff_gb") or 10),
                    int(item.get("min_duty_minutes") or 30),
                    int(item.get("created_at") or now),
                ),
            )

        for item in balance_members:
            conn.execute(
                "INSERT INTO balance_members("
                "  group_id, server_id, position, off_action, enabled"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    int(item["group_id"]),
                    int(item["server_id"]),
                    int(item.get("position") or 0),
                    str(item.get("off_action") or "keep"),
                    int(item.get("enabled") or 0),
                ),
            )

        for item in dns_records:
            rec = str(item.get("record") or "").strip().lower().rstrip(".")
            if not rec:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO dns_records("
                "  record, provider, target_kind, target_id, last_ip, last_status, last_at, "
                "  updated_at, sort_order, zone_id, cloud_record_id, source, created_at, last_detail"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rec,
                    str(item.get("provider") or ""),
                    str(item.get("target_kind") or ""),
                    int(item.get("target_id") or 0),
                    str(item.get("last_ip") or ""),
                    str(item.get("last_status") or ""),
                    int(item.get("last_at") or 0),
                    now,
                    int(item.get("sort_order") or 0),
                    str(item.get("zone_id") or ""),
                    str(item.get("cloud_record_id") or ""),
                    str(item.get("source") or "manual"),
                    int(item.get("created_at") or 0),
                    str(item.get("last_detail") or ""),
                ),
            )

        for item in traffic_samples:
            conn.execute(
                "INSERT INTO traffic_samples(server_id, ts, used, status, source) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    int(item["server_id"]),
                    int(item.get("ts") or 0),
                    float(item.get("used") or 0),
                    str(item.get("status") or ""),
                    str(item.get("source") or "api"),
                ),
            )

        for item in bill_daily:
            conn.execute(
                "INSERT OR REPLACE INTO bill_daily("
                "  account_key, billing_date, instance_id, billing_item, billing_item_code, "
                "  product_code, product_name, item_name, "
                "  service_seconds, usage, usage_unit, pretax_amount, pretax_gross_amount, "
                "  currency, subscription_type, fetched_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(item.get("account_key") or ""),
                    str(item.get("billing_date") or ""),
                    str(item.get("instance_id") or ""),
                    str(item.get("billing_item") or ""),
                    str(item.get("billing_item_code") or ""),
                    str(item.get("product_code") or ""),
                    str(item.get("product_name") or ""),
                    str(item.get("item_name") or ""),
                    float(item.get("service_seconds") or 0),
                    float(item.get("usage") or 0),
                    str(item.get("usage_unit") or ""),
                    float(item.get("pretax_amount") or 0),
                    float(item.get("pretax_gross_amount") or 0),
                    str(item.get("currency") or ""),
                    str(item.get("subscription_type") or ""),
                    int(item.get("fetched_at") or 0),
                ),
            )

        for item in cost_days:
            conn.execute(
                "INSERT OR REPLACE INTO cost_days(account_key, day, fetched_at) VALUES (?, ?, ?)",
                (
                    str(item.get("account_key") or ""),
                    str(item.get("day") or ""),
                    int(item.get("fetched_at") or 0),
                ),
            )

        for item in cost_accounts:
            conn.execute(
                "INSERT OR REPLACE INTO cost_accounts("
                "  account_key, site, currency, fetched_at, last_day, error, error_at, owner_id, "
                "  overview_mtd, overview_cycle, analysis_overview_mtd, analysis_cycle"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(item.get("account_key") or ""),
                    str(item.get("site") or ""),
                    str(item.get("currency") or ""),
                    int(item.get("fetched_at") or 0),
                    str(item.get("last_day") or ""),
                    str(item.get("error") or ""),
                    int(item.get("error_at") or 0),
                    str(item.get("owner_id") or ""),
                    item.get("overview_mtd"),
                    str(item.get("overview_cycle") or ""),
                    item.get("analysis_overview_mtd"),
                    str(item.get("analysis_cycle") or ""),
                ),
            )

        for item in net_probe_state:
            conn.execute(
                "INSERT OR REPLACE INTO net_probe_state("
                "  server_id, enabled, auto_heal, script_cap, updated_at"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    int(item["server_id"]),
                    int(item.get("enabled") or 0),
                    int(item.get("auto_heal") if item.get("auto_heal") is not None else 1),
                    int(item.get("script_cap") or 0),
                    now,
                ),
            )

        # 兼容旧版备份：恢复后补跑班次时刻/按月起止日迁移，并确保 settings.ddns_records 覆盖所有已恢复域名
        db._migrate_day_slots(conn)  # noqa: SLF001
        db._migrate_month_days(conn)  # noqa: SLF001
        if dns_records:
            restored_names = [
                str(r.get("record") or "").strip().lower()
                for r in dns_records
                if str(r.get("record") or "").strip()
            ]
            if restored_names:
                cur_row = conn.execute("SELECT value FROM settings WHERE key='ddns_records'").fetchone()
                cur_raw = str(cur_row["value"] if cur_row else "")
                existing = [x.strip().lower() for x in cur_raw.replace("\r", "\n").replace(",", "\n").splitlines() if x.strip()]
                merged_names = list(dict.fromkeys(existing + restored_names))
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES('ddns_records', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    ("\n".join(merged_names),),
                )
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES('ddns_record', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (merged_names[0],),
                )

        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 清掉进程内全部运行态缓存（含 EIP 预览、换班加速窗口、时区、日报日期等），避免恢复后读到旧宿主机内存态
    from . import eip, regions, scheduler, shift

    aliyun.clear_caches()
    probe.clear_caches()
    ddns.clear_zone_cache()
    cost_audit.clear_cache()
    eip.clear_caches()
    regions.clear_caches()
    shift.engine.clear_caches()
    scheduler.clear_caches()

    return _summarize(payload, envelope)
