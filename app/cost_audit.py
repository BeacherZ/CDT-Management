"""费用分析子模块：云端隐形扣费体检与安全清理。

设计要点：
1. 按归并后的阿里云账号（同站点同 OwnerID 去重）并发扫描，只在用户点击「开始隐形扣费体检」时触发，不放进定时轮询；
2. 扫描地域 = 该账号在面板中登记的实例地域 ∪ 本地 bill_daily 账单中解析出的地域，兼顾速度与跨地域无死角；
3. 检查 5 类隐形扣费项：
   - idle_eip        未绑定闲置 EIP（自动识别并保护换 IP 预留回退的 old_kept EIP）
   - unattached_disk 未挂载独立云盘（Status=Available）
   - orphan_snapshot 非镜像孤儿快照（排除被自定义镜像引用的快照）
   - keep_charging   处于 KeepCharging（普通停机仍扣费）的按量 ECS 实例
   - billed_orphan   本地账单中本月实际扣费但未纳管且未归入前 4 类的兜底项（零额外权限）
4. 月损金额优先用本地 bill_daily 的真实日均消费 × 当月天数反推（cost_source='bill'），无账单时给参考估算（cost_source='estimate'）；
5. 清理动作严格单条执行：删除云盘与快照必须核对 confirm_id == resource_id，防误删不可逆数据。
"""

from __future__ import annotations

import calendar
from collections import defaultdict
import datetime as dt
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from . import aliyun, billing, cost, db, messages, repo, settings

log = logging.getLogger("cdt-management.cost_audit")

_REGION_ID_RE = re.compile(
    r"\b((?:cn|ap|us|eu|me|na)-(?:[a-z]+)-(?:\d+)|cn-(?:hongkong|qingdao|beijing|zhangjiakou|huhehaote|wulanchabu|hangzhou|shanghai|nanjing|fuzhou|shenzhen|heyuan|guangzhou|chengdu))\b",
    re.IGNORECASE,
)

# 无账单历史时的保守参考单价（月估，仅作提醒，界面标明「参考估算」）
_REF_EIP_MONTHLY = {"USD": 2.88, "CNY": 14.40}  # ~$0.004/h 或 ¥0.02/h × 720h
_REF_DISK_PER_GIB_MONTHLY = {"USD": 0.0485, "CNY": 0.35}
_REF_SNAPSHOT_PER_GIB_MONTHLY = {"USD": 0.02, "CNY": 0.12}

_audit_lock = threading.Lock()
_scan_lock = threading.Lock()
_action_locks_guard = threading.Lock()
_action_locks: dict[str, threading.Lock] = {}
_audit_epoch = 0
_cleaned_during_scan: set[tuple[str, str, str]] = set()
_last_audit: dict[str, Any] | None = None


def _resource_lock(key: str) -> threading.Lock:
    with _action_locks_guard:
        lock = _action_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _action_locks[key] = lock
        return lock


def _parse_iso_days_ago(ts_text: str) -> int | None:
    text = str(ts_text or "").strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        delta = dt.datetime.now(dt.timezone.utc) - parsed
        return max(0, delta.days)
    except Exception:
        return None


def _protected_eip_ids() -> set[str]:
    """正在执行换 IP 或「当前最新一条仍保留旧 IP 待回退」的 AllocationId 集合，禁止误释放。"""
    protected: set[str] = set()
    # 1) 任何未完结的换 IP 任务涉及的 old_id / new_id 均受保护
    for row in db.query("SELECT data FROM eip_replacements WHERE stage <> 'finished'"):
        try:
            data = json.loads(row["data"] or "{}")
        except Exception:
            continue
        for k in ("old_id", "new_id"):
            val = str(data.get(k) or "").strip()
            if val:
                protected.add(val)
    # 2) 仅检查每台实例最新一条换 IP 记录是否仍保留旧 IP（历史已回退/已释放记录不再永久锁死）
    for row in db.query(
        "SELECT r.data FROM eip_replacements r "
        "JOIN (SELECT server_id, MAX(event_id) AS max_eid FROM eip_replacements GROUP BY server_id) m "
        "ON r.server_id = m.server_id AND r.event_id = m.max_eid"
    ):
        try:
            data = json.loads(row["data"] or "{}")
        except Exception:
            continue
        if data.get("old_kept"):
            val = str(data.get("old_id") or "").strip()
            if val:
                protected.add(val)
    return protected


