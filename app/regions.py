"""阿里云地域目录与中文翻译表（基线内置 + ECS DescribeRegions 动态刷新缓存）。

设计原则：
1. 内置 BASELINE_REGIONS（最新实测核对的可用地域）与 LEGACY_LABELS（已关停 / 本地地域翻译），
   确保新部署 0 台实例或接口暂时不可用时下拉与翻译依然完整可用；
2. 跟随费用分析的定时刷新与手动「重新分析」，对每个已配置账号的站点（china / international）
   各调一次只读 `ecs:DescribeRegions(AcceptLanguage=zh-CN)`（零额外 RAM 权限），自动发现新地域
   与官方中文 LocalName，并缓存到 SQLite `settings.region_catalog_json`；
3. 国际站下拉严格排除中国大陆地域（保留中国香港/澳门及全部海外地域），与阿里云国际站开服约束一致；
4. 所有已关停（含「已关停」字样）与本地地域（`-本地地域` / `-lr`）仅进入中文翻译表，不进新建下拉。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any

from . import aliyun, repo

log = logging.getLogger("cdt-management.regions")

SETTING_KEY = "region_catalog_json"

GROUP_ORDER: tuple[str, ...] = (
    "中国大陆",
    "港澳与海外",
    "亚太",
    "北美",
    "南美",
    "欧洲",
    "中东",
    "其他海外",
)

# 基线可用地域清单（2026-12 实测国内站 + 国际站 DescribeRegions 核对）
BASELINE_REGIONS: tuple[dict[str, Any], ...] = (
    {"value": "cn-hangzhou", "label": "华东 1（杭州）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-shanghai", "label": "华东 2（上海）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-beijing", "label": "华北 2（北京）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-zhangjiakou", "label": "华北 3（张家口）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-qingdao", "label": "华北 1（青岛）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-huhehaote", "label": "华北 5（呼和浩特）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-wulanchabu", "label": "华北 6（乌兰察布）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-shenzhen", "label": "华南 1（深圳）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-heyuan", "label": "华南 2（河源）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-guangzhou", "label": "华南 3（广州）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-chengdu", "label": "西南 1（成都）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-zhongwei", "label": "西北 2（中卫）", "group": "中国大陆", "sites": ["china"]},
    {"value": "cn-hongkong", "label": "中国香港", "group": "港澳与海外", "sites": ["china", "international"]},
    {"value": "ap-southeast-1", "label": "新加坡", "group": "亚太", "sites": ["china", "international"]},
    {"value": "ap-southeast-3", "label": "马来西亚（吉隆坡）", "group": "亚太", "sites": ["china", "international"]},
    {"value": "ap-southeast-5", "label": "印度尼西亚（雅加达）", "group": "亚太", "sites": ["china", "international"]},
    {"value": "ap-southeast-6", "label": "菲律宾（马尼拉）", "group": "亚太", "sites": ["china", "international"]},
    {"value": "ap-southeast-7", "label": "泰国（曼谷）", "group": "亚太", "sites": ["china", "international"]},
    {"value": "ap-southeast-8", "label": "马来西亚（柔佛）", "group": "亚太", "sites": ["china", "international"]},
    {"value": "ap-northeast-1", "label": "日本（东京）", "group": "亚太", "sites": ["china", "international"]},
    {"value": "ap-northeast-2", "label": "韩国（首尔）", "group": "亚太", "sites": ["china", "international"]},
    {"value": "us-west-1", "label": "美国（硅谷）", "group": "北美", "sites": ["china", "international"]},
    {"value": "us-east-1", "label": "美国（弗吉尼亚）", "group": "北美", "sites": ["china", "international"]},
    {"value": "na-south-1", "label": "墨西哥", "group": "北美", "sites": ["china", "international"]},
    {"value": "sa-east-1", "label": "巴西（圣保罗）", "group": "南美", "sites": ["china", "international"]},
    {"value": "eu-west-1", "label": "英国（伦敦）", "group": "欧洲", "sites": ["china", "international"]},
    {"value": "eu-west-2", "label": "法国（巴黎）", "group": "欧洲", "sites": ["china", "international"]},
    {"value": "eu-west-3", "label": "荷兰（阿姆斯特丹）", "group": "欧洲", "sites": ["china", "international"]},
    {"value": "eu-central-1", "label": "德国（法兰克福）", "group": "欧洲", "sites": ["china", "international"]},
    {"value": "me-east-1", "label": "阿联酋（迪拜）", "group": "中东", "sites": ["china", "international"]},
    {"value": "me-central-1", "label": "沙特阿拉伯（利雅得）", "group": "中东", "sites": ["international"]},
)

# 已关停 / 本地地域：不出现在新建下拉，但保留中文翻译供老实例卡片与通知使用
LEGACY_LABELS: dict[str, str] = {
    "cn-nanjing": "华东 5（南京-本地地域）",
    "cn-fuzhou": "华东 6（福州-本地地域）",
    "cn-wuhan-lr": "华中 1（武汉-本地地域）",
    "cn-macau": "中国澳门",
    "ap-southeast-2": "澳大利亚（悉尼）",
    "ap-south-1": "印度（孟买）",
}

_BASELINE_LABELS: dict[str, str] = {
    **LEGACY_LABELS,
    **{item["value"]: item["label"] for item in BASELINE_REGIONS},
}
_BASELINE_ORDER: dict[str, int] = {item["value"]: idx for idx, item in enumerate(BASELINE_REGIONS)}
_GROUP_RANK: dict[str, int] = {name: idx for idx, name in enumerate(GROUP_ORDER)}

_CJK_NUM_RE = re.compile(r"([\u4e00-\u9fff])(\d+)")
_cache_lock = threading.Lock()
_cache_raw: str | None = None
_cache_data: dict[str, Any] | None = None


def clear_caches() -> None:
    global _cache_raw, _cache_data
    with _cache_lock:
        _cache_raw = None
        _cache_data = None


def is_mainland_region(region_id: str) -> bool:
    rid = str(region_id or "").strip().lower()
    return rid.startswith("cn-") and rid not in ("cn-hongkong", "cn-macau") and not rid.startswith("cn-hongkong-")


def group_of(region_id: str) -> str:
    rid = str(region_id or "").strip().lower()
    if rid in ("cn-hongkong", "cn-macau") or rid.startswith("cn-hongkong-"):
        return "港澳与海外"
    if rid.startswith("cn-"):
        return "中国大陆"
    if rid.startswith("ap-"):
        return "亚太"
    if rid.startswith("us-") or rid.startswith("na-"):
        return "北美"
    if rid.startswith("sa-"):
        return "南美"
    if rid.startswith("eu-"):
        return "欧洲"
    if rid.startswith("me-"):
        return "中东"
    return "其他海外"


def normalize_label(region_id: str, local_name: str) -> str:
    """将阿里云 LocalName 规整为面板统一的中文排版（与既有对照表格式完全一致）。

    既有对照表里已收录的地域优先沿用手工统一的中文名（如「马来西亚（柔佛）」「沙特阿拉伯（利雅得）」）；
    阿里云新增未知地域则规范化其官方中文 LocalName（汉字与数字间加空格、统一中文括号）。
    """
    rid = str(region_id or "").strip()
    if rid in _BASELINE_LABELS:
        return _BASELINE_LABELS[rid]
    raw = str(local_name or "").strip()
    if not raw:
        return rid
    cleaned = raw.replace("已关停", "").replace("(", "（").replace(")", "）").strip()
    cleaned = _CJK_NUM_RE.sub(r"\1 \2", cleaned)
    return cleaned or rid


def _is_selectable_in_dropdown(region_id: str, local_name: str, site: str) -> bool:
    rid = str(region_id or "").strip().lower()
    if not rid:
        return False
    raw = str(local_name or "").strip()
    # 已关停、本地地域（Local Region）不放进新建下拉
    if "已关停" in raw or "本地地域" in raw or rid.endswith("-lr"):
        return False
    # 国际站不能开通中国大陆地域
    if site == "international" and is_mainland_region(rid):
        return False
    return True


def _load_stored() -> dict[str, Any]:
    try:
        raw = repo.get_setting(SETTING_KEY, "") or ""
    except Exception:  # noqa: BLE001 - 数据库尚未初始化（如纯文案单测）时无缝回退基线表
        return {}
    with _cache_lock:
        global _cache_raw, _cache_data
        if _cache_raw == raw and _cache_data is not None:
            return _cache_data
        parsed: dict[str, Any] = {}
        if raw.strip():
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    parsed = obj
            except (TypeError, ValueError):
                parsed = {}
        _cache_raw = raw
        _cache_data = parsed
        return parsed


def catalog() -> dict[str, Any]:
    """返回前后端共用的地域目录：{items, labels, updated_at}。

    - items：按分组和基线顺序排列的可选地域列表（每项含 value / label / group / sites）；
    - labels：全量中文翻译表（含动态发现的新地域 + 基线 + 已关停/本地老地域）。
    """
    stored = _load_stored()
    by_site_raw = stored.get("by_site") if isinstance(stored.get("by_site"), dict) else {}
    stored_labels = stored.get("labels") if isinstance(stored.get("labels"), dict) else {}
    updated_at = int(stored.get("updated_at") or 0)

    # 翻译表：既有对照表中文格式优先，动态表仅补充新地域（绝不把旧表格式冲成别样写法）
    labels: dict[str, str] = {}
    for k, v in stored_labels.items():
        rk = str(k or "").strip()
        rv = str(v or "").strip()
        if rk and rv:
            labels[rk] = rv
    labels.update(_BASELINE_LABELS)

    # 站点可选地域：某站点尚未动态刷新过时，回退基线表里该站点的地域
    site_sets: dict[str, list[str]] = {}
    for site in ("china", "international"):
        raw_ids = by_site_raw.get(site)
        if isinstance(raw_ids, list) and raw_ids:
            seen: set[str] = set()
            clean: list[str] = []
            for rid in raw_ids:
                s = str(rid or "").strip()
                if not s or s in seen:
                    continue
                if site == "international" and is_mainland_region(s):
                    continue
                seen.add(s)
                clean.append(s)
            site_sets[site] = clean
        else:
            site_sets[site] = [
                item["value"] for item in BASELINE_REGIONS if site in item["sites"]
            ]

    all_ids: list[str] = []
    seen_all: set[str] = set()
    for item in BASELINE_REGIONS:
        rid = item["value"]
        if rid in site_sets["china"] or rid in site_sets["international"]:
            seen_all.add(rid)
            all_ids.append(rid)
    for site in ("china", "international"):
        for rid in site_sets[site]:
            if rid not in seen_all:
                seen_all.add(rid)
                all_ids.append(rid)

    items: list[dict[str, Any]] = []
    for rid in all_ids:
        sites = [s for s in ("china", "international") if rid in site_sets[s]]
        if not sites:
            continue
        items.append(
            {
                "value": rid,
                "label": labels.get(rid, rid),
                "group": group_of(rid),
                "sites": sites,
            }
        )

    items.sort(
        key=lambda it: (
            _GROUP_RANK.get(it["group"], len(GROUP_ORDER)),
            _BASELINE_ORDER.get(it["value"], 10_000),
            it["value"],
        )
    )
    return {
        "items": items,
        "labels": labels,
        "updated_at": updated_at,
    }


def label_of(region_id: str | None) -> str:
    """地域代码 → 中文名（优先读动态+基线对照表；未知代码原样返回）。"""
    rid = str(region_id or "").strip()
    if not rid:
        return ""
    return catalog()["labels"].get(rid, rid)


def refresh_all(*, now_ts: float | None = None) -> dict[str, Any]:
    """按站点（中国站 / 国际站）各挑 1 个已配置凭据的实例拉取阿里云最新地域与中文名并入库。

    跟随费用分析的定时与手动刷新执行；任意站点无凭据或接口报错时保留该站原有缓存/基线，不抛错。
    """
    servers = repo.list_servers(decrypt_secret=True)
    creds_by_site: dict[str, dict[str, Any]] = {}
    for srv in servers:
        site = repo.normalize_site(srv.get("site"))
        if site in creds_by_site:
            continue
        if str(srv.get("access_key_id") or "").strip() and str(srv.get("access_key_secret") or "").strip():
            creds_by_site[site] = srv

    if not creds_by_site:
        return {"ok": False, "updated_sites": [], "counts": {}, "reason": "no_credentials"}

    prev = _load_stored()
    by_site: dict[str, list[str]] = {}
    prev_by_site = prev.get("by_site") if isinstance(prev.get("by_site"), dict) else {}
    for site in ("china", "international"):
        if isinstance(prev_by_site.get(site), list):
            by_site[site] = [str(x).strip() for x in prev_by_site[site] if str(x).strip()]

    labels: dict[str, str] = {}
    prev_labels = prev.get("labels") if isinstance(prev.get("labels"), dict) else {}
    for k, v in prev_labels.items():
        rk, rv = str(k or "").strip(), str(v or "").strip()
        if rk and rv:
            labels[rk] = rv

    updated_sites: list[str] = []
    counts: dict[str, int] = {}
    errors: dict[str, str] = {}

    for site, account in creds_by_site.items():
        try:
            rows = aliyun.describe_regions(account)
        except Exception as exc:  # noqa: BLE001 - 地域同步失败绝不影响费用主流程
            log.warning("动态拉取阿里云地域失败 site=%s: %s", site, exc)
            errors[site] = str(exc)
            continue
        if not rows:
            continue
        selectable: list[str] = []
        seen: set[str] = set()
        for row in rows:
            rid = str(row.get("region_id") or "").strip()
            lname = str(row.get("local_name") or "").strip()
            if not rid:
                continue
            labels[rid] = normalize_label(rid, lname)
            if rid not in seen and _is_selectable_in_dropdown(rid, lname, site):
                seen.add(rid)
                selectable.append(rid)
        if selectable:
            by_site[site] = selectable
            updated_sites.append(site)
            counts[site] = len(selectable)

    if not updated_sites:
        return {"ok": False, "updated_sites": [], "counts": counts, "errors": errors}

    now = int(now_ts if now_ts is not None else time.time())
    payload = {
        "updated_at": now,
        "by_site": by_site,
        "labels": labels,
    }
    repo.set_settings({SETTING_KEY: json.dumps(payload, ensure_ascii=False)})
    clear_caches()
    return {
        "ok": True,
        "updated_sites": updated_sites,
        "counts": counts,
        "updated_at": now,
    }