def _released_resource_ids(protected: set[str]) -> set[str]:
    """已被面板换 IP / 回退 / 释放旧 IP 或费用排雷明确释放掉的资源 ID，防止当日最后一笔 1 小时尾单被误报。"""
    active_ips = {
        str(r["public_ip"] or "").strip()
        for r in db.query("SELECT public_ip FROM servers WHERE public_ip <> ''")
    }
    released: set[str] = set()
    for row in db.query("SELECT data FROM eip_replacements WHERE stage = 'finished'"):
        try:
            data = json.loads(row["data"] or "{}")
        except Exception:
            continue
        old_id = str(data.get("old_id") or "").strip()
        new_id = str(data.get("new_id") or "").strip()
        old_ip = str(data.get("old_ip") or "").strip()
        new_ip = str(data.get("new_ip") or "").strip()
        if old_id and old_id not in protected and not data.get("old_kept") and old_ip not in active_ips:
            released.add(old_id)
        if new_id and new_id not in protected and new_ip not in active_ips:
            released.add(new_id)
    prefix = "cost_audit_released:"
    for row in db.query("SELECT key FROM flags WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)):
        rid = str(row["key"])[len(prefix):].strip()
        if rid and rid not in protected:
            released.add(rid)
    return released


def _extract_bill_regions(rows: list[dict[str, Any]]) -> set[str]:
    regions: set[str] = set()
    for row in rows:
        iid = str(row.get("instance_id") or "")
        if not iid:
            continue
        for match in _REGION_ID_RE.findall(iid):
            regions.add(match.lower())
    return regions


def _is_snapshot_row(row: dict[str, Any]) -> bool:
    pcode = str(row.get("product_code") or "").strip().lower()
    pname = str(row.get("product_name") or "").strip().lower()
    item = str(row.get("billing_item") or row.get("item_name") or "").strip().lower()
    return pcode == "snapshot" or "snapshot" in pname or "快照" in pname or "快照" in item


def _bill_daily_avg_by_resource(
    rows: list[dict[str, Any]], cycle: str, *, today_s: str = ""
) -> tuple[dict[str, float], dict[str, float]]:
    """返回 (resource_id -> 本月真实已出 MTD, resource_id -> 最近有费日均).

    快照账单行单独同时按 `snapshot:<region>` 汇总，避免与同地域 CDT / OSS 账单互相污染；
    跳过一次性包年/退款调账行与当日未出全部分行，避免虚高估算月损。
    """
    mtd: dict[str, float] = {}
    per_day: dict[str, dict[str, float]] = {}
    for row in rows:
        iid = str(row.get("instance_id") or "").strip()
        pcode = str(row.get("product_code") or "").strip().lower()
        key_id = iid or (f"{pcode}-account" if pcode else "")
        if not key_id:
            continue
        pay = float(row.get("pretax_amount") or 0.0)
        day = str(row.get("billing_date") or "")
        keys = [key_id]
        if iid and _is_snapshot_row(row):
            keys.append(f"snapshot:{iid.lower()}")
        non_recurring = cost.is_non_recurring_row(row)
        is_partial_today = bool(today_s and day == today_s and float(row.get("service_seconds") or 0.0) < 86340.0)
        for k in keys:
            if day.startswith(cycle):
                mtd[k] = mtd.get(k, 0.0) + pay
            if day and not non_recurring and not is_partial_today:
                per_day.setdefault(k, {})
                per_day[k][day] = per_day[k].get(day, 0.0) + pay
    avg: dict[str, float] = {}
    for key_id, dmap in per_day.items():
        recent_days = sorted(dmap)[-7:]
        if recent_days:
            avg[key_id] = max(0.0, sum(dmap[d] for d in recent_days) / len(recent_days))
    return mtd, avg


def _account_buckets() -> list[dict[str, Any]]:
    """按 (站点, OwnerID) 归并配置了凭据的账号，与 cost.py 同口径。"""
    servers = repo.list_servers()
    states = {str(r["account_key"]): dict(r) for r in db.query("SELECT * FROM cost_accounts")}
    buckets: dict[str, dict[str, Any]] = {}
    for server in servers:
        if not server.get("secret_configured"):
            continue
        key = cost.account_key(server)
        ident = cost._account_identity(key, states.get(key))
        bucket = buckets.setdefault(
            ident,
            {"ident": ident, "keys": [], "servers": [], "states": []},
        )
        if key not in bucket["keys"]:
            bucket["keys"].append(key)
        bucket["servers"].append(server)
        if states.get(key) and states[key] not in bucket["states"]:
            bucket["states"].append(states[key])

    out: list[dict[str, Any]] = []
    for bucket in buckets.values():
        state = max(
            bucket["states"],
            key=lambda st: (int(st.get("fetched_at") or 0), str(st.get("account_key") or "")),
            default=None,
        )
        canonical = str((state or {}).get("account_key") or sorted(bucket["keys"])[0])
        first = bucket["servers"][0]
        site = str((state or {}).get("site") or repo.normalize_site(first.get("site")))
        currency = str((state or {}).get("currency") or ("USD" if site == "international" else "CNY"))
        labels = [str(s.get("label") or "").strip() for s in bucket["servers"] if s.get("label")]
        ak_tail = str(first.get("access_key_id") or "")[-4:] or "----"
        if len(labels) == 1:
            acct_label = labels[0]
        elif labels:
            acct_label = f"{labels[0]} 等 {len(labels)} 台"
        else:
            acct_label = f"AK…{ak_tail}"
        out.append(
            {
                "account_key": canonical,
                "keys": sorted(bucket["keys"]),
                "server_id": int(first["id"]),
                "account_label": acct_label,
                "ak_tail": ak_tail,
                "site": site,
                "currency": currency,
                "servers": bucket["servers"],
            }
        )
    return out


def _scan_region(
    account_cred: dict[str, Any],
    bucket: dict[str, Any],
    region: str,
    *,
    month_days: int,
    protected_eips: set[str],
    monitored_by_iid: dict[str, dict[str, Any]],
    bill_mtd: dict[str, float],
    bill_avg: dict[str, float],
) -> tuple[list[dict[str, Any]], list[dict[str, str]], set[str], set[str]]:
    """扫描单个 (账号, 地域) 的 4 类实时资源。

    返回 (发现项列表, 告警列表, 合法在用资源 ID 集合, 已覆盖镜像快照地域集合)。
    """
    findings: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []
    known_active_ids: set[str] = set()
    known_image_snap_regions: set[str] = set()
    currency = bucket["currency"]
    site = bucket["site"]
    acct_key = bucket["account_key"]
    acct_label = bucket["account_label"]

    def _is_perm_error(exc: Exception) -> bool:
        if getattr(exc, "kind", "") == "auth":
            return True
        if isinstance(exc, aliyun.EIPRequestError) and not exc.uncertain:
            text = str(exc)
            if "未获准执行" in text or "Forbidden" in text or "RAM" in text:
                return True
        low = str(exc).lower()
        return any(
            k in low
            for k in ("未获准执行", "forbidden", "nopermission", "unauthorized", "accessdenied", "权限不足")
        )

    def _call_retry(fn: Any, *args: Any) -> Any:
        # 排雷只读查询遇到偶发网络不可达 / 超时 / 限流自动退避重试（最多 3 次），
        # 真正权限不足（kind=auth / Forbidden.RAM）立刻失败不空转。
        attempts = 1 if settings.DRY_RUN else 3
        for idx in range(attempts):
            try:
                return fn(*args)
            except Exception as exc:  # noqa: BLE001
                if idx + 1 >= attempts or _is_perm_error(exc):
                    raise
                time.sleep(0.6 * (idx + 1))

    def _warn(label: str, perm: str, exc: Exception) -> None:
        is_perm = _is_perm_error(exc)
        warnings.append(
            {
                "account_key": acct_key,
                "account_label": acct_label,
                "region_id": region,
                "kind": "auth" if is_perm else "network",
                "scope": f"{label}（需 {perm}）" if (is_perm and perm) else label,
                "message": str(exc),
            }
        )

    # 1. 未绑定闲置 EIP
    try:
        eips = _call_retry(aliyun.list_region_available_eips, account_cred, region)
        for item in eips:
            if str(item.get("Status") or "") != "Available":
                continue
            alloc_id = str(item.get("AllocationId") or "").strip()
            if not alloc_id:
                continue
            ip = str(item.get("IpAddress") or "")
            charge = str(item.get("ChargeType") or "PostPaid")
            net_charge = str(item.get("InternetChargeType") or "")
            bw_pkg = str(item.get("BandwidthPackageId") or "").strip()
            days_idle = _parse_iso_days_ago(str(item.get("AllocationTime") or ""))
            is_protected = alloc_id in protected_eips

            real_daily = bill_avg.get(alloc_id)
            if real_daily is not None and real_daily > 1e-9:
                monthly = round(real_daily * month_days, 4)
                cost_source = "bill"
            elif charge == "PrePaid":
                monthly = 0.0
                cost_source = "none"
            else:
                monthly = _REF_EIP_MONTHLY.get(currency, 2.88)
                cost_source = "estimate"

            detail_parts = ["未绑定实例"]
            if days_idle is not None and days_idle > 0:
                detail_parts.append(f"创建已 {days_idle} 天")
            if bw_pkg:
                detail_parts.append(
                    f"仍在共享带宽包 {bw_pkg} 中，释放时将先自动移出共享带宽包"
                    if (not is_protected and charge != "PrePaid")
                    else f"仍在共享带宽包 {bw_pkg} 中，释放前需先移出"
                )
            elif charge == "PostPaid":
                detail_parts.append("存在持续公网 IP 保有费")
            if is_protected:
                detail_parts.append("属于面板「换 IP」保留的回退 IP，已保护禁止直接释放")

            findings.append(
                {
                    "id": f"{acct_key}:{region}:idle_eip:{alloc_id}",
                    "kind": "idle_eip",
                    "account_key": acct_key,
                    "account_label": acct_label,
                    "site": site,
                    "currency": currency,
                    "region_id": region,
                    "resource_id": alloc_id,
                    "title": f"{ip or alloc_id}（{'包年包月' if charge == 'PrePaid' else '按量'} EIP）",
                    "subtitle": alloc_id,
                    "detail": "，".join(detail_parts),
                    "monthly_loss": monthly,
                    "cost_source": cost_source,
                    "mtd": round(bill_mtd.get(alloc_id, 0.0), 4),
                    "action": "release_eip" if (charge != "PrePaid" and not is_protected) else "",
                    "action_label": "回退预留" if is_protected else ("包年包月" if charge == "PrePaid" else ("移出并释放" if bw_pkg else "安全释放 EIP")),
                    "protected": is_protected or charge == "PrePaid",
                    "require_confirm_id": False,
                    "meta": {"ip": ip, "net_charge": net_charge, "bw_pkg": bw_pkg},
                }
            )
    except Exception as exc:  # noqa: BLE001
        _warn("闲置 EIP", "AliyunEIPFullAccess", exc)

    # 2. 未挂载独立云盘（同时收集纳管实例已挂载云盘 ID，防止步骤 5 误报为未纳管孤儿）
    try:
        disks = _call_retry(aliyun.list_region_available_disks, account_cred, region)
        for disk in disks:
            disk_id = str(disk.get("DiskId") or "").strip()
            attached_iid = str(disk.get("InstanceId") or "").strip()
            if disk_id and attached_iid and attached_iid in monitored_by_iid:
                known_active_ids.add(disk_id)
            if str(disk.get("Status") or "") != "Available":
                continue
            if not disk_id or attached_iid:
                continue
            size = int(disk.get("Size") or 0)
            cat = str(disk.get("Category") or "cloud_disk")
            charge = str(disk.get("DiskChargeType") or "PostPaid")
            name = str(disk.get("DiskName") or "").strip()
            days_old = _parse_iso_days_ago(str(disk.get("CreationTime") or ""))

            real_daily = bill_avg.get(disk_id)
            if real_daily is not None and real_daily > 1e-9:
                monthly = round(real_daily * month_days, 4)
                cost_source = "bill"
            elif charge == "PrePaid":
                monthly = 0.0
                cost_source = "none"
            else:
                monthly = round(max(1, size) * _REF_DISK_PER_GIB_MONTHLY.get(currency, 0.0485), 4)
                cost_source = "estimate"

            detail_parts = ["Available 未挂载状态"]
            if days_old is not None and days_old > 0:
                detail_parts.append(f"创建已 {days_old} 天")
            detail_parts.append("独立按小时持续计费" if charge != "PrePaid" else "包年包月独立云盘")

            cat_label = {
                "cloud_essd": "ESSD",
                "cloud_auto": "ESSD AutoPL",
                "cloud_essd_entry": "ESSD Entry",
                "cloud_ssd": "SSD",
                "cloud_efficiency": "高效云盘",
            }.get(cat, cat)
            title = f"{size} GiB {cat_label} 独立云盘" + (f" · {name}" if name else "")
            findings.append(
                {
                    "id": f"{acct_key}:{region}:unattached_disk:{disk_id}",
                    "kind": "unattached_disk",
                    "account_key": acct_key,
                    "account_label": acct_label,
                    "site": site,
                    "currency": currency,
                    "region_id": region,
                    "resource_id": disk_id,
                    "title": title,
                    "subtitle": disk_id,
                    "detail": "，".join(detail_parts),
                    "monthly_loss": monthly,
                    "cost_source": cost_source,
                    "mtd": round(bill_mtd.get(disk_id, 0.0), 4),
                    "action": "delete_disk" if charge != "PrePaid" else "",
                    "action_label": "包年包月" if charge == "PrePaid" else "安全删除云盘",
                    "protected": charge == "PrePaid",
                    "require_confirm_id": True,
                    "meta": {"size": size, "category": cat},
                }
            )
    except Exception as exc:  # noqa: BLE001
        _warn("未挂载云盘", "AliyunECSFullAccess", exc)

    # 3. 非镜像孤儿快照（区分免费额度内 vs 实际产生扣费）
    try:
        snaps = _call_retry(aliyun.list_region_snapshots, account_cred, region)
        if snaps:
            image_snap_ids = _call_retry(aliyun.list_region_self_image_snapshots, account_cred, region)
            if image_snap_ids or any("image" in str(s.get("Usage") or "").lower() for s in snaps):
                known_image_snap_regions.add(region.lower())
            orphan_snaps = [
                s
                for s in snaps
                if str(s.get("Status") or "") == "accomplished"
                and "image" not in str(s.get("Usage") or "").lower()
                and str(s.get("SnapshotId") or "") not in image_snap_ids
            ]
            # 账单里快照通常按地域聚合（InstanceID == region），仅取 snapshot 产品行防止与 CDT/OSS 串账
            snap_key = f"snapshot:{region.lower()}"
            region_snap_avg = bill_avg.get(snap_key)
            region_snap_mtd = bill_mtd.get(snap_key, 0.0)
            total_orphan_gib = sum(max(1, int(s.get("SourceDiskSize") or 0)) for s in orphan_snaps) or 1
            for snap in orphan_snaps:
                snap_id = str(snap.get("SnapshotId") or "").strip()
                if not snap_id:
                    continue
                size = int(snap.get("SourceDiskSize") or 0)
                name = str(snap.get("SnapshotName") or "").strip()
                days_old = _parse_iso_days_ago(str(snap.get("CreationTime") or ""))
                share = max(1, size) / total_orphan_gib

                free_tier = False
                if region_snap_avg is not None:
                    if region_snap_avg <= 1e-9:
                        monthly = 0.0
                        cost_source = "bill"
                        free_tier = True
                    else:
                        monthly = round(region_snap_avg * share * month_days, 4)
                        cost_source = "bill"
                elif total_orphan_gib <= 5:
                    # 香港 / 东京等海外地域常见 5 GiB 以内免费快照额度，未出账单时不虚报收费
                    monthly = 0.0
                    cost_source = "free_hint"
                    free_tier = True
                else:
                    monthly = round(max(1, size) * _REF_SNAPSHOT_PER_GIB_MONTHLY.get(currency, 0.02), 4)
                    cost_source = "estimate"

                detail_parts = ["未被自定义镜像引用"]
                if days_old is not None and days_old > 0:
                    detail_parts.append(f"已留存 {days_old} 天")
                if free_tier:
                    detail_parts.append(
                        "当前未产生扣费（部分地域如香港、东京等有 5 GiB 免费快照额度，超额后才计费，可按需确认是否保留）"
                    )
                else:
                    detail_parts.append("按快照链容量持续计费（超免费额度部分）")

                title = f"{size} GiB 非镜像快照" + (f" · {name}" if name else "")
                findings.append(
                    {
                        "id": f"{acct_key}:{region}:orphan_snapshot:{snap_id}",
                        "kind": "orphan_snapshot",
                        "account_key": acct_key,
                        "account_label": acct_label,
                        "site": site,
                        "currency": currency,
                        "region_id": region,
                        "resource_id": snap_id,
                        "title": title,
                        "subtitle": snap_id,
                        "detail": "，".join(detail_parts),
                        "monthly_loss": monthly,
                        "cost_source": cost_source,
                        "free_tier": free_tier,
                        "mtd": round(region_snap_mtd * share, 4),
                        "action": "delete_snapshot",
                        "action_label": "删除快照",
                        "protected": False,
                        "require_confirm_id": True,
                        "meta": {"size": size, "name": name},
                    }
                )
    except Exception as exc:  # noqa: BLE001
        _warn("孤儿快照", "AliyunECSFullAccess", exc)

    # 4. KeepCharging 普通停机仍计费实例（同时收集纳管实例已绑定的 EIP/云盘，防止步骤 5 误报）
    try:
        instances = _call_retry(aliyun.list_region_instances, account_cred, region)
        for inst in instances:
            iid = str(inst.get("InstanceId") or "").strip()
            if iid and iid in monitored_by_iid:
                eip_alloc = str((inst.get("EipAddress") or {}).get("AllocationId") or "").strip()
                if eip_alloc:
                    known_active_ids.add(eip_alloc)
            if str(inst.get("Status") or "") != "Stopped":
                continue
            if str(inst.get("StoppedMode") or "") != "KeepCharging":
                continue
            if str(inst.get("InstanceChargeType") or "") != "PostPaid":
                continue
            if not iid:
                continue
            monitored = monitored_by_iid.get(iid)
            display_name = (
                str(monitored.get("label") or "")
                if monitored
                else str(inst.get("InstanceName") or iid)
            )
            real_daily = bill_avg.get(iid)
            if real_daily is not None and real_daily > 1e-9:
                monthly = round(real_daily * month_days, 4)
                cost_source = "bill"
            else:
                monthly = 0.0
                cost_source = "none"

            findings.append(
                {
                    "id": f"{acct_key}:{region}:keep_charging:{iid}",
                    "kind": "keep_charging",
                    "account_key": acct_key,
                    "account_label": acct_label,
                    "site": site,
                    "currency": currency,
                    "region_id": region,
                    "resource_id": iid,
                    "title": f"{display_name}（普通停机仍计费）",
                    "subtitle": iid,
                    "detail": "当前为 KeepCharging 模式，停机仍按小时收实例规格费 · 建议切换 StopCharging 省钱停机",
                    "monthly_loss": monthly,
                    "cost_source": cost_source,
                    "mtd": round(bill_mtd.get(iid, 0.0), 4),
                    "action": "switch_stop_charging",
                    "action_label": "切换省钱停机",
                    "protected": False,
                    "require_confirm_id": False,
                    "meta": {
                        "instance_type": str(inst.get("InstanceType") or ""),
                        "managed": bool(monitored),
                    },
                }
            )
    except Exception as exc:  # noqa: BLE001
        _warn("普通停机实例", "AliyunECSFullAccess", exc)

    return findings, warnings, known_active_ids, known_image_snap_regions


def _summarize(
    items: list[dict[str, Any]],
    warnings: list[dict[str, str]],
    *,
    scanned_at: int,
    accounts_scanned: int,
    regions_scanned: int,
) -> dict[str, Any]:
    totals: dict[str, float] = {}
    paid_count = 0
    free_count = 0
    for item in items:
        loss = float(item.get("monthly_loss") or 0.0)
        is_free = bool(item.get("free_tier"))
        if is_free and loss <= 1e-9:
            free_count += 1
        else:
            paid_count += 1
        if loss > 0:
            cur = str(item.get("currency") or "CNY")
            totals[cur] = round(totals.get(cur, 0.0) + loss, 4)
    return {
        "scanned_at": scanned_at,
        "accounts_scanned": accounts_scanned,
        "regions_scanned": regions_scanned,
        "total_count": len(items),
        "paid_count": paid_count,
        "free_count": free_count,
        "totals_by_currency": totals,
        "items": items,
        "warnings": warnings,
    }


def last_result() -> dict[str, Any] | None:
    with _audit_lock:
        if _last_audit is None:
            return None
        return json.loads(json.dumps(_last_audit))


def clear_cache() -> None:
    """清空隐形扣费排查的内存缓存（备份恢复后调用，避免串显旧宿主机排查结果）。"""
    global _last_audit, _audit_epoch
    with _audit_lock:
        _last_audit = None
        _audit_epoch += 1
        _cleaned_during_scan.clear()


def scan() -> dict[str, Any]:
    """执行一次全账号隐形扣费实时体检，并缓存结果供再次打开弹窗立即回显。"""
    global _last_audit
    with _scan_lock:
        return _scan_locked()


def _scan_locked() -> dict[str, Any]:
    global _last_audit
    with _audit_lock:
        start_epoch = _audit_epoch
        _cleaned_during_scan.clear()
    config = repo.get_settings()
    today = cost._today(config)
    today_s = today.isoformat()
    cycle = billing.current_cycle(config)
    month_days = calendar.monthrange(today.year, today.month)[1]
    days = cost._fetch_days(today)

    buckets = _account_buckets()
    if not buckets:
        result = _summarize([], [], scanned_at=int(time.time()), accounts_scanned=0, regions_scanned=0)
        with _audit_lock:
            _last_audit = result
        return result

    all_keys = {k for b in buckets for k in b["keys"]}
    rows_by = cost._window_rows(all_keys, days)
    protected_eips = _protected_eip_ids()
    released_resources = _released_resource_ids(protected_eips)
    all_servers = repo.list_servers()
    monitored_by_iid = {
        str(s.get("instance_id") or ""): s for s in all_servers if s.get("instance_id")
    }

    tasks: list[tuple[dict[str, Any], dict[str, Any], str, dict[str, float], dict[str, float]]] = []
    bucket_rows_map: dict[str, list[dict[str, Any]]] = {}
    bucket_mtd_map: dict[str, dict[str, float]] = {}
    bucket_avg_map: dict[str, dict[str, float]] = {}
    warnings: list[dict[str, str]] = []
    region_pairs = 0

    for bucket in buckets:
        rows = cost._merge_rows([rows_by.get(k, []) for k in bucket["keys"]])
        bucket_rows_map[bucket["account_key"]] = rows
        bill_mtd, bill_avg = _bill_daily_avg_by_resource(rows, cycle, today_s=today_s)
        bucket_mtd_map[bucket["account_key"]] = bill_mtd
        bucket_avg_map[bucket["account_key"]] = bill_avg

        try:
            cred = repo.get_server(bucket["server_id"], decrypt_secret=True)
        except Exception as exc:  # noqa: BLE001
            warnings.append(
                {
                    "account_key": bucket["account_key"],
                    "account_label": bucket["account_label"],
                    "region_id": "",
                    "scope": "读取凭据",
                    "message": str(exc),
                }
            )
            continue
        if not cred or not cred.get("secret_configured"):
            continue

        regions = {
            str(s.get("region_id") or "").strip()
            for s in bucket["servers"]
            if str(s.get("region_id") or "").strip()
        } | _extract_bill_regions(rows)
        for region in sorted(regions):
            region_pairs += 1
            tasks.append((cred, bucket, region, bill_mtd, bill_avg))

    findings: list[dict[str, Any]] = []
    known_active_resources: set[tuple[str, str]] = set()
    known_image_snap_regions: set[tuple[str, str]] = set()
    if tasks:
        # 限制并发地域线程数，避免多账号多地域瞬间并发过多 HTTPS 连接触发网络不可达或限流
        with ThreadPoolExecutor(max_workers=min(3, len(tasks))) as pool:
            futs = {
                pool.submit(
                    _scan_region,
                    cred,
                    bucket,
                    region,
                    month_days=month_days,
                    protected_eips=protected_eips,
                    monitored_by_iid=monitored_by_iid,
                    bill_mtd=bill_mtd,
                    bill_avg=bill_avg,
                ): bucket["account_key"]
                for cred, bucket, region, bill_mtd, bill_avg in tasks
            }
            for fut in as_completed(futs):
                ak_key = futs[fut]
                part_findings, part_warnings, active_ids, img_snap_regs = fut.result()
                findings.extend(part_findings)
                warnings.extend(part_warnings)
                for rid in active_ids:
                    known_active_resources.add((ak_key, rid))
                for reg_low in img_snap_regs:
                    known_image_snap_regions.add((ak_key, reg_low))

    # 5. 兜底（零额外权限，直接从 BSS 账单发现）：识别 OSS 对象存储（常见于上传自定义镜像后残留文件/Bucket）
    #    及其他本月实际产生扣费但未纳管、且未归入前 4 类的云资源（如缺 EIP 权限时的闲置 EIP、NAT、SLB、未纳管 ECS 等）
    scanned_regions_by_acct: dict[str, set[str]] = defaultdict(set)
    for _cred, bkt, reg, _bm, _ba in tasks:
        scanned_regions_by_acct[bkt["account_key"]].add(reg.lower())
    failed_checks_by_acct: dict[str, set[str]] = defaultdict(set)
    for w in warnings:
        ak = str(w.get("account_key") or "")
        sc = str(w.get("scope") or "")
        if "EIP" in sc:
            failed_checks_by_acct[ak].add("eip")
        if "云盘" in sc:
            failed_checks_by_acct[ak].add("disk")
        if "停机实例" in sc:
            failed_checks_by_acct[ak].add("ecs")

    reported_ids = {(f["account_key"], f["resource_id"]) for f in findings}
    reported_snapshot_regions = {
        (f["account_key"], str(f.get("region_id") or "").lower())
        for f in findings
        if f.get("kind") == "orphan_snapshot"
    } | known_image_snap_regions
    for bucket in buckets:
        acct_key = bucket["account_key"]
        rows = bucket_rows_map.get(acct_key) or []
        if not rows:
            continue
        all_days = sorted({str(r.get("billing_date") or "") for r in rows if r.get("billing_date")})
        # 当日小时账单刚出时，按天出账的产品（如 OSS 存储）最新日期还在昨日，因此取最近 2 个账单日防漏报
        recent_active_days = set(all_days[-2:])
        prod_mtd: dict[tuple[str, str], float] = {}
        prod_per_day: dict[tuple[str, str], dict[str, float]] = {}
        item_desc: dict[tuple[str, str], str] = {}
        prod_name_map: dict[tuple[str, str], str] = {}
        is_snap_comp: set[tuple[str, str]] = set()
        active_latest: set[tuple[str, str]] = set()
        partial_today_comps: set[tuple[str, str]] = set()
        for row in rows:
            if cost.is_non_recurring_row(row):
                continue
            iid = str(row.get("instance_id") or "").strip()
            pcode = str(row.get("product_code") or "").strip().lower()
            pname = str(row.get("product_name") or "").strip()
            pname_low = pname.lower()
            # 正常 CDT 流量行与共享带宽包属于纳管实例正常通信费用（兼容国内中文与国际站英文账单），不作为未纳管孤儿上报
            if (
                pcode in ("cdt", "cbwp", "cdt_intl", "cbwp_intl")
                or iid.lower().startswith("cbwp-")
                or "云数据传输" in pname
                or "cloud data transfer" in pname_low
                or "共享带宽" in pname
                or "shared bandwidth" in pname_low
                or "bandwidth package" in pname_low
            ):
                continue
            key_id = iid or (f"{pcode}-account" if pcode else "")
            if not key_id:
                continue
            comp = (key_id, pcode)
            if _is_snapshot_row(row):
                is_snap_comp.add(comp)
            pay = float(row.get("pretax_amount") or 0.0)
            day = str(row.get("billing_date") or "")
            svc = float(row.get("service_seconds") or 0.0)
            if day.startswith(cycle):
                prod_mtd[comp] = prod_mtd.get(comp, 0.0) + pay
            if day:
                prod_per_day.setdefault(comp, {})
                prod_per_day[comp][day] = prod_per_day[comp].get(day, 0.0) + pay
                if day == today_s and svc < 86340.0:
                    partial_today_comps.add(comp)
            if pay > 1e-9:
                label = str(row.get("billing_item") or row.get("item_name") or "").strip()
                if label:
                    item_desc[comp] = label
                if pname:
                    prod_name_map[comp] = pname
                if day in recent_active_days:
                    active_latest.add(comp)

        for (iid, pcode), mtd_val in prod_mtd.items():
            if mtd_val <= 1e-4:
                continue
            if iid in monitored_by_iid:
                continue
            if (acct_key, iid) in reported_ids or (acct_key, iid) in known_active_resources:
                continue
            if iid in released_resources:
                continue
            if (iid, pcode) in is_snap_comp and (acct_key, iid.lower()) in reported_snapshot_regions:
                continue
            # 只提示仍在最近账单日持续扣费的未纳管项，避免把已释放历史账单当成现存隐患
            if (iid, pcode) not in active_latest:
                continue
            dmap = prod_per_day.get((iid, pcode)) or {}
            # 跳过今日未完整出账行（仅无完整日时兜底使用今日），防低估月损
            full_days = [
                d for d in sorted(dmap)
                if not (d == today_s and (iid, pcode) in partial_today_comps)
            ]
            # 实时 EIP / 云盘扫描无报错且仅存在今日零星小时尾单（无完整日账单）→ 已在控制台释放的当日尾单，跳过防误报；
            # 跨多天持续扣费的异地未纳管 EIP / 云盘，以及运行中未纳管 ECS（i-），一律保留兜底上报。
            acct_regs = scanned_regions_by_acct.get(acct_key) or set()
            acct_failed = failed_checks_by_acct.get(acct_key) or set()
            iid_low = iid.lower()
            pname = prod_name_map.get((iid, pcode), "")
            pname_low = pname.lower()
            if acct_regs and not full_days:
                if (iid_low.startswith("eip-") or "eip" in pcode or "elastic ip" in pname_low) and "eip" not in acct_failed:
                    continue
                if iid_low.startswith("d-") and "disk" not in acct_failed:
                    continue
            rec_days = (full_days or sorted(dmap))[-7:]
            daily = (sum(dmap[d] for d in rec_days) / len(rec_days)) if rec_days else 0.0
            monthly = round(daily * month_days, 4)
            region_match = _REGION_ID_RE.search(iid)
            region_id = region_match.group(1).lower() if region_match else ""
            is_oss = (
                pcode == "oss"
                or "oss" in pname.lower()
                or "对象存储" in pname
                or "object storage" in pname.lower()
            )
            mtd_str = f"{mtd_val:.3f}" if bucket["currency"] == "USD" else f"{mtd_val:.2f}"
            if is_oss:
                findings.append(
                    {
                        "id": f"{acct_key}:{region_id or 'oss'}:oss_billing:{iid}",
                        "kind": "oss_billing",
                        "account_key": acct_key,
                        "account_label": bucket["account_label"],
                        "site": bucket["site"],
                        "currency": bucket["currency"],
                        "region_id": region_id,
                        "resource_id": iid,
                        "title": f"OSS 对象存储 · {item_desc.get((iid, pcode)) or '存储/请求费用'}",
                        "subtitle": iid,
                        "detail": (
                            f"本月账单已实付 {mtd_str} {bucket['currency']} 且仍在持续扣费；"
                            "常见于上传自定义镜像后遗留的 OSS 文件/Bucket（面板未申请 OSS 权限，请前往阿里云 OSS 控制台核查清理）"
                        ),
                        "monthly_loss": monthly,
                        "cost_source": "bill",
                        "free_tier": False,
                        "mtd": round(mtd_val, 4),
                        "action": "",
                        "action_label": "OSS 控制台核查",
                        "protected": True,
                        "require_confirm_id": False,
                        "meta": {"product_code": "oss", "billing_item": item_desc.get((iid, pcode)) or ""},
                    }
                )
            else:
                prod_label = pname or (pcode.upper() if pcode else "按量资源")
                findings.append(
                    {
                        "id": f"{acct_key}:{region_id or 'global'}:billed_orphan:{pcode or 'res'}:{iid}",
                        "kind": "billed_orphan",
                        "account_key": acct_key,
                        "account_label": bucket["account_label"],
                        "site": bucket["site"],
                        "currency": bucket["currency"],
                        "region_id": region_id,
                        "resource_id": iid,
                        "title": f"账单未纳管扣费 · {prod_label}（{item_desc.get((iid, pcode)) or '按量计费'}）",
                        "subtitle": iid,
                        "detail": f"本月账单已实付 {mtd_str} {bucket['currency']} 且最近账单日仍在持续扣费，未在面板纳管",
                        "monthly_loss": monthly,
                        "cost_source": "bill",
                        "free_tier": False,
                        "mtd": round(mtd_val, 4),
                        "action": "",
                        "action_label": "控制台核查",
                        "protected": True,
                        "require_confirm_id": False,
                        "meta": {"product_code": pcode, "billing_item": item_desc.get((iid, pcode)) or ""},
                    }
                )

    kind_order = {
        "idle_eip": 0,
        "unattached_disk": 1,
        "keep_charging": 2,
        "oss_billing": 3,
        "billed_orphan": 4,
        "orphan_snapshot": 5,
    }
    findings.sort(
        key=lambda f: (
            1 if f.get("free_tier") else 0,
            kind_order.get(str(f.get("kind") or ""), 9),
            -float(f.get("monthly_loss") or 0.0),
            str(f.get("resource_id") or ""),
        )
    )

    with _audit_lock:
        if _audit_epoch != start_epoch and _cleaned_during_scan:
            findings = [
                f
                for f in findings
                if (
                    str(f.get("resource_id") or ""),
                    str(f.get("region_id") or ""),
                    str(f.get("action") or ""),
                )
                not in _cleaned_during_scan
            ]
        result = _summarize(
            findings,
            warnings,
            scanned_at=int(time.time()),
            accounts_scanned=len(buckets),
            regions_scanned=region_pairs,
        )
        _last_audit = result
    return result


def _find_cred(account_key: str) -> tuple[dict[str, Any], dict[str, Any]]:
    for bucket in _account_buckets():
        if account_key == bucket["account_key"] or account_key in bucket["keys"]:
            cred = repo.get_server(bucket["server_id"], decrypt_secret=True)
            if not cred or not cred.get("secret_configured"):
                raise ValueError("该账号凭据未配置或无法解密")
            return cred, bucket
    raise ValueError("未找到对应的阿里云账号凭据")


def execute_action(payload: dict[str, Any]) -> dict[str, Any]:
    """执行单项隐形扣费清理动作，并从缓存体检结果中移除对应项。"""
    global _last_audit, _audit_epoch
    action = str(payload.get("action") or "").strip()
    account_key = str(payload.get("account_key") or "").strip()
    region_id = str(payload.get("region_id") or "").strip()
    resource_id = str(payload.get("resource_id") or "").strip()
    confirm_id = str(payload.get("confirm_id") or "").strip()

    if action not in ("release_eip", "delete_disk", "delete_snapshot", "switch_stop_charging"):
        raise ValueError("不支持的清理操作")
    if not account_key or not region_id or not resource_id:
        raise ValueError("缺少账号、地域或资源 ID")

    # 不可逆数据删除强制核对资源 ID
    if action in ("delete_disk", "delete_snapshot") and confirm_id != resource_id:
        raise ValueError("请输入完整的资源 ID 以确认不可逆删除操作")

    lock = _resource_lock(f"{account_key}:{region_id}:{resource_id}")
    if not lock.acquire(blocking=False):
        raise ValueError("该资源正在执行清理操作，请勿重复提交")
    try:
        return _execute_action_locked(action, account_key, region_id, resource_id)
    finally:
        lock.release()


def _execute_action_locked(
    action: str, account_key: str, region_id: str, resource_id: str
) -> dict[str, Any]:
    global _last_audit, _audit_epoch
    cred, bucket = _find_cred(account_key)
    message = ""
    if action == "release_eip":
        if resource_id in _protected_eip_ids():
            raise ValueError("该 EIP 正处于换 IP 回退保留状态，请通过实例卡片的「释放旧 IP」处理")
        scoped = {**cred, "region_id": region_id}
        removed_pkg = ""
        if not aliyun.settings.DRY_RUN:
            info = aliyun.describe_eip(scoped, allocation_id=resource_id)
            if info is not None:
                if str(info.get("Status") or "") != "Available":
                    raise ValueError(f"EIP 当前状态为 {info.get('Status')}，仅支持释放未绑定（Available）的 EIP")
                if str(info.get("ChargeType") or "") == "PrePaid":
                    raise ValueError("包年包月 EIP 不支持直接释放")
                pkg_id = str(info.get("BandwidthPackageId") or "").strip()
                if pkg_id:
                    token = f"audit-leave-{resource_id[-12:]}-{int(time.time())}"
                    aliyun.remove_bandwidth_package_ip(scoped, pkg_id, resource_id, token)
                    deadline = time.time() + 30.0
                    left = False
                    while time.time() < deadline:
                        time.sleep(1.5)
                        try:
                            cur = aliyun.describe_eip(scoped, allocation_id=resource_id)
                        except Exception:  # noqa: BLE001 - 轮询瞬时抖动继续等待
                            continue
                        if cur is None:
                            left = True
                            break
                        if not str(cur.get("BandwidthPackageId") or "").strip() and str(cur.get("Status") or "") == "Available":
                            left = True
                            break
                    if not left:
                        raise ValueError(f"已发起移出共享带宽包 {pkg_id}，等待生效超时，请稍后重新排雷再释放")
                    removed_pkg = pkg_id
        aliyun.release_eip(scoped, resource_id)
        repo.set_flag(f"cost_audit_released:{resource_id}")
        if removed_pkg:
            message = f"已移出共享带宽包 {removed_pkg} 并安全释放闲置 EIP {resource_id}"
        else:
            message = f"已安全释放闲置 EIP {resource_id}"
        ev_title = messages.ev("释放闲置 EIP", messages.obj_server(bucket["account_label"]))
        ev_lead = "已释放"
    elif action == "delete_disk":
        aliyun.delete_disk(cred, region_id, resource_id)
        repo.set_flag(f"cost_audit_released:{resource_id}")
        message = f"已安全删除未挂载云盘 {resource_id}"
        ev_title = messages.ev("删除未挂载云盘", messages.obj_server(bucket["account_label"]))
        ev_lead = "已删除"
    elif action == "delete_snapshot":
        aliyun.delete_snapshot(cred, region_id, resource_id)
        message = f"已安全删除孤儿快照 {resource_id}"
        ev_title = messages.ev("删除孤儿快照", messages.obj_server(bucket["account_label"]))
        ev_lead = "已删除"
    else:
        # 切换省钱停机前检查是否正处于换 IP 任务中，避免与换 IP 流程冲突
        active_eip_row = db.query_one(
            "SELECT r.event_id FROM eip_replacements r JOIN servers s ON s.id = r.server_id "
            "WHERE s.instance_id=? AND r.stage<>'finished' LIMIT 1",
            (resource_id,),
        )
        if active_eip_row is not None:
            raise ValueError("该实例正在执行更换 IP 任务，请待换 IP 完成后再切换停机模式")
        message = aliyun.switch_instance_stop_charging(cred, region_id, resource_id)
        # 同步刷新本地实例表的 stopped_mode 与 stop_mode，避免下次调度停机退回普通停机
        db.execute(
            "UPDATE servers SET stopped_mode='StopCharging', stop_mode='StopCharging' WHERE instance_id=?",
            (resource_id,),
        )
        ev_title = messages.ev("切换节省停机", messages.obj_server(bucket["account_label"]))
        ev_lead = "已切换"

    ev_id = repo.add_event(
        "cost_audit",
        ev_title,
        f"{ev_lead} / {resource_id} · {region_id}",
    )
    repo.add_event_progress(ev_id, f"费用排雷定位资源：{resource_id}（{region_id}）")
    repo.add_event_progress(ev_id, message)
    repo.finish_event(ev_id, "done")

    with _audit_lock:
        _audit_epoch += 1
        _cleaned_during_scan.add((resource_id, region_id, action))
        if _last_audit is not None:
            remaining = [
                item
                for item in (_last_audit.get("items") or [])
                if not (
                    str(item.get("resource_id") or "") == resource_id
                    and str(item.get("region_id") or "") == region_id
                    and str(item.get("action") or "") == action
                )
            ]
            _last_audit = _summarize(
                remaining,
                list(_last_audit.get("warnings") or []),
                scanned_at=int(_last_audit.get("scanned_at") or time.time()),
                accounts_scanned=int(_last_audit.get("accounts_scanned") or 0),
                regions_scanned=int(_last_audit.get("regions_scanned") or 0),
            )
        updated = json.loads(json.dumps(_last_audit)) if _last_audit is not None else None

    return {"ok": True, "message": message, "audit": updated}
