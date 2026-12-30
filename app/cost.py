"""费用分析：BSS 日账单缓存 → 实例小时成本画像 → 换班组免单时长推荐。

口径（用真实 AK 实测过，改之前先看这里）：

- 日账单走 `DescribeInstanceBill(Granularity=DAILY, IsBillingItem=true, BillingDate=…)`，
  返回的是**账号级**明细：一次取回账号下全部实例 + 云盘/EIP/快照等计费项；
- 必须带 `IsBillingItem=true`，否则 `ServicePeriod` 恒为 86400，只剩日汇总，
  拿不到真实开机秒数；
- 剔除 `Item=WipeZero` 的抹零行；`PretaxAmount` 是折后应付，`PretaxGrossAmount` 是目录价；
- 计算项按 `BillingItem=云服务器配置` 识别，它的 `ServicePeriod` 才是真实开机秒数；
- 正常开机小时费 = 计算项折后应付 ÷ 计费小时 + 当天的非计算项日均 ÷ 24；
  节省停机小时费 = 当天的非计算项日费 ÷ 24（只算账单里实际出现的项：系统盘、快照等；
  按流量计费的 EIP 绑定实例后无保有费，不会计入）；
- 目标上限分两级：实例级（费用分析表格「目标上限」列，`cost_instance_targets`）优先于
  站点级全局参数（「全局参数设置」，两站默认都不设）；任一为空 = 不限制（target_line 为 None）。
  站点级全局目标是**账号级预算**：按「跟随全局的成员 + 账号其他费用」的合计预测判定是否超限
  （实例目标成员的固定项/算力不计入全局池）；实例目标按该实例自己的预测判定。
  费用分析与组队建议共用同一套生效规则；
- 账号归并：账单日明细带 OwnerID，同一阿里云账号用多个 AK（不同 RAM 用户）接入或站点标错时
  按（站点 + OwnerID）归并成一个账号；同一实例被重复添加时汇总/建议只算一次。
- 预测口径（含当天部分日，B 方案）：BSS 日账单除了近 30 天完整账单，还会拉当天已出账的
  部分日（固定项 ServicePeriod 是账本截至时刻，如 20h；计算项是当天已开机秒数）。
  预测本月 = 已出账 MTD（含当天已出账部分）+ 从账本截至时刻到月底的剩余小时费用：
  剩余计算小时 = 当天运行窗口在截至时刻之后的部分 + 到月末明天的运行窗口；
  剩余固定小时 = 当天账本剩余小时（24 - 截至时刻）+ 到月末每天 24h。
  因此今天不管几点重新分析（或跨过 0 点还没刷新），拆成「已出 + 剩余」后合计不变，
  不会把当天已出账部分重复计一次；当天/昨天还没出全的部分日也不会漏算。
- 单价只用完整日（固定项 ServicePeriod 满 24h 的历史日）算，当天部分日不参与单价样本；
  开机单价 = 开机日计算项实付 ÷ 计费小时（按小时加权），固定项小时费 = 非计算项日费 ÷ 24；
  近 N 天缺少某状态样本时回退到完整已拉取账单里同状态的日子；仍没有停机样本时停机单价
  按非计算项日均 ÷ 24 推算（普通停机再叠加开机单价）；
- 剩余小时按当前托管配置现算（每次 snapshot() 重算，托管改了立即反映）：
  单机保活按运行窗口；联合换班组按排班表（一天一轮按班次窗口，一月一轮按起止日 × 组级窗口）；
  均衡组与未托管按 24h/天；
- 停机小时费按实例设置的停机模式算：节省停机 = 非计算项日费 ÷ 24（只收盘等实际固定项）；
  普通停机（stop_mode=Stop）= 正常开机小时费 + 非计算项日费 ÷ 24（停机照收规格费）；
- 抢占式实例每日单价会浮动，所以画像同时存均值和 P90（P90 只在建议内部留余量，
  界面不出现这个词）；
- 自动重新分析按「全局参数设置」里的每日时刻跑一次（默认 06:00）；余额 / 本月账单
  仍按设置里的 billing_interval 刷新。手动「重新分析」立即拉全套账单并写事件留痕。
"""

from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import json
import logging
import math
import threading
import time
import urllib.request
from collections import defaultdict
from typing import Any

from . import aliyun, billing, db, repo, settings

log = logging.getLogger("cdt-management.cost")

WINDOW_DAYS = 30
# 单价参考窗口：默认近 7 天（可在全局参数设置里选 3/7/14/30 天）
DEFAULT_PRICE_DAYS = 7
PRICE_DAY_OPTIONS = (3, 7, 14, 30)
DEFAULT_REFRESH_TTL = 10 * 60
DEFAULT_REFRESH_TIME = "06:00"
TARGETS_KEY = "cost_targets"
INSTANCE_TARGETS_KEY = "cost_instance_targets"
FX_RATE_KEY = "cost_usd_cny_rate"
FX_UPDATED_KEY = "cost_usd_cny_updated_at"
FX_SOURCE_KEY = "cost_usd_cny_source"
DEFAULT_USD_CNY = 6.68
_FX_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("open.er-api.com", "https://open.er-api.com/v6/latest/USD"),
    ("frankfurter.app", "https://api.frankfurter.app/latest?from=USD&to=CNY"),
    ("currency-api", "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json"),
)
_fx_boot_lock = threading.Lock()
_fx_last_attempt = 0.0
# 计算项在 BSS 日明细里的 BillingItem 名称：
# 国内站是「云服务器配置」，国际站是英文「Cloud server configuration」。
# 名称语言跟账号的账单语言设置走，中英文都可能出现；而 BillingItemCode 固定是
# InstanceType，不受语言影响，所以判定优先认 code，名称只作兜底。
_COMPUTE_ITEMS = ("云服务器配置", "实例")
_COMPUTE_ITEM_HINTS = ("云服务器配置", "cloud server configuration")
_COMPUTE_CODES = ("instancetype",)
# 这些字段在不同站点/接口版本出现过不同拼写，带上兜底
_ITEM_NAME_KEYS = ("Item", "ItemName")
# 包年包月（一次性预付/续费/变配）订单条目名：识别包年包月并从按量预算中扣减预付
_SUBSCRIPTION_ITEM_NAMES = (
    "subscriptionorder",
    "renewal",
    "upgrade",
    "downgrade",
    "convert",
)
# 退款与调账行：不属于持续按小时单价样本，也不应被误判为包年包月订单或反向抬高按量消费
_ONE_TIME_ADJUST_ITEM_NAMES = (
    "refund",
    "adjustment",
)
_PERIOD_SECOND_UNITS = ("", "s", "sec", "second", "seconds", "秒")
_PERIOD_MINUTE_UNITS = ("m", "min", "minute", "minutes", "分", "分钟")
_PERIOD_HOUR_UNITS = ("h", "hr", "hour", "hours", "小时", "时")
_PERIOD_DAY_UNITS = ("d", "day", "days", "天", "日")

PCT_KEYS = ("percent",)


def _f(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _percentile(values: list[float], q: float) -> float:
    """最近秩法取分位：P90 = 至少 90% 的样本不高于它（与实测脚本同口径）。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[index]


def _tz(name: str) -> dt.tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return dt.timezone(dt.timedelta(hours=8))


def _today(config: dict[str, str]) -> dt.date:
    return dt.datetime.now(_tz(config.get("timezone") or "Asia/Shanghai")).date()


def _window_days(today: dt.date, count: int = WINDOW_DAYS) -> list[str]:
    """滚动窗口：截止昨天的 count 天完整账单（BSS 日账单 T+1）。"""
    return sorted(
        (today - dt.timedelta(days=offset)).isoformat() for offset in range(1, count + 1)
    )


def _fetch_days(today: dt.date, count: int = WINDOW_DAYS) -> list[str]:
    """实际拉取窗口：近 count 天完整账单 + 当天（BSS 当天已出账的部分日）。"""
    return [*_window_days(today, count), today.isoformat()]


def _refresh_ttl(config: dict[str, str]) -> int:
    """和 billing 的账单/余额刷新共用一个间隔（设置里的 billing_interval，默认 600 秒）。"""
    try:
        return max(60, int(config.get("billing_interval") or DEFAULT_REFRESH_TTL))
    except (TypeError, ValueError):
        return DEFAULT_REFRESH_TTL


def load_targets() -> dict[str, float]:
    """读取按账号设置的目标上限（account_key -> 正数）。"""
    raw = repo.get_setting(TARGETS_KEY, "") or ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    out: dict[str, float] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number) and number > 0:
                out[str(key)] = round(number, 4)
    return out


def save_targets(updates: dict[str, Any]) -> dict[str, float]:
    """更新按账号的目标上限：正数保存，空值清空；未知账号忽略。返回保存后的完整映射。"""
    current = load_targets()
    valid_keys = {account_key(s) for s in repo.list_servers() if s.get("secret_configured")}
    for raw_key, raw_value in (updates or {}).items():
        key = str(raw_key or "").strip()
        if not key or key not in valid_keys:
            continue
        if raw_value is None or raw_value == "":
            current.pop(key, None)
            continue
        try:
            number = float(raw_value)
        except (TypeError, ValueError):
            raise ValueError("目标上限必须是大于 0 的数字")
        if not math.isfinite(number) or number <= 0:
            raise ValueError("目标上限必须是大于 0 的数字")
        current[key] = round(number, 4)
    repo.set_settings({TARGETS_KEY: json.dumps(current, ensure_ascii=False, sort_keys=True)})
    return current


def load_instance_targets() -> dict[int, float]:
    """读取按实例设置的目标上限（server_id -> 正数）；未设置 = 跟随站点级全局参数。"""
    raw = repo.get_setting(INSTANCE_TARGETS_KEY, "") or ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    out: dict[int, float] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            try:
                sid = int(str(key).strip())
                number = float(value)
            except (TypeError, ValueError):
                continue
            if sid > 0 and math.isfinite(number) and number > 0:
                out[sid] = round(number, 4)
    return out


def save_instance_targets(updates: dict[str, Any]) -> dict[int, float]:
    """更新按实例的目标上限：正数保存，空值清空（回到跟随全局参数）；未知实例忽略。"""
    current = load_instance_targets()
    valid_ids = {int(s["id"]) for s in repo.list_servers()}
    for raw_key, raw_value in (updates or {}).items():
        try:
            sid = int(str(raw_key).strip())
        except (TypeError, ValueError):
            continue
        if sid not in valid_ids:
            continue
        text = "" if raw_value is None else str(raw_value).strip()
        if not text:
            current.pop(sid, None)
            continue
        try:
            number = float(text)
        except (TypeError, ValueError):
            raise ValueError("目标上限必须是大于 0 的数字") from None
        if not math.isfinite(number) or number <= 0:
            raise ValueError("目标上限必须是大于 0 的数字")
        current[sid] = round(number, 4)
    repo.set_settings(
        {
            INSTANCE_TARGETS_KEY: json.dumps(
                {str(k): v for k, v in sorted(current.items())}, ensure_ascii=False
            )
        }
    )
    return current


def _parse_positive(raw: Any) -> float | None:
    """把设置里的数字文本转成正数；空 / 非法 / 非正数返回 None。"""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return round(number, 4)


def _refresh_time(config: dict[str, str]) -> str:
    """每日自动重新分析时刻（HH:MM），非法值回退默认 06:00。"""
    raw = str(config.get("cost_refresh_time") or "").strip()
    if not repo.is_hhmm(raw):
        return DEFAULT_REFRESH_TIME
    hour, minute = (int(part) for part in raw.split(":"))
    return f"{hour:02d}:{minute:02d}"


def _price_days(config: dict[str, str]) -> int:
    """单价参考天数（3/7/14/30），非法值回退默认 7 天。"""
    raw = str(config.get("cost_price_days") or "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_PRICE_DAYS
    return value if value in PRICE_DAY_OPTIONS else DEFAULT_PRICE_DAYS


def global_params(config: dict[str, str] | None = None) -> dict[str, Any]:
    """费用分析全局参数：目标上限、低余额预警水位、每日重新分析时刻、单价参考天数。

    目标上限与低余额预警水位留空 = 不限制 / 不提醒（返回 None）。
    """
    config = config if config is not None else repo.get_settings()
    return {
        "target_intl": _parse_positive(config.get("cost_target_intl")),
        "target_cn": _parse_positive(config.get("cost_target_cn")),
        "balance_alert_intl": _parse_positive(config.get("cost_balance_alert_intl")),
        "balance_alert_cn": _parse_positive(config.get("cost_balance_alert_cn")),
        "refresh_time": _refresh_time(config),
        "price_days": _price_days(config),
    }


def save_params(payload: dict[str, Any]) -> dict[str, Any]:
    """保存费用分析全局参数（含模块总开关 billing_enabled、目标上限、低余额水位等）。"""
    updates: dict[str, str] = {}
    if "billing_enabled" in payload and payload.get("billing_enabled") is not None:
        updates["billing_enabled"] = "1" if bool(payload.get("billing_enabled")) else "0"
    if "target_intl" in payload:
        raw = payload.get("target_intl")
        text = "" if raw is None else str(raw).strip()
        if text:
            number = _parse_positive(text)
            if number is None:
                raise ValueError("国际站目标上限必须是大于 0 的数字")
            updates["cost_target_intl"] = str(number)
        else:
            # 留空 = 不限制
            updates["cost_target_intl"] = ""
    if "target_cn" in payload:
        raw = payload.get("target_cn")
        text = "" if raw is None else str(raw).strip()
        if text:
            number = _parse_positive(text)
            if number is None:
                raise ValueError("国内站目标上限必须是大于 0 的数字")
            updates["cost_target_cn"] = str(number)
        else:
            updates["cost_target_cn"] = ""
    if "balance_alert_intl" in payload:
        raw = payload.get("balance_alert_intl")
        text = "" if raw is None else str(raw).strip()
        if text:
            number = _parse_positive(text)
            if number is None:
                raise ValueError("国际站低余额预警水位必须是大于 0 的数字")
            updates["cost_balance_alert_intl"] = str(number)
        else:
            updates["cost_balance_alert_intl"] = ""
    if "balance_alert_cn" in payload:
        raw = payload.get("balance_alert_cn")
        text = "" if raw is None else str(raw).strip()
        if text:
            number = _parse_positive(text)
            if number is None:
                raise ValueError("国内站低余额预警水位必须是大于 0 的数字")
            updates["cost_balance_alert_cn"] = str(number)
        else:
            updates["cost_balance_alert_cn"] = ""
    if "refresh_time" in payload:
        text = str(payload.get("refresh_time") or "").strip()
        if not repo.is_hhmm(text):
            raise ValueError("重新分析时间格式应为 HH:MM（00:00–23:59）")
        hour, minute = (int(part) for part in text.split(":"))
        updates["cost_refresh_time"] = f"{hour:02d}:{minute:02d}"
    if "price_days" in payload:
        raw = payload.get("price_days")
        text = "" if raw is None else str(raw).strip()
        try:
            value = int(text)
        except (TypeError, ValueError):
            value = 0
        if value not in PRICE_DAY_OPTIONS:
            raise ValueError("单价参考天数只能是 3 / 7 / 14 / 30 天")
        updates["cost_price_days"] = str(value)
    if updates:
        repo.set_settings(updates)
    return global_params()


def target_line_for(key: str, site: str, currency: str, targets: dict[str, float] | None = None) -> float | None:  # noqa: ARG001
    """账号目标上限：按站点取全局参数（留空 = 不限制，返回 None）。"""
    params = global_params()
    if site == "international":
        return params["target_intl"]
    return params["target_cn"]


def account_key(server: dict[str, Any]) -> str:
    """账号指纹：sha256(AK ID + 站点) 前 16 位。不把 AK 明文当键、也不落进账单表。"""
    raw = f"{server.get('access_key_id') or ''}|{repo.normalize_site(server.get('site'))}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _accounts_by_key(servers: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for server in servers:
        if not server.get("secret_configured"):
            continue
        out.setdefault(account_key(server), []).append(server)
    return out


def _account_identity(key: str, state: dict[str, Any] | None) -> str:
    """账号归并键：同一阿里云账号（OwnerID 相同且站点相同）用不同 AK 接入时归为一个账号。

    账单日明细是账号级的，两份 AK 各自拉到的其实是同一份账单；不归并会把同一账号的账单
    在账号汇总 / 目标上限预算里重复计算。拿不到 OwnerID（老库还没重新分析）时退回账号指纹独立。
    """
    info = state or {}
    owner = str(info.get("owner_id") or "").strip()
    if not owner:
        return f"key:{key}"
    site = repo.normalize_site(info.get("site"))
    return f"owner:{site}:{owner}"


def _merge_rows(row_lists: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """合并同一阿里云账号多份账单副本：按账单主键去重，同一条保留最新拉取的一份。"""
    best: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for rows in row_lists:
        for row in rows or []:
            pk = (
                str(row.get("billing_date") or ""),
                str(row.get("instance_id") or ""),
                str(row.get("billing_item") or ""),
                str(row.get("item_name") or ""),
            )
            prev = best.get(pk)
            if prev is None or int(row.get("fetched_at") or 0) >= int(prev.get("fetched_at") or 0):
                best[pk] = row
    return sorted(best.values(), key=lambda r: (
        str(r.get("billing_date") or ""),
        str(r.get("instance_id") or ""),
        str(r.get("billing_item") or ""),
        str(r.get("item_name") or ""),
    ))


def _unique_member_items(items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """同一实例被重复添加（多个 server 行指向同一 instance_id）时只保留第一条参与汇总。"""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items or []:
        iid = str(item.get("instance_id") or "")
        dedupe_key = iid if iid else f"sid:{item.get('server_id')}"
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        out.append(item)
    return out


def is_compute(row: dict[str, Any]) -> bool:
    code = str(row.get("billing_item_code") or row.get("BillingItemCode") or "").strip().lower()
    if code in _COMPUTE_CODES:
        return True
    name = str(row.get("billing_item") or "").strip()
    if not name:
        name = str(row.get("BillingItem") or row.get("BillingItemName") or "").strip()
    if not name:
        return False
    low = name.lower()
    return name in _COMPUTE_ITEMS or any(hint in low for hint in _COMPUTE_ITEM_HINTS)


# --------------------------------------------------------------------------
# 日账单拉取与缓存
# --------------------------------------------------------------------------

def is_subscription_row(row: dict[str, Any]) -> bool:
    """判定是否为包年包月预付订单行（不含退款/负金额调账，避免误判包年或负负得正虚增按量）。"""
    item_name = str(
        row.get("item_name") or row.get("Item") or row.get("ItemName") or ""
    ).strip().lower()
    if item_name in _ONE_TIME_ADJUST_ITEM_NAMES:
        return False
    amt_raw = row.get("pretax_amount")
    if amt_raw is None:
        amt_raw = row.get("PretaxAmount")
    if amt_raw is not None and _f(amt_raw) < 0:
        return False
    sub = str(row.get("subscription_type") or row.get("SubscriptionType") or "").strip().lower()
    if sub in ("subscription", "prepaid") or "包年" in sub or "包月" in sub:
        return True
    if item_name in _SUBSCRIPTION_ITEM_NAMES or "subscription" in item_name or "包年" in item_name or "包月" in item_name:
        return True
    return False


def is_subscription_refund_row(row: dict[str, Any]) -> bool:
    """判定是否为包年包月预付订单的退款/冲红行（需从 prepaid_mtd 中扣减，防止虚高预付额）。"""
    amt_raw = row.get("pretax_amount")
    if amt_raw is None:
        amt_raw = row.get("PretaxAmount")
    if amt_raw is None or _f(amt_raw) >= 0:
        return False
    sub = str(row.get("subscription_type") or row.get("SubscriptionType") or "").strip().lower()
    if sub in ("subscription", "prepaid") or "包年" in sub or "包月" in sub:
        return True
    item_name = str(
        row.get("item_name") or row.get("Item") or row.get("ItemName") or ""
    ).strip().lower()
    return item_name in _SUBSCRIPTION_ITEM_NAMES or "subscription" in item_name or "包年" in item_name or "包月" in item_name


def is_non_recurring_row(row: dict[str, Any]) -> bool:
    """判定是否为非持续按小时计费行（包年预付、退款、调账或负金额），不参与小时单价与持续日均推算。"""
    if is_subscription_row(row):
        return True
    item_name = str(
        row.get("item_name") or row.get("Item") or row.get("ItemName") or ""
    ).strip().lower()
    if item_name in _ONE_TIME_ADJUST_ITEM_NAMES:
        return True
    amt_raw = row.get("pretax_amount")
    if amt_raw is None:
        amt_raw = row.get("PretaxAmount")
    if amt_raw is not None and _f(amt_raw) < 0:
        return True
    return False


def _service_period_seconds(item: dict[str, Any]) -> float:
    """把 BSS 条目的 ServicePeriod 安全换算为秒数。

    包年包月订单与退款调账返回的 ServicePeriod 常见为 1/5（配 ServicePeriodUnit=Year/Month），
    绝不能当秒除以 3600，否则会把一次性预付单价放大成上万元/小时（Issue #14）。
    """
    if is_non_recurring_row(item):
        return 0.0
    raw = _f(item.get("ServicePeriod"))
    if raw <= 0:
        return 0.0
    unit = str(item.get("ServicePeriodUnit") or "").strip().lower()
    if unit in _PERIOD_SECOND_UNITS:
        return raw
    if unit in _PERIOD_MINUTE_UNITS:
        return raw * 60.0
    if unit in _PERIOD_HOUR_UNITS:
        return raw * 3600.0
    if unit in _PERIOD_DAY_UNITS:
        return raw * 86400.0
    # Month / Year 等长周期单位不属于按小时账本，直接置 0
    return 0.0


def _is_prepaid_instance(server: dict[str, Any], inst_rows: list[dict[str, Any]]) -> bool:
    """判定实例是否为包年包月（PrePaid）。

    优先认 ECS DescribeInstances 同步回来的 charge_type（跨月无新购账单也能识别）；
    尚未同步时从 bill_daily 兜底：存在包年包月账单行且没有按量计算项。
    """
    ct = str(server.get("charge_type") or "").strip().lower()
    if ct == "prepaid":
        return True
    if ct == "postpaid":
        return False
    has_sub = any(is_subscription_row(row) for row in inst_rows)
    has_payg_compute = any(is_compute(row) and not is_subscription_row(row) for row in inst_rows)
    return has_sub and not has_payg_compute


def _normalize_rows(raw_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 BSS 原始条目按 (实例, 计费项, 条目名) 聚合；抹零行直接丢弃。"""
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in raw_rows or []:
        if not isinstance(item, dict):
            continue
        item_name = ""
        for key in _ITEM_NAME_KEYS:
            item_name = str(item.get(key) or "").strip()
            if item_name:
                break
        if item_name.lower() == "wipezero":
            continue
        instance_id = str(item.get("InstanceID") or item.get("InstanceId") or "").strip()
        billing_item = str(item.get("BillingItem") or item.get("BillingItemName") or "").strip()
        billing_item_code = str(item.get("BillingItemCode") or item.get("billing_item_code") or "").strip()
        product_code = str(item.get("ProductCode") or item.get("product_code") or "").strip().lower()
        product_name = str(item.get("ProductName") or item.get("product_name") or "").strip()
        slot = merged.setdefault(
            (instance_id, billing_item, item_name),
            {
                "instance_id": instance_id,
                "billing_item": billing_item,
                "billing_item_code": billing_item_code,
                "product_code": product_code,
                "product_name": product_name,
                "item_name": item_name,
                "service_seconds": 0.0,
                "usage": 0.0,
                "usage_unit": "",
                "pretax_amount": 0.0,
                "pretax_gross_amount": 0.0,
                "currency": "",
                "subscription_type": "",
            },
        )
        slot["product_code"] = slot["product_code"] or product_code
        slot["product_name"] = slot["product_name"] or product_name
        slot["service_seconds"] += _service_period_seconds(item)
        slot["usage"] += _f(item.get("Usage"))
        slot["usage_unit"] = slot["usage_unit"] or str(item.get("UsageUnit") or "")
        slot["pretax_amount"] += _f(item.get("PretaxAmount"))
        slot["pretax_gross_amount"] += _f(item.get("PretaxGrossAmount"))
        slot["currency"] = slot["currency"] or str(item.get("Currency") or "")
        slot["subscription_type"] = slot["subscription_type"] or str(item.get("SubscriptionType") or "")
    return list(merged.values())


def _store_day(key: str, day: str, rows: list[dict[str, Any]], now: int) -> None:
    conn = db.connect()
    conn.execute("BEGIN")
    try:
        conn.execute(
            "DELETE FROM bill_daily WHERE account_key=? AND billing_date=?",
            (key, day),
        )
        for row in rows:
            conn.execute(
                "INSERT INTO bill_daily(account_key, billing_date, instance_id, billing_item, "
                "billing_item_code, product_code, product_name, item_name, service_seconds, usage, usage_unit, pretax_amount, "
                "pretax_gross_amount, currency, subscription_type, fetched_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    day,
                    row["instance_id"],
                    row["billing_item"],
                    row.get("billing_item_code") or "",
                    row.get("product_code") or "",
                    row.get("product_name") or "",
                    row["item_name"],
                    row["service_seconds"],
                    row["usage"],
                    row["usage_unit"],
                    row["pretax_amount"],
                    row["pretax_gross_amount"],
                    row["currency"],
                    row["subscription_type"],
                    now,
                ),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _save_state(
    key: str,
    *,
    site: str,
    currency: str,
    fetched_at: int,
    last_day: str,
    error: str,
    error_at: int,
    owner_id: str = "",
    overview_mtd: float | None = None,
    overview_cycle: str = "",
    analysis_overview_mtd: float | None = None,
    analysis_cycle: str = "",
    clear_analysis_overview: bool = False,
) -> None:
    db.execute(
        "INSERT INTO cost_accounts("
        "  account_key, site, currency, fetched_at, last_day, error, error_at, owner_id, "
        "  overview_mtd, overview_cycle, analysis_overview_mtd, analysis_cycle"
        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(account_key) DO UPDATE SET "
        "site=excluded.site, currency=excluded.currency, fetched_at=excluded.fetched_at, "
        "last_day=excluded.last_day, error=excluded.error, error_at=excluded.error_at, "
        "owner_id=CASE WHEN excluded.owner_id<>'' THEN excluded.owner_id ELSE cost_accounts.owner_id END, "
        "overview_mtd=CASE WHEN excluded.overview_mtd IS NOT NULL THEN excluded.overview_mtd ELSE cost_accounts.overview_mtd END, "
        "overview_cycle=CASE WHEN excluded.overview_cycle<>'' THEN excluded.overview_cycle ELSE cost_accounts.overview_cycle END, "
        "analysis_overview_mtd=CASE WHEN excluded.analysis_overview_mtd IS NOT NULL THEN excluded.analysis_overview_mtd "
        "  WHEN ? THEN NULL ELSE cost_accounts.analysis_overview_mtd END, "
        "analysis_cycle=CASE WHEN excluded.analysis_cycle<>'' THEN excluded.analysis_cycle "
        "  WHEN ? THEN '' ELSE cost_accounts.analysis_cycle END",
        (
            key,
            site,
            currency,
            fetched_at,
            last_day,
            error,
            error_at,
            owner_id,
            overview_mtd,
            overview_cycle,
            analysis_overview_mtd,
            analysis_cycle,
            1 if clear_analysis_overview else 0,
            1 if clear_analysis_overview else 0,
        ),
    )
    if owner_id and analysis_overview_mtd is not None and analysis_cycle:
        db.execute(
            "UPDATE cost_accounts SET analysis_overview_mtd=?, analysis_cycle=? "
            "WHERE owner_id=? AND site=?",
            (analysis_overview_mtd, analysis_cycle, owner_id, site),
        )
    elif owner_id and clear_analysis_overview:
        db.execute(
            "UPDATE cost_accounts SET analysis_overview_mtd=NULL, analysis_cycle='' "
            "WHERE owner_id=? AND site=?",
            (owner_id, site),
        )


def record_account_overview(
    server: dict[str, Any],
    cycle: str,
    *,
    total: float,
    site: str = "",
    currency: str = "",
    servers: list[dict[str, Any]] | None = None,
) -> None:
    """统一写入入口：把官网月账单汇总（QueryBillOverview）同时落到 cost_accounts 与同账号所有 servers。

    供 billing.refresh_server（费用查询间隔）与 cost.refresh_account（每日/手动重新分析）共同调用，
    确保总览、实例卡片、实例抽屉、费用分析、费用曲线与保活/换班建议永远共用同一份已出值。
    """
    eff_site = repo.normalize_site(site or server.get("site"))
    key = account_key({**server, "site": eff_site})
    eff_cur = str(currency or "").strip() or ("USD" if eff_site == "international" else "CNY")
    val = round(float(total), 2)
    existing = db.query_one("SELECT owner_id, site FROM cost_accounts WHERE account_key=?", (key,))
    # 若之前因站点标错在旧站点 key 下存过 owner_id，自动继承以免站点纠正后缓存分裂
    alt_site = "international" if eff_site == "china" else "china"
    alt_key = account_key({**server, "site": alt_site})
    alt_existing = db.query_one("SELECT owner_id FROM cost_accounts WHERE account_key=?", (alt_key,))
    inherited_owner = str((alt_existing["owner_id"] if alt_existing else "") or "").strip()
    matched_keys = {key}
    if existing:
        owner = str(existing["owner_id"] or "").strip() or inherited_owner
        db.execute(
            "UPDATE cost_accounts SET overview_mtd=?, overview_cycle=?, "
            "site=CASE WHEN ?<>'' THEN ? ELSE site END, "
            "currency=CASE WHEN ?<>'' THEN ? ELSE currency END, "
            "owner_id=CASE WHEN owner_id='' AND ?<>'' THEN ? ELSE owner_id END "
            "WHERE account_key=?",
            (val, cycle, eff_site, eff_site, eff_cur, eff_cur, owner, owner, key),
        )
        if owner:
            db.execute(
                "UPDATE cost_accounts SET overview_mtd=?, overview_cycle=? "
                "WHERE owner_id=? AND site=?",
                (val, cycle, owner, eff_site),
            )
            for row in db.query(
                "SELECT account_key FROM cost_accounts WHERE owner_id=? AND site=?",
                (owner, eff_site),
            ):
                matched_keys.add(str(row["account_key"]))
    else:
        db.execute(
            "INSERT INTO cost_accounts(account_key, site, currency, fetched_at, last_day, error, error_at, owner_id, overview_mtd, overview_cycle) "
            "VALUES(?,?,?,0,'','',0,?,?,?)",
            (key, eff_site, eff_cur, inherited_owner, val, cycle),
        )
        if inherited_owner:
            for row in db.query(
                "SELECT account_key FROM cost_accounts WHERE owner_id=? AND site=?",
                (inherited_owner, eff_site),
            ):
                matched_keys.add(str(row["account_key"]))
    target_servers = servers if servers is not None else [
        s for s in repo.list_servers() if account_key(s) in matched_keys
    ]
    for srv in target_servers:
        db.execute(
            "UPDATE servers SET monthly_cost=?, billing_cycle=?, "
            "billing_currency=CASE WHEN ?<>'' THEN ? ELSE billing_currency END "
            "WHERE id=?",
            (val, cycle, eff_cur, eff_cur, int(srv["id"])),
        )


def _extract_owner(raw_rows: list[dict[str, Any]]) -> str:
    """从 BSS 日账单原始条目里取 OwnerID（阿里云账号 UID）；没有就返回空串。"""
    for item in raw_rows or []:
        if isinstance(item, dict):
            value = str(item.get("OwnerID") or item.get("OwnerId") or "").strip()
            if value:
                return value
    return ""


def _currency_of(key: str, rows_country: str = "") -> str:
    row = db.query_one(
        "SELECT currency FROM bill_daily WHERE account_key=? AND currency<>'' ORDER BY billing_date DESC LIMIT 1",
        (key,),
    )
    if row and row["currency"]:
        return str(row["currency"])
    return rows_country


def refresh_account(
    key: str,
    servers: list[dict[str, Any]],
    *,
    force: bool = False,
    now_ts: float | None = None,
    max_days: int | None = None,
) -> dict[str, Any]:
    """拉一个账号近 30 天 + 当天的日账单。

    - 缺的日期补齐；昨天每次重拉吃掉 T+1 修正，今天每次重拉拿最新已出账部分；
    - 单日失败不中断（继续拉后面的日期），失败日不写 cost_days，下次刷新会自动补；
    - 接口偶发返回空但本地已有缓存时保留已有缓存，避免一次抖动把整天账单清空。
    """
    config = repo.get_settings()
    if not billing.enabled(config):
        return {"account": key, "fetched": 0, "skipped": "billing_disabled"}
    if not servers:
        return {"account": key, "fetched": 0, "skipped": "no_server"}

    now = int(now_ts or time.time())
    state = db.query_one("SELECT * FROM cost_accounts WHERE account_key=?", (key,))
    state_dict = dict(state) if state else {}
    if not force and state_dict and now - int(state_dict.get("fetched_at") or 0) < _refresh_ttl(config):
        return {"account": key, "fetched": 0, "skipped": "ttl"}

    try:
        account = repo.get_server(int(servers[0]["id"]), decrypt_secret=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("费用分析读取实例凭据失败 account=%s: %s", key, exc)
        _save_state(key, site=str(state_dict.get("site") or ""), currency=str(state_dict.get("currency") or ""),
                    fetched_at=now, last_day=str(state_dict.get("last_day") or ""), error=str(exc), error_at=now,
                    owner_id=str(state_dict.get("owner_id") or ""))
        return {"account": key, "fetched": 0, "error": str(exc)}
    if not account or not account.get("secret_configured"):
        return {"account": key, "fetched": 0, "skipped": "no_secret"}

    today = _today(config)
    today_s = today.isoformat()
    yesterday_s = (today - dt.timedelta(days=1)).isoformat()
    days = _fetch_days(today)
    have = {
        str(r["day"])
        for r in db.query("SELECT day FROM cost_days WHERE account_key=? AND day>=?", (key, days[0]))
    }
    # 昨天与今天每次都重拉：昨天吃 T+1 修正，今天拿最新的部分日账本
    pending = [day for day in days if day not in have or day in (yesterday_s, today_s)]
    if max_days is not None and len(pending) > max_days:
        pending = pending[-max_days:]

    site = str(state_dict.get("site") or repo.normalize_site(account.get("site")))
    configured_site = repo.normalize_site(account.get("site"))
    currency = str(state_dict.get("currency") or "")
    last_day = str(state_dict.get("last_day") or "")
    owner_id = str(state_dict.get("owner_id") or "")
    fetched = 0
    errors: list[str] = []
    recent_daily_failed = False
    for day in pending:
        cached = db.query_one(
            "SELECT COUNT(*) AS n FROM bill_daily WHERE account_key=? AND billing_date=?",
            (key, day),
        )
        has_cached = bool(cached and int(cached["n"] or 0) > 0)
        try:
            raw_rows, detected_site = aliyun.get_account_bill_daily(account, day)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            if day in (yesterday_s, today_s):
                recent_daily_failed = True
            log.warning("费用分析拉取日账单失败 account=%s day=%s: %s", key, day, exc)
            continue
        if not raw_rows and has_cached:
            # 已有完整缓存时，空响应按瞬时抖动处理，不清空整天数据
            log.warning("费用分析日账单返回空，保留已有缓存 account=%s day=%s", key, day)
            continue
        if detected_site:
            site = detected_site
        detected_owner = _extract_owner(raw_rows)
        if detected_owner:
            owner_id = detected_owner
        rows = _normalize_rows(raw_rows)
        _store_day(key, day, rows, now)
        for row in rows:
            if row["currency"]:
                currency = row["currency"]
                break
        if not currency:
            currency = "USD" if site == "international" else "CNY"
        db.execute(
            "INSERT INTO cost_days(account_key, day, fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(account_key, day) DO UPDATE SET fetched_at=excluded.fetched_at",
            (key, day, now),
        )
        last_day = day
        fetched += 1

    error = errors[0] if errors else ""
    overview_mtd: float | None = None
    cur_cycle = billing.current_cycle(config)
    try:
        ov = aliyun.get_account_bill_overview(account, cur_cycle, force=True)
        overview_mtd = float(ov.get("total") or 0.0)
        if ov.get("site"):
            site = str(ov["site"])
        if ov.get("currency"):
            currency = str(ov["currency"])
    except Exception as exc:  # noqa: BLE001
        log.warning("费用分析拉取月账单汇总失败 account=%s: %s", key, exc)
    # 探测到站点与实例配置不一致时，同步纠正同 AK 实例站点并迁移 3 张账单表的 account_key，
    # 避免新旧 key 分裂导致已拉取的 31 天日账单缓存不可见或重复拉取。
    if site and site != configured_site:
        for srv in servers:
            if repo.normalize_site(srv.get("site")) != site:
                repo.update_server_site(int(srv["id"]), site)
        new_key = account_key({**servers[0], "site": site})
        if new_key != key:
            _migrate_account_key(key, new_key)
            key = new_key
    if not currency:
        currency = _currency_of(key) or ("USD" if site == "international" else "CNY")
    # 仅在昨日/今日日账单拉取完整且月汇总成功时更新 analysis_overview_mtd；
    # 若日账单已推进但月汇总失败，清空旧 analysis_overview_mtd 使其回退对齐最新日账单，防基线失步。
    can_anchor_overview = overview_mtd is not None and not recent_daily_failed
    clear_anchor = overview_mtd is None and fetched > 0 and not recent_daily_failed
    _save_state(
        key,
        site=site,
        currency=currency,
        fetched_at=now,
        last_day=last_day,
        error=error,
        error_at=now if error else 0,
        owner_id=owner_id,
        analysis_overview_mtd=round(float(overview_mtd), 2) if can_anchor_overview else None,
        analysis_cycle=cur_cycle if can_anchor_overview else "",
        clear_analysis_overview=clear_anchor,
    )
    if overview_mtd is not None:
        record_account_overview(
            account,
            cur_cycle,
            total=overview_mtd,
            site=site,
            currency=currency,
            servers=servers,
        )
    return {"account": key, "fetched": fetched, "error": error} if error else {"account": key, "fetched": fetched}


def _migrate_account_key(old_key: str, new_key: str) -> None:
    """站点自动纠偏导致 account_key 变更时，将 3 张账单表的缓存无缝迁至新 key。"""
    if not old_key or not new_key or old_key == new_key:
        return
    conn = db.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT OR REPLACE INTO bill_daily("
            "  account_key, billing_date, instance_id, billing_item, billing_item_code,"
            "  product_code, product_name, item_name, service_seconds, usage, pretax_amount,"
            "  currency, subscription_type, owner_id, updated_at"
            ") SELECT ?, billing_date, instance_id, billing_item, billing_item_code,"
            "  product_code, product_name, item_name, service_seconds, usage, pretax_amount,"
            "  currency, subscription_type, owner_id, updated_at "
            "FROM bill_daily WHERE account_key=?",
            (new_key, old_key),
        )
        conn.execute("DELETE FROM bill_daily WHERE account_key=?", (old_key,))
        conn.execute(
            "INSERT OR REPLACE INTO cost_days(account_key, day, fetched_at) "
            "SELECT ?, day, fetched_at FROM cost_days WHERE account_key=?",
            (new_key, old_key),
        )
        conn.execute("DELETE FROM cost_days WHERE account_key=?", (old_key,))
        conn.execute(
            "INSERT OR IGNORE INTO cost_accounts("
            "  account_key, site, currency, fetched_at, last_day, error, error_at, owner_id,"
            "  overview_mtd, overview_cycle, analysis_overview_mtd, analysis_cycle"
            ") SELECT ?, site, currency, fetched_at, last_day, error, error_at, owner_id,"
            "  overview_mtd, overview_cycle, analysis_overview_mtd, analysis_cycle "
            "FROM cost_accounts WHERE account_key=?",
            (new_key, old_key),
        )
        conn.execute("DELETE FROM cost_accounts WHERE account_key=?", (old_key,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def prune_orphan_accounts() -> None:
    """删除实例后清理已无任何纳管实例引用的孤儿账号账单缓存，防同 OwnerID 旧 AK 行污染汇总。"""
    servers = repo.list_servers()
    active_keys = {account_key(s) for s in servers}
    all_keys = {
        str(r["account_key"])
        for r in db.query("SELECT account_key FROM cost_accounts")
        if r["account_key"]
    }
    orphans = all_keys - active_keys
    if not orphans:
        return
    conn = db.connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for ok in orphans:
            conn.execute("DELETE FROM bill_daily WHERE account_key=?", (ok,))
            conn.execute("DELETE FROM cost_days WHERE account_key=?", (ok,))
            conn.execute("DELETE FROM cost_accounts WHERE account_key=?", (ok,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


_auto_fail_ts = 0.0
_AUTO_RETRY_COOLDOWN = 1800  # 定时分析全部失败后 30 分钟再重试，避免每分钟连打接口


def refresh_due(now_ts: float | None = None) -> int:
    """调度线程调用：每天到「全局参数设置」里的时刻自动在后台线程拉一次全套账单。

    - 后台线程异步执行，不阻塞 60 秒主对账循环；
    - 与手动「重新分析」共用运行互斥，避免并发写库冲突；
    - 全部账号失败时不写 cost_last_auto_day，冷却 30 分钟后重试。
    """
    global _auto_fail_ts
    config = repo.get_settings()
    if not billing.enabled(config):
        return 0
    now = float(now_ts or time.time())
    tz = _tz(config.get("timezone") or "Asia/Shanghai")
    local = dt.datetime.fromtimestamp(now, tz)
    hour, minute = (int(part) for part in _refresh_time(config).split(":"))
    if (local.hour, local.minute) < (hour, minute):
        return 0
    today = local.date().isoformat()
    if (repo.get_setting("cost_last_auto_day", "") or "") == today:
        return 0
    if _auto_fail_ts and now - _auto_fail_ts < _AUTO_RETRY_COOLDOWN:
        return 0
    with _refresh_lock:
        if _refresh_state.get("pending"):
            return 0
        _refresh_state.update(
            {"pending": True, "steps": [], "done": False, "error": False, "detail": ""}
        )

    def _run_auto() -> None:
        global _auto_fail_ts
        try:
            result = refresh_all(force=True, now_ts=now, source="auto")
            total = int(result.get("accounts") or 0)
            failed = int(result.get("failed_accounts") or 0)
            errs = result.get("errors") or []
            if total == 0 or failed < total:
                repo.set_settings({"cost_last_auto_day": today})
                _auto_fail_ts = 0.0
            else:
                _auto_fail_ts = time.time()
                log.warning(
                    "费用分析定时刷新全部账号失败，将在 30 分钟后重试：%s",
                    errs[0] if errs else "未知错误",
                )
        except Exception:  # noqa: BLE001
            _auto_fail_ts = time.time()
            log.exception("费用分析定时后台任务异常")
        finally:
            with _refresh_lock:
                _refresh_state["pending"] = False

    threading.Thread(target=_run_auto, name="cost-refresh-auto", daemon=True).start()
    return 1


_refresh_lock = threading.Lock()
_cost_over_lock = threading.Lock()
# 重新分析的内存进度：供费用页「重新分析」弹窗实时轮询展示；
# 手动点「重新分析」仅走弹窗不落事件，每日定时自动分析会同步写入一条完整步骤事件。
_refresh_state: dict[str, Any] = {
    "pending": False,
    "steps": [],
    "done": False,
    "error": False,
    "detail": "",
}


def _progress(text: str) -> None:
    """往重新分析的内存步骤追加一条，失败不影响分析本身。"""
    try:
        with _refresh_lock:
            _refresh_state["steps"].append({"ts": time.time(), "text": text})
    except Exception:  # noqa: BLE001
        log.exception("费用重新分析进度记录失败")


def start_refresh(*, source: str = "manual") -> dict[str, Any]:
    """在后台线程启动重新分析（费用页流程弹窗轮询进度用）；已在跑时复用当前状态。"""
    with _refresh_lock:
        if _refresh_state.get("pending"):
            return {"pending": True, "event_id": 0, "already": True}
        _refresh_state.update(
            {"pending": True, "steps": [], "done": False, "error": False, "detail": ""}
        )

    def _run() -> None:
        try:
            refresh_all(force=True, source=source)
        except Exception:  # noqa: BLE001
            log.exception("费用重新分析后台任务异常")
            with _refresh_lock:
                _refresh_state.update(
                    {
                        "pending": False,
                        "done": True,
                        "error": True,
                        "detail": "重新分析异常，请查看日志",
                    }
                )

    threading.Thread(target=_run, name="cost-refresh", daemon=True).start()
    return {"pending": True, "event_id": 0, "already": False}


def refresh_status() -> dict[str, Any]:
    """轮询重新分析进度：用内存状态拼出和事件同形的对象供弹窗渲染（不落库、不进事件列表）。"""
    with _refresh_lock:
        pending = bool(_refresh_state.get("pending"))
        steps = list(_refresh_state.get("steps") or [])
        done = bool(_refresh_state.get("done"))
        error = bool(_refresh_state.get("error"))
        detail = str(_refresh_state.get("detail") or "")
    if not pending and not done and not steps:
        return {"pending": False, "event": None}
    event = {
        "id": 0,
        "kind": "cost",
        "title": "",
        "detail": detail,
        "status": "running" if pending else ("error" if error else "done"),
        "level": "error" if error else "info",
        "progress": steps,
    }
    return {"pending": pending, "event": event}


def _parse_fx_payload(source: str, payload: dict[str, Any]) -> float | None:
    rate: Any = None
    if source in ("open.er-api.com", "frankfurter.app"):
        rates = payload.get("rates")
        if isinstance(rates, dict):
            rate = rates.get("CNY")
    elif source == "currency-api":
        usd = payload.get("usd")
        if isinstance(usd, dict):
            rate = usd.get("cny")
    val = _f(rate)
    if 4.0 <= val <= 12.0:
        return round(val, 4)
    return None


def refresh_fx_rate(timeout: float = 5.0) -> dict[str, Any]:
    """从公开免密钥汇率接口同步实时 USD→CNY 汇率并缓存到 SQLite。"""
    global _fx_last_attempt
    if settings.DRY_RUN:
        cached = get_fx_rate(repo.get_settings(), lazy_fetch=False)
        return {**cached, "ok": False}
    _fx_last_attempt = time.time()
    for source, url in _FX_PROVIDERS:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "CDT-Management/1.8"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict):
                rate = _parse_fx_payload(source, data)
                if rate is not None:
                    now_i = int(time.time())
                    repo.set_settings(
                        {
                            FX_RATE_KEY: f"{rate:.4f}",
                            FX_UPDATED_KEY: str(now_i),
                            FX_SOURCE_KEY: source,
                        }
                    )
                    log.info("已同步实时美元汇率: 1 USD = %.4f CNY (%s)", rate, source)
                    return {"usd_cny": rate, "updated_at": now_i, "source": source, "ok": True}
        except Exception as exc:  # noqa: BLE001
            log.debug("汇率接口 %s 请求失败: %s", source, exc)
    cached = get_fx_rate(repo.get_settings(), lazy_fetch=False)
    return {**cached, "ok": False}


def get_fx_rate(config: dict[str, Any] | None = None, *, lazy_fetch: bool = True) -> dict[str, Any]:
    """读取已缓存的 USD→CNY 汇率；首次使用或超 24h 时异步拉取一次，不阻塞请求。"""
    global _fx_last_attempt
    cfg = config if config is not None else repo.get_settings()
    rate = _f(cfg.get(FX_RATE_KEY))
    updated_at = int(_f(cfg.get(FX_UPDATED_KEY)))
    source = str(cfg.get(FX_SOURCE_KEY) or "")
    valid = 4.0 <= rate <= 12.0
    now = time.time()
    if (
        lazy_fetch
        and not settings.DRY_RUN
        and billing.enabled(cfg)
        and (not valid or updated_at <= 0 or now - updated_at > 86400)
    ):
        with _fx_boot_lock:
            if now - _fx_last_attempt >= 600:
                _fx_last_attempt = now
                threading.Thread(
                    target=refresh_fx_rate,
                    name="cost-fx-refresh",
                    daemon=True,
                ).start()
    return {
        "usd_cny": round(rate, 4) if valid else DEFAULT_USD_CNY,
        "updated_at": updated_at if valid else 0,
        "source": source if valid else "fallback",
    }


def refresh_all(
    *,
    force: bool = True,
    now_ts: float | None = None,
    max_days: int | None = None,
    source: str = "manual",
) -> dict[str, Any]:
    """重新分析入口：强制立即补拉所有有凭据账号的缺失日期。

    - 手动「重新分析」（source="manual"）：只弹实时进度弹窗（步骤记在内存 _refresh_state），不刷事件列表；
    - 每日定时分析（source="auto"）：静默执行，同时写入一条「每日费用自动分析」事件，
      展开后的步骤进度与手动「重新分析」弹窗逐行一致，方便事后回看每日拉账、汇率与地域同步记录。
    """
    from . import messages

    is_auto = source == "auto"
    auto_event_id = 0
    if is_auto:
        try:
            auto_event_id = repo.add_event(
                "cost",
                messages.ev("每日费用自动分析中"),
                "正在增量拉取账号账单并刷新预测…",
                status="running",
            )
        except Exception:  # noqa: BLE001 - 事件落库失败绝不阻断定时费用分析
            auto_event_id = 0

    # 无论手动还是定时都写入内存进度，避免定时执行期间用户点「重新分析」看到空白弹窗；
    # 定时模式同步写入事件进度时间线，与手动弹窗展示完全一致。
    def _step(text: str) -> None:
        _progress(text)
        if auto_event_id:
            try:
                repo.add_event_progress(auto_event_id, text)
            except Exception:  # noqa: BLE001
                pass

    cfg = repo.get_settings()
    if not billing.enabled(cfg):
        _step("费用分析总开关已关闭，已跳过拉取")
        with _refresh_lock:
            _refresh_state.update(
                {"detail": "费用分析已关闭", "error": True, "done": True, "pending": False}
            )
        if auto_event_id:
            repo.update_event(auto_event_id, title=messages.ev("每日费用自动分析已跳过"), level="info")
            repo.finish_event(auto_event_id, "done", "已跳过 / 费用分析总开关已关闭")
        return {
            "accounts": 0,
            "failed_accounts": 0,
            "fetched_days": 0,
            "errors": ["费用分析已关闭"],
            "skipped": "billing_disabled",
            "event_id": auto_event_id,
        }

    accounts = _accounts_by_key(repo.list_servers())
    fetched_days = 0
    errors: list[str] = []
    ok_accounts = 0
    price_days = _price_days(cfg)
    result: dict[str, Any] = {"accounts": len(accounts), "fetched_days": 0, "errors": []}
    try:
        if accounts:
            _step(
                f"开始增量拉取 {len(accounts)} 个账号账单"
                f"（仅更新昨日/今日及缺口，已缓存历史自动复用 · 截取近 {price_days} 天算单价）"
            )
        else:
            _step("还没有已配置凭据的实例")
        for key, servers in accounts.items():
            try:
                item = refresh_account(key, servers, force=force, now_ts=now_ts, max_days=max_days)
                fetched_days += int(item.get("fetched") or 0)
                if item.get("error"):
                    errors.append(str(item["error"]))
                else:
                    ok_accounts += 1
            except Exception as exc:  # noqa: BLE001
                log.exception("费用分析重新分析失败 account=%s", key)
                errors.append(str(exc))
        result = {
            "accounts": len(accounts),
            "failed_accounts": len(errors),
            "fetched_days": fetched_days,
            "errors": errors[:3],
        }
        if accounts:
            if errors:
                _step(
                    f"拉取完成：{ok_accounts}/{len(accounts)} 个账号成功，共增量拉取 {fetched_days} 天日账单"
                    f"（已缓存历史自动复用 · 截取近 {price_days} 天分析）"
                )
            else:
                _step(
                    f"拉取成功：{len(accounts)} 个账号共增量拉取 {fetched_days} 天日账单"
                    f"（已缓存历史自动复用 · 截取近 {price_days} 天分析）"
                )
        fx_res = refresh_fx_rate()
        if fx_res.get("ok"):
            _step(
                f"已同步实时汇率：1 USD = ¥{fx_res['usd_cny']:.2f}（{fx_res['source']}）"
            )
        try:
            from . import regions as _regions

            reg_res = _regions.refresh_all()
            if reg_res.get("ok"):
                parts = []
                if "china" in reg_res["counts"]:
                    parts.append(f"中国站 {reg_res['counts']['china']} 个")
                if "international" in reg_res["counts"]:
                    parts.append(f"国际站 {reg_res['counts']['international']} 个")
                if parts:
                    _step(f"已同步阿里云地域对照表（{' · '.join(parts)}）")
        except Exception:  # noqa: BLE001 - 地域同步失败绝不影响费用主流程
            log.exception("同步阿里云地域对照表异常")
        _step("分析中…")
        snap_data: dict[str, Any] | None = None
        try:
            snap_data = snapshot(now_ts=now_ts)
        except Exception:  # noqa: BLE001
            log.exception("费用画像分析失败")
            errors.append("画像分析失败")
            result = {
                "accounts": len(accounts),
                "failed_accounts": len(errors),
                "fetched_days": fetched_days,
                "errors": errors[:3],
            }
        if snap_data is not None:
            try:
                alert_res = check_cost_over_alerts(snap_data, cfg)
                triggered = int(alert_res.get("triggered") or 0)
                if triggered > 0:
                    _step(f"检测到 {triggered} 项费用超出目标上限，已记录告警事件")
            except Exception:  # noqa: BLE001 - 费用超限提醒失败绝不影响费用主流程
                log.exception("检查费用目标超限提醒异常")
        _step("分析完毕")
        if errors:
            _step(f"失败 {len(errors)} 个账号：{errors[0]}")
        else:
            _step("「费用分析」模块实例费用预测已刷新")
        lines = [
            f"账号 {len(accounts)} 个 · 本次增量拉取 {fetched_days} 天日账单"
            f"（历史已缓存复用，截取近 {price_days} 天分析）"
        ]
        if errors:
            lines.append(f"失败 {len(errors)} 个账号：{errors[0]}")
        elif not accounts:
            lines.append("还没有已配置凭据的实例")
        else:
            lines.append("全部账号拉取成功")
        all_failed = bool(accounts) and ok_accounts == 0
        with _refresh_lock:
            _refresh_state.update(
                {"detail": "\n".join(lines), "error": all_failed, "done": True}
            )
        if auto_event_id:
            if all_failed:
                repo.update_event(auto_event_id, title=messages.ev("每日费用自动分析失败"), level="error")
                repo.finish_event(auto_event_id, "error", f"失败 / {errors[0] if errors else '账单拉取失败'}")
            elif errors:
                repo.update_event(auto_event_id, title=messages.ev("每日费用自动分析完成（部分失败）"), level="warning")
                repo.finish_event(
                    auto_event_id,
                    "done",
                    f"已完成 / {ok_accounts}/{len(accounts)} 账号成功 · 增量拉取 {fetched_days} 天（近 {price_days} 天单价）",
                )
            elif not accounts:
                repo.update_event(auto_event_id, title=messages.ev("每日费用自动分析完成"), level="info")
                repo.finish_event(auto_event_id, "done", "已完成 / 还没有已配置凭据的实例")
            else:
                repo.update_event(auto_event_id, title=messages.ev("每日费用自动分析完成"), level="info")
                repo.finish_event(
                    auto_event_id,
                    "done",
                    f"已完成 / {len(accounts)} 个账号 · 增量拉取 {fetched_days} 天（近 {price_days} 天单价）",
                )
    except Exception:  # noqa: BLE001 - 进度/分析失败不能影响接口返回
        log.exception("费用重新分析异常")
        with _refresh_lock:
            _refresh_state.update(
                {"detail": "重新分析异常，请查看日志", "error": True, "done": True}
            )
        if auto_event_id:
            try:
                repo.add_event_progress(auto_event_id, "重新分析异常，请查看日志")
                repo.update_event(auto_event_id, title=messages.ev("每日费用自动分析失败"), level="error")
                repo.finish_event(auto_event_id, "error", "失败 / 重新分析异常，请查看日志")
            except Exception:  # noqa: BLE001
                pass
    finally:
        with _refresh_lock:
            _refresh_state["pending"] = False
    result["event_id"] = auto_event_id
    return result


# --------------------------------------------------------------------------
# 画像
# --------------------------------------------------------------------------

def _window_rows(keys: set[str], days: list[str]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    if not days:
        return {key: [] for key in keys}
    for key in keys:
        rows = db.query(
            "SELECT * FROM bill_daily WHERE account_key=? AND billing_date>=? AND billing_date<=? "
            "ORDER BY billing_date",
            (key, days[0], days[-1]),
        )
        out[key] = [dict(row) for row in rows]
    return out


def _currency_from_rows(rows: list[dict[str, Any]]) -> str:
    for row in reversed(rows):
        if row.get("currency"):
            return str(row["currency"])
    return ""


def _site_currency(key: str, state: dict[str, Any] | None, rows: list[dict[str, Any]], fallback_site: str) -> tuple[str, str]:
    site = str((state or {}).get("site") or fallback_site or "china")
    currency = str((state or {}).get("currency") or _currency_from_rows(rows) or "")
    if not currency:
        currency = "USD" if site == "international" else "CNY"
    return site, currency


def _empty_profile() -> dict[str, Any]:
    return {
        "month_to_date": None,
        "projected_month": None,
        "compute_month_to_date": None,
        "fixed_month_to_date": None,
        "open_hourly": None,
        "open_hourly_p90": None,
        "idle_hourly": None,
        "idle_hourly_p90": None,
        "fixed_hourly": 0.0,
        "fixed_items": [],
        "avg_daily_hours": None,
        "days_observed": 0,
        "price_days_used": 0,
        "price_fallback": False,
        "open_days_used": 0,
        "idle_days_used": 0,
        "last_day": "",
        "source": "none",
        "remaining_open_hours": None,
        "remaining_idle_hours": None,
        "ledger_cutoff_hours": None,
        "today_billed": False,
        "today_compute_hours": 0.0,
        "unbilled_gap_days": 0,
        "ledger_status": "no_data",
        "remaining_days": 0,
        "hosting_mode": "none",
        "hosting_window_hours": 24.0,
        "charge_type": "",
        "is_prepaid": False,
        "prepaid_month_to_date": 0.0,
    }


def _hhmm_minutes(value: Any) -> int:
    text = str(value or "").strip()
    if not repo.is_hhmm(text):
        return -1
    hour, minute = text.split(":")
    return int(hour) * 60 + int(minute)


def _keepalive_window_hours(item: dict[str, Any]) -> float:
    """单机保活每日运行时长：不填 / 起止相同 = 全天 24h；跨午夜按循环算。"""
    start = _hhmm_minutes(item.get("start_time"))
    end = _hhmm_minutes(item.get("end_time"))
    if start < 0 or end < 0 or start == end:
        return 24.0
    span = end - start if end > start else 1440 - start + end
    return span / 60.0


def _group_window_hours(group: dict[str, Any]) -> float:
    """换班组组级运行窗口每日时长（一月一轮用）：00:00/00:00 = 全天，终点 00:00 = 到 24:00。"""
    start = _hhmm_minutes(group.get("window_start") or "00:00")
    end = _hhmm_minutes(group.get("window_end") or "00:00")
    if start < 0:
        start = 0
    if end < 0:
        end = 0
    if start == 0 and end == 0:
        return 24.0
    if end == 0:
        end = 1440
    span = end - start if end >= start else 1440 - start + end
    return max(0.0, span / 60.0)


def _member_day_hours(member: dict[str, Any]) -> float:
    """一天一轮成员的每日当班时长：优先按起止时刻算，老数据回退 hours。"""
    start = _hhmm_minutes(member.get("start_time"))
    end = _hhmm_minutes(member.get("end_time"))
    if start >= 0 and end >= 0:
        span = end - start if end > start else 1440 - start + end
        return span / 60.0
    try:
        return max(0.0, float(member.get("hours") or 0))
    except (TypeError, ValueError):
        return 0.0


def _seg_hours(segs: list[tuple[float, float]]) -> float:
    return sum(max(0.0, float(b) - float(a)) for a, b in segs)


def _window_parts(
    start: int, end: int, *, group: bool = False
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """把一个每日运行窗口拆成 (当天时段, 溢出到下一天 0 点的时段)，小时单位、[0,24]。

    group=True 走一月一轮组级窗口口径：00:00/00:00 = 全天，终点 00:00 = 到 24:00，
    起止相同（非 0 点）= 0 小时；否则走单机保活/一天一轮口径：起止相同/非法 = 全天。
    """
    if group:
        if start < 0:
            start = 0
        if end < 0:
            end = 0
        if start == 0 and end == 0:
            return [(0.0, 24.0)], []
        if end == 0:
            end = 1440
        if start == end:
            return [], []
    else:
        if start < 0 or end < 0 or start == end:
            return [(0.0, 24.0)], []
        if end == 0 and start > 0:
            end = 1440
    if start < end:
        return [(start / 60.0, end / 60.0)], []
    same: list[tuple[float, float]] = [(start / 60.0, 24.0)] if start < 1440 else []
    spill: list[tuple[float, float]] = [(0.0, end / 60.0)] if end > 0 else []
    return same, spill


def _keepalive_parts(item: dict[str, Any]) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    return _window_parts(_hhmm_minutes(item.get("start_time")), _hhmm_minutes(item.get("end_time")))


def _member_parts(member: dict[str, Any]) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    start = _hhmm_minutes(member.get("start_time"))
    end = _hhmm_minutes(member.get("end_time"))
    if start < 0 or end < 0:
        # 老数据只有 hours、没有钟点：从 0 点起近似放置（不再跨午夜）
        hours = max(0.0, min(24.0, _member_day_hours(member)))
        return ([(0.0, hours)] if hours > 0 else []), []
    return _window_parts(start, end)


def _group_parts(group: dict[str, Any]) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    return _window_parts(
        _hhmm_minutes(group.get("window_start") or "00:00"),
        _hhmm_minutes(group.get("window_end") or "00:00"),
        group=True,
    )


def _calendar_segments(
    *,
    active,
    same: list[tuple[float, float]],
    spill: list[tuple[float, float]],
    month_days: int,
    prev_month_last: int,
) -> dict[int, list[tuple[float, float]]]:
    """把「排班日 D 的窗口」铺到自然日上，跨午夜窗口的次日凌晨归 D 日那段。

    active(day, days_in_that_month) 判断某个排班日是否开机。这样一月一轮的起止日
    边界 + 跨午夜窗口不会把边界日的凌晨错算给新成员/漏给旧成员。
    """
    out: dict[int, list[tuple[float, float]]] = {day: [] for day in range(1, month_days + 1)}

    def _add(day: int, segs: list[tuple[float, float]]) -> None:
        if 1 <= day <= month_days and segs:
            out[day].extend(segs)

    # 上个月最后一天的跨午夜溢出会落在本月 1 号凌晨
    if spill and active(prev_month_last, prev_month_last):
        _add(1, spill)
    for day in range(1, month_days + 1):
        if not active(day, month_days):
            continue
        _add(day, same)
        if spill:
            _add(day + 1, spill)
    for day in out:
        out[day] = sorted(out[day])
    return out


def _hosting_plan(
    servers: list[dict[str, Any]], today: dt.date, month_days: int
) -> dict[int, dict[str, Any]]:
    """按当前托管配置生成到月底的每天运行时段。

    返回每台实例：
    - segments_by_day: 当月 1..month_days 每个自然日的当班时段 [(起,止), ...]（小时，[0,24]）；
    - today_open_hours: 今天整天的当班时长（跨午夜也能准确算今天剩多少）；
    - future_open_hours: 明天到月末的当班总时长；
    - open_hours / open_days / window_hours: 兼容旧字段（今天+未来）。
    优先级：启用的换班组 > 启用的均衡组 > 启用的单机保活 > 未托管（按 24h/天）。
    """
    days_left = list(range(today.day, month_days + 1))
    future_days = max(0, month_days - today.day)
    day_count = len(days_left)
    out: dict[int, dict[str, Any]] = {}
    assigned: set[int] = set()
    full_day: list[tuple[float, float]] = [(0.0, 24.0)]
    prev_month_last = (dt.date(today.year, today.month, 1) - dt.timedelta(days=1)).day

    def _put(
        sid: int,
        *,
        mode: str,
        cycle: str,
        segments_by_day: dict[int, list[tuple[float, float]]],
        window_hours: float,
    ) -> None:
        today_open = _seg_hours(segments_by_day.get(today.day) or [])
        future_open = sum(
            _seg_hours(segments_by_day.get(day) or [])
            for day in range(today.day + 1, month_days + 1)
        )
        open_hours = sum(_seg_hours(segments_by_day.get(day) or []) for day in days_left)
        open_days = sum(
            1 for day in days_left if _seg_hours(segments_by_day.get(day) or []) > 1e-9
        )
        out[sid] = {
            "mode": mode,
            "cycle": cycle,
            "open_hours": round(open_hours, 2),
            "open_days": open_days,
            "days_left": day_count,
            "window_hours": window_hours,
            "today_open_hours": round(today_open, 4),
            "future_open_hours": round(future_open, 4),
            "future_days": future_days,
            "segments_by_day": segments_by_day,
        }
        assigned.add(sid)

    for group in repo.list_groups():
        if not int(group.get("enabled") or 0):
            continue
        members = [
            member
            for member in (group.get("members") or [])
            if int(member.get("enabled") or 0) and int(member.get("server_id") or 0)
        ]
        if not members:
            continue
        if str(group.get("cycle") or "day") == "month":
            window_hours = _group_window_hours(group)
            same, spill = _group_parts(group)
            for member in members:
                sid = int(member["server_id"])
                if sid in assigned:
                    continue
                try:
                    start_day = int(member.get("start_day") or 0)
                    end_day = int(member.get("end_day") or 0)
                except (TypeError, ValueError):
                    start_day = end_day = 0
                dated = 1 <= start_day <= end_day

                def _active(day: int, total_days: int, _s=start_day, _e=end_day, _dated=dated) -> bool:
                    return (not _dated) or (_s <= day <= min(_e, total_days))

                segments_by_day = _calendar_segments(
                    active=_active,
                    same=same,
                    spill=spill,
                    month_days=month_days,
                    prev_month_last=prev_month_last,
                )
                _put(
                    sid,
                    mode="shift",
                    cycle="month",
                    segments_by_day=segments_by_day,
                    window_hours=window_hours,
                )
        else:
            for member in members:
                sid = int(member["server_id"])
                if sid in assigned:
                    continue
                hours = _member_day_hours(member)
                same, spill = _member_parts(member)
                segments_by_day = _calendar_segments(
                    active=lambda _day, _total: True,
                    same=same,
                    spill=spill,
                    month_days=month_days,
                    prev_month_last=prev_month_last,
                )
                _put(
                    sid,
                    mode="shift",
                    cycle="day",
                    segments_by_day=segments_by_day,
                    window_hours=hours,
                )

    for group in repo.list_balance_groups():
        if not int(group.get("enabled") or 0):
            continue
        for member in group.get("members") or []:
            if not int(member.get("enabled") or 0):
                continue
            sid = int(member.get("server_id") or 0)
            if not sid or sid in assigned:
                continue
            _put(
                sid,
                mode="balance",
                cycle="",
                segments_by_day={
                    day: list(full_day) for day in range(1, month_days + 1)
                },
                window_hours=24.0,
            )

    for sid, schedule in repo.keepalive_schedules().items():
        if sid in assigned or not int(schedule.get("enabled") or 0):
            continue
        window_hours = _keepalive_window_hours(schedule)
        same, spill = _keepalive_parts(schedule)
        try:
            start_day = int(schedule.get("start_day") or 0)
            end_day = int(schedule.get("end_day") or 0)
        except (TypeError, ValueError):
            start_day = end_day = 0
        dated = 1 <= start_day <= end_day <= 31

        def _active_keep(day: int, total_days: int, _s=start_day, _e=end_day, _dated=dated) -> bool:
            return (not _dated) or (_s <= day <= min(_e, total_days))

        segments_by_day = _calendar_segments(
            active=_active_keep,
            same=same,
            spill=spill,
            month_days=month_days,
            prev_month_last=prev_month_last,
        )
        _put(
            sid,
            mode="keepalive",
            cycle="",
            segments_by_day=segments_by_day,
            window_hours=window_hours,
        )

    for server in servers:
        sid = int(server["id"])
        if sid in assigned:
            continue
        _put(
            sid,
            mode="none",
            cycle="",
            segments_by_day={
                day: list(full_day) for day in range(1, month_days + 1)
            },
            window_hours=24.0,
        )
    return out


def _fixed_seconds_by_day(rows: list[dict[str, Any]]) -> dict[str, float]:
    """每个账单日按量非计算项已计费秒数（近似账本截至时刻）。

    只取按量（PayAsYouGo）非计算项的最大 ServicePeriod：
    - 完整历史日：系统盘/快照等持续计费项恒为 86400，不会被 CDT 流量行（仅记录有流量时段，
      例如 46800s/61200s）误判成部分日；
    - 当天部分日：系统盘/镜像按小时累计到账本截至时刻（如 43200s/46800s），最大值即截至时刻；
    - 彻底跳过包年包月（Subscription）行，避免把包年订单的 ServicePeriod（如 5 年）错当秒数。
    """
    payg: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        if is_compute(row) or is_non_recurring_row(row):
            continue
        seconds = _f(row.get("service_seconds"))
        if seconds <= 0:
            continue
        day = str(row.get("billing_date") or "")
        if not day:
            continue
        payg[day].append(seconds)
    return {day: max(values) for day, values in payg.items() if values}


def _unbilled_gap_day_nums(last_observed_s: str, today: dt.date) -> list[int]:
    """返回本月 1 号到昨天之间、晚于最近账单日且整天缺失的日期号列表。

    只补 last_observed 之后到今天之前的断档天（例如面板离线或拉账失败导致缺 1-2 天，
    或跨月后尚未拉取本月前几天）；不会错误回填新购实例创建前的日子。
    """
    if not last_observed_s or last_observed_s >= today.isoformat():
        return []
    try:
        last_d = dt.date.fromisoformat(last_observed_s)
    except ValueError:
        return []
    month_start = dt.date(today.year, today.month, 1)
    cur = max(month_start, last_d + dt.timedelta(days=1))
    out: list[int] = []
    while cur < today:
        out.append(cur.day)
        cur += dt.timedelta(days=1)
    return out


def _analysis_anchor_day(
    state: dict[str, Any] | None,
    today: dt.date,
    cycle: str,
    tz: dt.tzinfo,
) -> dt.date:
    """上次费用分析（定时 / 手动）的锚定自然日（限当月且早于今天）。

    00:00–定时分析前跨日窗口保持单价样本窗口稳定不跳动；
    跨自然月（1 号 0 点）自动切回新月 today 归零重算。
    """
    fetched_at = int((state or {}).get("fetched_at") or 0)
    if fetched_at <= 0:
        return today
    try:
        anchor = dt.datetime.fromtimestamp(fetched_at, tz).date()
    except (OverflowError, OSError, ValueError):
        return today
    if anchor.strftime("%Y-%m") == cycle and anchor < today:
        return anchor
    return today


def _profile(
    server: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    today: dt.date,
    cycle: str,
    month_days: int,
    price_days: int = DEFAULT_PRICE_DAYS,
    hosting: dict[str, Any] | None = None,
    now_hours: float | None = None,
    rate_today: dt.date | None = None,
) -> dict[str, Any]:
    """实例费用画像：单价只用完整日算，预测按当天已出账账本 + 剩余时段算。

    - 完整日 = 早于今天且非计算项 ServicePeriod 满 24h（当天部分日不参与单价样本）；
    - 已出账 MTD 含当天部分日已出金额（BSS 当日账本截至时刻前的费用）；
    - 剩余计算小时 = 各未出全日期运行时段在账本截至时刻之后的部分 + 明天到月末的运行时段；
    - 剩余固定小时 = 各未出全日期 24h - 账本截至时刻 + 明天到月末每天 24h；
    - 普通停机照收规格费：剩余计算小时 = 全部剩余时间；节省停机：只算运行时段。
    BSS 账本截至时刻从当天非计算项 ServicePeriod 反推（如 20h），所以今天任意时刻
    （或跨 0 点还没刷新）重新分析，已出 + 剩余 合计不变，不会重复或漏算当天。
    """
    inst_id = str(server.get("instance_id") or "")
    inst_rows = [row for row in rows if str(row.get("instance_id") or "") == inst_id]
    is_prepaid = _is_prepaid_instance(server, inst_rows)
    charge_type = str(server.get("charge_type") or "").strip() or ("PrePaid" if is_prepaid else "")
    today_s = today.isoformat()
    remaining_days = max(0, month_days - today.day + 1)
    remaining_total = remaining_days * 24.0
    hosting = hosting or {
        "mode": "none",
        "open_hours": remaining_total,
        "window_hours": 24.0,
    }
    hosting_open = min(remaining_total, max(0.0, float(hosting.get("open_hours") or 0.0)))
    hosting_idle = max(0.0, remaining_total - hosting_open)
    if not inst_rows:
        empty = _empty_profile()
        empty.update(
            {
                "remaining_open_hours": 0.0 if is_prepaid else round(hosting_open, 2),
                "remaining_idle_hours": 0.0 if is_prepaid else round(hosting_idle, 2),
                "remaining_days": remaining_days,
                "hosting_mode": str(hosting.get("mode") or "none"),
                "hosting_window_hours": float(hosting.get("window_hours") or 24.0),
                "charge_type": charge_type,
                "is_prepaid": is_prepaid,
                "ledger_status": "prepaid" if is_prepaid else "no_data",
                "source": "prepaid" if is_prepaid else "none",
            }
        )
        return empty

    # 本月已出（MTD）汇总全部行（含包年包月一次性新购/续费），与官网月账单严格一致；
    # 小时单价与剩余时段预测只使用按量（PayAsYouGo）行，绝不把一次性预付订单乘以剩余小时。
    mtd_rows = [
        row
        for row in inst_rows
        if str(row["billing_date"]).startswith(cycle) and str(row["billing_date"]) <= today_s
    ]
    mtd = sum(_f(row.get("pretax_amount")) for row in mtd_rows)
    prepaid_mtd = max(
        0.0,
        sum(_f(row.get("pretax_amount")) for row in mtd_rows if is_subscription_row(row)),
    )
    compute_mtd = sum(
        _f(row.get("pretax_amount"))
        for row in mtd_rows
        if is_compute(row) and not is_non_recurring_row(row)
    )
    fixed_mtd = mtd - compute_mtd

    payg_rows = [row for row in inst_rows if not is_non_recurring_row(row)]
    all_observed_days = sorted({str(row["billing_date"]) for row in inst_rows if row.get("billing_date")})
    if not payg_rows:
        # 纯包年包月订单或仅有一次性退款/调账行（无任何按量扣费行）：已出即本月全部费用，月末预测 = 已出
        last_day_s = all_observed_days[-1] if all_observed_days else ""
        return {
            "month_to_date": round(mtd, 6),
            "projected_month": round(mtd, 6),
            "compute_month_to_date": 0.0,
            "fixed_month_to_date": round(mtd, 6),
            "fixed_hourly": 0.0,
            "fixed_items": [],
            "open_hourly": None,
            "open_hourly_p90": None,
            "idle_hourly": 0.0,
            "idle_hourly_p90": 0.0,
            "avg_daily_hours": 0.0,
            "days_observed": len(all_observed_days),
            "price_days_used": 0,
            "price_fallback": False,
            "open_days_used": 0,
            "idle_days_used": 0,
            "last_day": last_day_s,
            "source": "prepaid" if is_prepaid else "measured",
            "remaining_open_hours": 0.0,
            "remaining_idle_hours": 0.0,
            "ledger_cutoff_hours": 0.0,
            "today_billed": today_s in all_observed_days,
            "today_compute_hours": 0.0,
            "unbilled_gap_days": 0,
            "ledger_status": "prepaid" if is_prepaid else "today_complete",
            "remaining_days": remaining_days,
            "hosting_mode": str(hosting.get("mode") or "none"),
            "hosting_window_hours": float(hosting.get("window_hours") or 24.0),
            "charge_type": charge_type or ("PrePaid" if is_prepaid else ""),
            "is_prepaid": is_prepaid,
            "prepaid_month_to_date": round(prepaid_mtd, 6),
        }

    fixed_seconds = _fixed_seconds_by_day(payg_rows)
    has_fixed_history = bool(fixed_seconds)

    daily: dict[str, dict[str, float]] = {}
    for row in payg_rows:
        day = str(row["billing_date"])
        slot = daily.setdefault(
            day,
            {"hours": 0.0, "compute_pay": 0.0, "other_pay": 0.0, "total_pay": 0.0, "fixed_seconds": 0.0},
        )
        pay = _f(row.get("pretax_amount"))
        slot["total_pay"] += pay
        if is_compute(row):
            slot["hours"] += _f(row.get("service_seconds")) / 3600.0
            slot["compute_pay"] += pay
        else:
            slot["other_pay"] += pay
    for day, slot in daily.items():
        slot["fixed_seconds"] = fixed_seconds.get(day, 0.0)

    anchor_date = rate_today or today
    rate_today_s = anchor_date.isoformat()
    yesterday_s = (anchor_date - dt.timedelta(days=1)).isoformat()
    # 仅有持续 24h 固定项（至少存在满 24h 历史日且非纯流量包年机）时，才用 fixed_seconds 判定部分日
    has_continuous_fixed = (not is_prepaid) and any(sp >= 86340.0 for sp in fixed_seconds.values())

    def _is_complete_day(day: str) -> bool:
        if day >= rate_today_s:
            return False  # 当天（及跨 0 点未刷新前的上次分析日）始终按部分日处理，避免跨午夜单价样本漂移
        if day < yesterday_s:
            return True  # 早于昨日的历史日均已 T+1 封账（如新购首日不满 24h），不得再当未出全部分日反复补算
        if not has_continuous_fixed:
            return True
        return daily.get(day, {}).get("fixed_seconds", 0.0) >= 86340.0

    def _elapsed_hours(day: str) -> float:
        info = daily.get(day) or {}
        sp = float(info.get("fixed_seconds") or 0.0)
        if day < yesterday_s:
            # 历史封账日：新购首日若确有持续盘秒数仍按 24h（或稀疏按量流量行按全天 24h 摊销防放大 24 倍）
            return 24.0
        if has_continuous_fixed and sp > 0:
            return max(1e-6, min(24.0, sp / 3600.0))
        if day == today_s:
            return max(1e-6, min(24.0, float(now_hours if now_hours is not None else 24.0)))
        return 24.0

    observed_days = sorted(daily)
    complete_days = [d for d in observed_days if _is_complete_day(d)]
    # 单价样本优先只用完整日；只有当天部分日（新实例第一天）时才退而用部分日估单价
    rate_days = complete_days if complete_days else observed_days
    recent = rate_days[-max(1, price_days):]
    used_n = len(recent)
    fallback = False

    # ---- 固定项小时费：按各天账本截至小时折算，完整日/部分日都能得到真实的小时摊销 ----
    fixed_hourly = 0.0
    fixed_item_daily: dict[str, float] = {}
    if used_n:
        day_elapsed: dict[str, float] = {}
        hourly_values: list[float] = []
        for day in recent:
            elapsed = _elapsed_hours(day)
            day_elapsed[day] = elapsed
            hourly_values.append(daily[day]["other_pay"] / elapsed)
        fixed_hourly = sum(hourly_values) / len(hourly_values)
        recent_set = set(recent)
        for row in payg_rows:
            day = str(row["billing_date"])
            if day in recent_set and not is_compute(row):
                label = str(row.get("billing_item") or row.get("item_name") or "").strip() or "其他费用"
                scale = 24.0 / day_elapsed[day]
                fixed_item_daily[label] = fixed_item_daily.get(label, 0.0) + _f(row.get("pretax_amount")) * scale
    fixed_items = [
        {"name": name, "daily": round(total / used_n, 6)}
        for name, total in sorted(fixed_item_daily.items(), key=lambda kv: -kv[1])
        if used_n and abs(total) > 1e-9
    ]

    # ---- 开机计算项小时费：只用完整日的开机时段（按小时加权） ----
    running_days = [d for d in rate_days if daily[d]["hours"] > 0.01]
    running_set = set(running_days)
    open_days = [d for d in recent if d in running_set]
    if not open_days and running_days:
        open_days = running_days
        fallback = True
    open_hours = sum(daily[d]["hours"] for d in open_days)
    open_pay = sum(daily[d]["compute_pay"] for d in open_days)
    compute_mean = open_pay / open_hours if open_hours > 0 else None
    mean = (compute_mean + fixed_hourly) if compute_mean is not None else None
    compute_units = [
        daily[d]["compute_pay"] / daily[d]["hours"]
        for d in open_days
        if daily[d]["hours"] > 0
    ]
    p90_compute = _percentile(compute_units, 0.9) if compute_units else None
    p90 = (p90_compute + fixed_hourly) if p90_compute is not None else None

    stop_segment_days = [d for d in recent if daily[d]["hours"] < 23.99]
    full_stopped = [d for d in recent if daily[d]["hours"] <= 0.01]
    normal_stop = (not is_prepaid) and repo.normalize_stop_mode(server.get("stop_mode")) != "StopCharging"
    if normal_stop:
        if full_stopped:
            idle_values = [daily[d]["total_pay"] / 24.0 for d in full_stopped]
            idle_mean = sum(idle_values) / len(idle_values)
            idle_p90 = _percentile(idle_values, 0.9)
        else:
            idle_mean = fixed_hourly + (compute_mean or 0.0)
            idle_p90 = fixed_hourly + (p90_compute or 0.0)
    else:
        idle_mean = fixed_hourly
        idle_p90 = fixed_hourly

    avg_hours = sum(daily[d]["hours"] for d in recent) / used_n if used_n else 0.0
    observed_days_count = len(all_observed_days)

    # ---- 剩余小时（从账本截至时刻起算，天然兼容任意刷新时刻/跨 0 点未刷新/漏拉断档天） ----
    segments_by_day = hosting.get("segments_by_day") or {}
    if not segments_by_day:
        wh = max(0.0, min(24.0, float(hosting.get("window_hours") or 24.0)))
        seg = [(0.0, wh)] if wh > 0 else []
        segments_by_day = {day: list(seg) for day in range(1, month_days + 1)}

    def _segs_for(day_num: int) -> list[tuple[float, float]]:
        return segments_by_day.get(int(day_num)) or []

    def _remaining_in_segments(segs: list[tuple[float, float]], cutoff: float) -> float:
        return sum(max(0.0, float(b) - max(float(a), cutoff)) for a, b in segs)

    # 当天费用边界：优先由固定项 ServicePeriod 反推账本截至时刻；
    # 若今天仅有计算项已出账而磁盘等固定项尚未入账，仍标记 today_billed=True，
    # 且扣减已出计算小时防止重复计费，同时固定项仍按整天 24h 补足。
    today_rows_info = daily.get(today_s) or {}
    today_sp = float(today_rows_info.get("fixed_seconds") or 0.0)
    today_compute_h = max(0.0, min(24.0, float(today_rows_info.get("hours") or 0.0)))
    if today_s in daily and today_sp > 0:
        today_billed = True
        ledger_cutoff = max(0.0, min(24.0, today_sp / 3600.0))
    elif today_s in daily and today_compute_h > 0:
        today_billed = True
        ledger_cutoff = 0.0
    else:
        today_billed = False
        ledger_cutoff = 0.0

    remaining_open = 0.0
    remaining_fixed = 0.0
    for day_key in sorted(daily):
        if not day_key.startswith(cycle) or day_key > today_s:
            continue
        if day_key < today_s and _is_complete_day(day_key):
            continue
        info = daily[day_key]
        day_segs = _segs_for(int(day_key[8:10]))
        sp = float(info.get("fixed_seconds") or 0.0)
        billed_compute_h = max(0.0, min(24.0, float(info.get("hours") or 0.0)))
        if sp > 0:
            cutoff = max(0.0, min(24.0, sp / 3600.0))
            day_rem_fixed = max(0.0, 24.0 - cutoff)
            day_rem_open = min(
                _remaining_in_segments(day_segs, cutoff),
                max(0.0, 24.0 - billed_compute_h),
                day_rem_fixed,
            )
        else:
            # 固定项尚未入账（如当天仅出计算项，或某部分日缺固定项行）：
            # 固定项按整天 24h 补足，计算项扣除已入账小时防重复
            day_rem_fixed = 24.0
            day_rem_open = max(0.0, _seg_hours(day_segs) - billed_compute_h)
        remaining_open += day_rem_open
        remaining_fixed += day_rem_fixed

    last_day_s = max(daily) if daily else ""
    gap_day_nums = _unbilled_gap_day_nums(last_day_s, today)
    for day_num in gap_day_nums:
        remaining_open += _seg_hours(_segs_for(day_num))
        remaining_fixed += 24.0

    if today_s not in daily:
        remaining_open += _seg_hours(_segs_for(today.day))
        remaining_fixed += 24.0
    for day_num in range(today.day + 1, month_days + 1):
        remaining_open += _seg_hours(_segs_for(day_num))
        remaining_fixed += 24.0

    remaining_total_hours = remaining_fixed
    display_open = min(remaining_open, remaining_total_hours)
    display_idle = max(0.0, remaining_total_hours - display_open)
    if gap_day_nums:
        ledger_status = "stale_gap"
    elif today_billed:
        ledger_status = "today_complete" if ledger_cutoff >= 23.95 else "today_partial"
    else:
        ledger_status = "today_unbilled"
    # 预测与费用页两列单价一一对应：
    # 已出 + 剩余「开机」小时 × 正常开机单价(open_hourly) + 剩余「停机」小时 × 停机单价(idle_hourly)。
    # open_hourly 已含固定项摊销、idle_hourly 为停机小时费，因此两种停机模式同一公式。
    if mean is not None:
        projected = mtd + display_open * mean + display_idle * idle_mean
    else:
        projected = mtd + remaining_total_hours * idle_mean

    return {
        "month_to_date": round(mtd, 6),
        "projected_month": round(projected, 6),
        "compute_month_to_date": round(compute_mtd, 6),
        "fixed_month_to_date": round(fixed_mtd, 6),
        "fixed_hourly": round(fixed_hourly, 6),
        "fixed_items": fixed_items,
        "open_hourly": round(mean, 6) if mean is not None else None,
        "open_hourly_p90": round(p90, 6) if p90 is not None else None,
        "idle_hourly": round(idle_mean, 6),
        "idle_hourly_p90": round(idle_p90, 6),
        "avg_daily_hours": round(avg_hours, 2),
        "days_observed": observed_days_count,
        "price_days_used": used_n,
        "price_fallback": fallback,
        "open_days_used": len(open_days),
        "idle_days_used": len(stop_segment_days),
        "last_day": last_day_s,
        "source": "measured",
        "remaining_open_hours": round(display_open, 2),
        "remaining_idle_hours": round(display_idle, 2),
        "ledger_cutoff_hours": round(ledger_cutoff, 4),
        "today_billed": today_billed,
        "today_compute_hours": round(today_compute_h, 2),
        "unbilled_gap_days": len(gap_day_nums),
        "ledger_status": ledger_status,
        "remaining_days": remaining_days,
        "hosting_mode": str(hosting.get("mode") or "none"),
        "hosting_window_hours": float(hosting.get("window_hours") or 24.0),
        "charge_type": charge_type,
        "is_prepaid": is_prepaid,
        "prepaid_month_to_date": round(prepaid_mtd, 6),
    }


def stop_degraded(server: dict[str, Any]) -> bool:
    """设置的是节省停机，但阿里云上次实际是普通停机（规格不支持时会自动退化）。"""
    if str(server.get("charge_type") or "").strip().lower() == "prepaid":
        return False
    mode = repo.normalize_stop_mode(server.get("stop_mode"))
    real = str(server.get("stopped_mode") or "")
    return mode == "StopCharging" and real in ("Stop", "KeepCharging")


def _account_summary(
    key: str,
    servers: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    state: dict[str, Any] | None,
    *,
    today: dt.date,
    cycle: str,
    month_days: int,
    price_days: int = DEFAULT_PRICE_DAYS,
    targets: dict[str, float] | None = None,
    member_items: list[dict[str, Any]] | None = None,
    now_hours: float | None = None,
    rate_today: dt.date | None = None,
) -> dict[str, Any]:
    site, currency = _site_currency(key, state, rows, repo.normalize_site(servers[0].get("site")) if servers else "")
    items = _unique_member_items(member_items)
    daily_total: dict[str, float] = defaultdict(float)
    daily_orphan: dict[str, float] = defaultdict(float)
    daily_unmonitored_ecs: dict[str, float] = defaultdict(float)
    monitored_ids = {str(s.get("instance_id") or "") for s in servers if s.get("instance_id")}
    compute_inst_ids = {str(r.get("instance_id") or "") for r in rows if is_compute(r)}
    # 已知云服务器集合：有计算项的 ECS ∪ 面板已纳管的实例（长期节省停机的纳管实例不会误算为孤儿）
    ecs_ids = compute_inst_ids | monitored_ids
    # 单独设了实例目标上限的实例：它的费用由实例目标单独管，不计入跟随全局目标的账号预算池
    targeted_ids = {
        str(item.get("instance_id") or "")
        for item in items
        if item.get("target_source") == "instance" and item.get("instance_id")
    }
    # 找出最近一个账单日仍有扣费的非 ECS 孤儿资源，只把「仍在持续扣费」的孤儿推算到月底，
    # 避免月初已释放的旧 EIP 保有费继续拉高未来预测
    all_bill_days = sorted({str(r.get("billing_date") or "") for r in rows if r.get("billing_date")})
    latest_bill_day = all_bill_days[-1] if all_bill_days else ""
    active_orphan_ids = {
        str(r.get("instance_id") or "")
        for r in rows
        if str(r.get("billing_date") or "") == latest_bill_day
        and str(r.get("instance_id") or "")
        and str(r.get("instance_id") or "") not in ecs_ids
        and not is_non_recurring_row(r)
        and _f(r.get("pretax_amount")) > 1e-9
    }
    mtd = 0.0
    pool_mtd = 0.0
    prepaid_mtd = 0.0
    pool_prepaid_mtd = 0.0
    for row in rows:
        day = str(row["billing_date"])
        pay = _f(row.get("pretax_amount"))
        inst = str(row.get("instance_id") or "")
        daily_total[day] += pay
        if day.startswith(cycle):
            mtd += pay
            if inst not in targeted_ids:
                pool_mtd += pay
            if is_subscription_row(row) or is_subscription_refund_row(row):
                prepaid_mtd += pay
                if inst not in targeted_ids:
                    pool_prepaid_mtd += pay
        if is_non_recurring_row(row):
            continue
        if inst and inst not in ecs_ids:
            if inst in active_orphan_ids:
                daily_orphan[day] += pay
        elif inst and inst not in monitored_ids:
            daily_unmonitored_ecs[day] += pay
    prepaid_mtd = max(0.0, prepaid_mtd)
    pool_prepaid_mtd = max(0.0, pool_prepaid_mtd)
    observed = len(daily_total)
    remaining_days = max(0, month_days - today.day + 1)
    member_remaining = 0.0
    pool_member_remaining = 0.0
    for item in items:
        projected = item.get("projected_month")
        if projected is None:
            continue
        remain = float(projected) - float(item.get("month_to_date") or 0.0)
        member_remaining += remain
        if str(item.get("instance_id") or "") not in targeted_ids:
            pool_member_remaining += remain
    today_s = today.isoformat()
    anchor_date = rate_today or today
    rate_today_s = anchor_date.isoformat()
    yesterday_s = (anchor_date - dt.timedelta(days=1)).isoformat()
    fixed_seconds = _fixed_seconds_by_day(rows)
    has_fixed = any(sp >= 86340.0 for sp in fixed_seconds.values())
    all_days = sorted(daily_total)
    complete_days = [
        d
        for d in all_days
        if d < rate_today_s and (d < yesterday_s or not has_fixed or fixed_seconds.get(d, 0.0) >= 86340.0)
    ]
    rate_source = complete_days if complete_days else all_days
    recent_days = rate_source[-max(1, price_days):]
    extra_daily_avg = (
        sum(daily_orphan[d] + daily_unmonitored_ecs[d] for d in recent_days) / len(recent_days)
        if recent_days
        else 0.0
    )
    future_days = max(0, month_days - today.day)
    acct_gap_days = len(_unbilled_gap_day_nums(latest_bill_day, today))
    acct_today_billed = bool(today_s in daily_total and float(fixed_seconds.get(today_s) or 0.0) > 0)
    partial_day_units = 0.0
    for day_key in all_days:
        if not day_key.startswith(cycle) or day_key > today_s or day_key < yesterday_s:
            continue
        if day_key < rate_today_s and (not has_fixed or fixed_seconds.get(day_key, 0.0) >= 86340.0):
            continue
        sp = float(fixed_seconds.get(day_key) or 0.0)
        cutoff = max(0.0, min(24.0, sp / 3600.0)) if sp > 0 else 0.0
        partial_day_units += max(0.0, 24.0 - cutoff) / 24.0
    today_unbilled_unit = 1.0 if today_s not in daily_total else 0.0
    remaining_day_units = future_days + today_unbilled_unit + acct_gap_days + partial_day_units
    ledger_mtd = mtd
    ledger_pool_mtd = pool_mtd
    info = state or {}
    # 已出值：优先采用阿里云官网「月账单汇总（QueryBillOverview）」实时累加，与官网一分不差；
    # 预测基线：锚定上次费用分析（定时/手动重新分析）时刻的账本基线，与 10 分钟轮询解耦，
    # 彻底避免新入账小时费与剩余小时费重复计费导致的预测漂移，同时仍实时响应保活/换班排班修改。
    raw_ov_mtd = info.get("overview_mtd")
    has_overview = raw_ov_mtd is not None and str(info.get("overview_cycle") or "") == cycle
    if has_overview:
        ov_val = max(0.0, float(raw_ov_mtd))
        mtd = ov_val
        # 仅当全账号成员都跟随全局目标时直接用官网汇总；存在单独设实例目标的成员时，
        # 不把整账号的轮询增量全额算到全局池，避免实例目标成员的新消费串账撑高全局池。
        if not targeted_ids:
            pool_mtd = ov_val
    raw_ana_mtd = info.get("analysis_overview_mtd")
    has_analysis_ov = raw_ana_mtd is not None and str(info.get("analysis_cycle") or "") == cycle
    if has_analysis_ov:
        analysis_mtd = max(0.0, float(raw_ana_mtd))
    elif observed:
        # 月汇总失败清空 analysis_overview_mtd 时，优先回退到与日账本截止时刻对齐的 ledger_mtd，
        # 避免拿 10 分钟实时 overview_mtd 叠加旧日账本剩余小时导致重复计费向上漂移。
        analysis_mtd = ledger_mtd
    elif has_overview:
        analysis_mtd = mtd
    else:
        analysis_mtd = mtd
    analysis_pool_mtd = analysis_mtd if not targeted_ids else ledger_pool_mtd
    has_acct_base = bool(observed or has_overview)
    raw_projected = (
        analysis_mtd + member_remaining + extra_daily_avg * remaining_day_units
        if has_acct_base
        else None
    )
    projected = max(mtd, raw_projected) if raw_projected is not None else None
    projected_floored_by_live = bool(
        raw_projected is not None and mtd > raw_projected + 1e-6
    )
    raw_pool_projected = (
        analysis_pool_mtd + pool_member_remaining + extra_daily_avg * remaining_day_units
        if has_acct_base
        else None
    )
    pool_projected = (
        max(pool_mtd, raw_pool_projected)
        if raw_pool_projected is not None
        else None
    )
    # 扣掉包年包月一次性预付金额，仅拿额外按量费用对比全局目标上限与国际站免单线
    prepaid_mtd = min(max(0.0, prepaid_mtd), max(0.0, mtd)) if has_acct_base else max(0.0, prepaid_mtd)
    pool_prepaid_mtd = min(max(0.0, pool_prepaid_mtd), max(0.0, pool_mtd)) if has_acct_base else max(0.0, pool_prepaid_mtd)
    payg_mtd = max(0.0, mtd - prepaid_mtd) if has_acct_base else None
    payg_pool_mtd = max(0.0, pool_mtd - pool_prepaid_mtd) if has_acct_base else None
    payg_projected = max(0.0, projected - prepaid_mtd) if projected is not None else None
    payg_pool_projected = (
        max(0.0, pool_projected - pool_prepaid_mtd)
        if pool_projected is not None
        else None
    )
    target_line = target_line_for(key, site, currency, targets)
    unique_instances = {
        (str(server.get("instance_id") or "") or f"sid:{server.get('id')}") for server in servers
    }
    waiver_threshold = 0.5 if site == "international" else None
    payg_waived = bool(
        waiver_threshold is not None
        and payg_projected is not None
        and payg_projected < waiver_threshold
    )
    if waiver_threshold is not None and projected is not None and payg_projected is not None:
        projected_payable: float | None = max(
            0.0,
            prepaid_mtd + (0.0 if payg_waived else payg_projected),
        )
    else:
        projected_payable = max(0.0, projected) if projected is not None else None
    return {
        "key": key,
        "site": site,
        "currency": currency,
        "target_line": target_line,
        "instance_count": len(unique_instances),
        "month_to_date": round(mtd, 6) if has_acct_base else None,
        "prepaid_month_to_date": round(prepaid_mtd, 6),
        "global_pool_prepaid_mtd": round(pool_prepaid_mtd, 6),
        "payg_month_to_date": round(payg_mtd, 6) if payg_mtd is not None else None,
        "global_pool_payg_mtd": round(payg_pool_mtd, 6) if payg_pool_mtd is not None else None,
        "analysis_month_to_date": round(analysis_mtd, 6) if has_acct_base else None,
        "projected_month": round(projected, 6) if projected is not None else None,
        "projected_floored_by_live": projected_floored_by_live,
        # 国际站单月按量消费低于 $0.50 豁免：给出折前预测与预计实付（账号级，已付预付款不豁免）
        "waiver_threshold": waiver_threshold,
        "payg_waived": payg_waived,
        "projected_payable": round(projected_payable, 6) if projected_payable is not None else None,
        # 跟随全局目标（未单独设实例目标）的按量费用合计预测（已扣包年预付）：
        # 全局目标是账号级按量预算，费用表/组队建议都按它判定是否超限
        "global_pool_projected": round(payg_pool_projected, 6) if payg_pool_projected is not None else None,
        "days_observed": observed,
        "last_day": max(daily_total) if observed else "",
        "today_billed": acct_today_billed,
        "unbilled_gap_days": acct_gap_days,
        "updated_at": int(info.get("fetched_at") or 0),
        "error": str(info.get("error") or ""),
        "error_at": int(info.get("error_at") or 0),
    }


def projections_map() -> dict[int, dict[str, Any]]:
    """实例抽屉的费用快照用：按实例 ID 取预测本月值（读本地缓存，不出网）。"""
    snap = snapshot()
    out: dict[int, dict[str, Any]] = {}
    for item in snap.get("items") or []:
        sid = int(item.get("server_id") or 0)
        if not sid:
            continue
        out[sid] = {
            "projected_month": item.get("projected_month"),
            "projected_payable": item.get("projected_payable"),
            "waiver_threshold": item.get("waiver_threshold"),
            "currency": str(item.get("currency") or ""),
        }
    return out


def item_curve(server_id: int) -> dict[str, Any]:
    """单个实例的本月费用曲线：已出按账单日累计（实线），未出按当前托管配置逐日推算（虚线）。

    数据口径与 snapshot 一致：今天之前的点用日账单累计，今天点用 month_to_date（已出），
    今天之后按每天开机/停机小时 × 对应单价累加，月末点对齐 projected_month。
    """
    config = repo.get_settings()
    tz = _tz(config.get("timezone") or "Asia/Shanghai")
    now_local = dt.datetime.now(tz)
    today = now_local.date()
    now_hours = now_local.hour + now_local.minute / 60.0 + now_local.second / 3600.0
    cycle = billing.current_cycle(config)
    month_days = calendar.monthrange(today.year, today.month)[1]
    days = _fetch_days(today)
    price_days = _price_days(config)
    servers = repo.list_servers()
    server = next((s for s in servers if int(s.get("id") or 0) == int(server_id)), None)
    if server is None:
        raise ValueError("实例不存在")
    states = {str(row["account_key"]): dict(row) for row in db.query("SELECT * FROM cost_accounts")}
    targets = load_targets()
    instance_targets = load_instance_targets()
    all_keys = {account_key(s) for s in servers} | set(states)
    rows_by = _window_rows(all_keys, days)
    hosting = _hosting_plan(servers, today, month_days)

    key = account_key(server)
    ident = _account_identity(key, states.get(key))
    keys = [k for k in all_keys if _account_identity(k, states.get(k)) == ident]
    state = max(
        (states[k] for k in keys if k in states),
        key=lambda st: (int(st.get("fetched_at") or 0), str(st.get("account_key") or "")),
        default=None,
    )
    canonical = str((state or {}).get("account_key") or sorted(keys)[0])
    rows = _merge_rows([rows_by.get(k, []) for k in keys])
    fallback_site = repo.normalize_site(server.get("site"))
    site, currency = _site_currency(canonical, state, rows, fallback_site)
    global_target = target_line_for(canonical, site, currency, targets)
    server_hosting = hosting.get(int(server["id"]))
    rate_today = _analysis_anchor_day(state, today, cycle, tz)
    profile = _profile(
        server,
        rows,
        today=today,
        cycle=cycle,
        month_days=month_days,
        price_days=price_days,
        hosting=server_hosting,
        now_hours=now_hours,
        rate_today=rate_today,
    )
    inst_target = instance_targets.get(int(server["id"]))
    if inst_target is not None:
        target_line, target_source = inst_target, "instance"
    elif global_target is not None:
        target_line, target_source = global_target, "global"
    else:
        target_line, target_source = None, "none"

    today_s = today.isoformat()
    inst_id = str(server.get("instance_id") or "")
    acct_servers = [
        s for s in servers if _account_identity(account_key(s), states.get(account_key(s))) == ident
    ]
    unique_acct_iids = {
        (str(s.get("instance_id") or "") or f"sid:{s.get('id')}") for s in acct_servers
    }
    account_scope = len(unique_acct_iids) <= 1

    inst_mtd = float(profile.get("month_to_date") or 0.0)
    inst_projected = float(profile.get("projected_month") or inst_mtd)
    curve_rows = rows if account_scope else [row for row in rows if str(row.get("instance_id") or "") == inst_id]
    daily_pay: dict[int, float] = {}
    for row in curve_rows:
        day_s = str(row.get("billing_date") or "")
        if not day_s.startswith(cycle) or day_s > today_s:
            continue
        try:
            day_num = int(day_s[8:10])
        except ValueError:
            continue
        daily_pay[day_num] = daily_pay.get(day_num, 0.0) + _f(row.get("pretax_amount"))

    if account_scope:
        profile_with_meta = {
            **profile,
            "server_id": int(server["id"]),
            "instance_id": inst_id,
            "target_source": target_source,
        }
        acct_sum = _account_summary(
            canonical,
            acct_servers or [server],
            rows,
            state,
            today=today,
            cycle=cycle,
            month_days=month_days,
            price_days=price_days,
            targets=targets,
            member_items=[profile_with_meta],
            now_hours=now_hours,
            rate_today=rate_today,
        )
        mtd = float(acct_sum.get("month_to_date") if acct_sum.get("month_to_date") is not None else inst_mtd)
        projected = float(acct_sum.get("projected_month") if acct_sum.get("projected_month") is not None else inst_projected)
        base_mtd_for_other = float(
            acct_sum.get("analysis_month_to_date")
            if acct_sum.get("analysis_month_to_date") is not None
            else inst_mtd
        )
    else:
        mtd = inst_mtd
        projected = inst_projected
        base_mtd_for_other = inst_mtd
    account_other_mtd = round(max(0.0, base_mtd_for_other - inst_mtd), 6) if account_scope else 0.0
    actual: list[dict[str, Any]] = []
    cum = 0.0
    for day in range(1, today.day + 1):
        if day == today.day:
            cum = mtd
        else:
            cum = min(mtd, cum + daily_pay.get(day, 0.0))
        actual.append({"day": day, "date": f"{cycle}-{day:02d}", "value": round(cum, 6)})

    segs_by_day: dict[int, list[tuple[float, float]]] = dict(
        (server_hosting or {}).get("segments_by_day") or {}
    )
    if not segs_by_day:
        wh = max(0.0, min(24.0, float(profile.get("hosting_window_hours") or 24.0)))
        seg = [(0.0, wh)] if wh > 0 else []
        segs_by_day = {day: list(seg) for day in range(1, month_days + 1)}
    open_rate = profile.get("open_hourly")
    idle_rate = float(profile.get("idle_hourly") or 0.0)
    raw_cutoff = profile.get("ledger_cutoff_hours")
    cutoff = max(0.0, min(24.0, float(raw_cutoff if raw_cutoff is not None else 0.0)))

    def _inc(segs: list[tuple[float, float]], start_h: float, *, billed_compute_h: float = 0.0, compute_only: bool = False) -> float:
        if compute_only:
            fixed_h = 24.0
            open_h = max(0.0, _seg_hours(segs) - billed_compute_h)
        else:
            fixed_h = max(0.0, 24.0 - start_h)
            open_h = min(
                sum(max(0.0, float(b) - max(float(a), start_h)) for a, b in segs),
                max(0.0, 24.0 - billed_compute_h),
                fixed_h,
            )
        idle_h = max(0.0, fixed_h - open_h)
        if open_rate is not None:
            return open_h * float(open_rate) + idle_h * idle_rate
        return fixed_h * idle_rate

    today_compute_h = float(profile.get("today_compute_hours") or 0.0)
    today_compute_only = bool(profile.get("today_billed")) and cutoff <= 1e-6 and today_compute_h > 0
    today_inc = _inc(
        segs_by_day.get(today.day) or [],
        cutoff,
        billed_compute_h=today_compute_h,
        compute_only=today_compute_only,
    )
    future_inc = sum(
        _inc(segs_by_day.get(day) or [], 0.0) for day in range(today.day + 1, month_days + 1)
    )
    # 剩余预测总额 = max(0, projected - mtd)，按每日权重单调递进到月末，
    # 避免日内已出增长导致 forecast 倒数第二天高过月末预测而出现向下折返与负日费。
    rem_budget = max(0.0, projected - mtd)
    forecast: list[dict[str, Any]] = [{"day": today.day, "date": today_s, "value": round(mtd, 6)}]
    if today.day >= month_days:
        if projected > mtd + 1e-6:
            forecast.append({"day": month_days, "date": today_s, "value": round(projected, 6)})
    else:
        day_weights: list[tuple[int, float]] = []
        raw_sum = 0.0
        for idx, day in enumerate(range(today.day + 1, month_days + 1)):
            w = _inc(segs_by_day.get(day) or [], 0.0)
            if idx == 0:
                w += today_inc
            day_weights.append((day, max(0.0, w)))
            raw_sum += max(0.0, w)
        cum = mtd
        step_count = len(day_weights)
        for day, w in day_weights:
            delta_v = (rem_budget * (w / raw_sum)) if raw_sum > 1e-9 else (rem_budget / max(1, step_count))
            cum = min(projected, cum + delta_v)
            forecast.append({"day": day, "date": f"{cycle}-{day:02d}", "value": round(cum, 6)})
        if len(forecast) > 1:
            forecast[-1]["value"] = round(projected, 6)

    eff_prepaid_curve = (
        float(acct_sum.get("prepaid_month_to_date") or 0.0)
        if account_scope
        else float(profile.get("prepaid_month_to_date") or 0.0)
    )
    eff_ledger_status = str(profile.get("ledger_status") or "no_data")
    if eff_ledger_status == "prepaid" and projected > mtd + 1e-4:
        # 账号存在其他持续按量项导致预测高于已出时，不再标成静态纯预付，避免曲线底部打印矛盾公式
        eff_ledger_status = "today_partial"

    return {
        "server_id": int(server["id"]),
        "label": server.get("label") or "",
        "instance_id": inst_id,
        "site": site,
        "currency": currency,
        "today": today_s,
        "today_day": today.day,
        "month_days": month_days,
        "month_to_date": round(mtd, 6),
        "projected_month": round(projected, 6),
        "account_scope": account_scope,
        "instance_month_to_date": round(inst_mtd, 6),
        "account_other_mtd": account_other_mtd,
        "ledger_cutoff_hours": cutoff,
        "today_billed": bool(profile.get("today_billed")),
        "today_compute_hours": round(today_compute_h, 2),
        "unbilled_gap_days": int(profile.get("unbilled_gap_days") or 0),
        "ledger_status": eff_ledger_status,
        "remaining_open_hours": profile.get("remaining_open_hours"),
        "remaining_idle_hours": profile.get("remaining_idle_hours"),
        "target_line": target_line,
        "target_source": target_source,
        "open_hourly": profile.get("open_hourly"),
        "idle_hourly": profile.get("idle_hourly"),
        "charge_type": str(profile.get("charge_type") or ""),
        "is_prepaid": bool(profile.get("is_prepaid")),
        "prepaid_month_to_date": round(eff_prepaid_curve, 6),
        "price_days": price_days,
        "actual": actual,
        "forecast": forecast,
    }


def check_cost_over_alerts(
    snap: dict[str, Any] | None = None,
    config: dict[str, str] | None = None,
) -> dict[str, int]:
    """费用目标超限双档检查（预测预警 + 已出兜底，按账期去重、回落自动复位）。

    口径与费用分析页严格一致：
    - 仅比对按量部分（已扣除包年包月一次性预付），不被续费大单误报；
    - 实例单独设了目标上限按实例判定，其余跟随站点全局目标按账号预算池汇总判定；
    - 同一账期同一对象：首次直接已出超限时合并仅发「已超限」一条；
      先预测超限发「预警」、后续已出也破线再补发「已超限」；调排班回落至目标内记恢复事件并复位。
    """
    cfg = config if config is not None else repo.get_settings()
    if not billing.enabled(cfg):
        return {"triggered": 0, "recovered": 0}
    data = snap if snap is not None else snapshot()
    cycle = str(data.get("cycle") or "").strip()
    if not cycle:
        return {"triggered": 0, "recovered": 0}

    with _cost_over_lock:
        return _check_cost_over_alerts_locked(data, cfg, cycle)


def _check_cost_over_alerts_locked(
    data: dict[str, Any],
    cfg: dict[str, str],
    cycle: str,
) -> dict[str, int]:
    from . import messages, notify

    servers_by_id = {int(s["id"]): s for s in repo.list_servers()}
    items = list(data.get("items") or [])
    accounts = list(data.get("accounts") or [])
    can_notify = (
        cfg.get("notify_enabled", "1") == "1" and cfg.get("notify_on_cost_over", "1") == "1"
    )

    checks: list[dict[str, Any]] = []
    # 1. 实例级目标上限：每台独立判定
    for it in items:
        if it.get("target_source") != "instance" or it.get("target_line") is None:
            continue
        sid = int(it.get("server_id") or 0)
        srv = servers_by_id.get(sid)
        if not srv:
            continue
        checks.append(
            {
                "scope_key": f"inst:{sid}",
                "target_source": "instance",
                "target_line": float(it["target_line"]),
                "payg_mtd": it.get("payg_month_to_date"),
                "payg_proj": it.get("payg_projected_month"),
                "prepaid_mtd": float(it.get("prepaid_month_to_date") or 0.0),
                "currency": str(it.get("currency") or "CNY"),
                "site": str(it.get("site") or "china"),
                "servers": [srv],
            }
        )

    # 2. 站点全局目标上限：按账号预算池汇总判定（仅包含未覆盖实例目标的成员）
    items_by_acct_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        if it.get("target_source") == "global":
            items_by_acct_key[str(it.get("account_key") or "")].append(it)

    for acct in accounts:
        if acct.get("target_line") is None:
            continue
        acct_keys = sorted({str(k) for k in (acct.get("keys") or [acct.get("key") or ""]) if str(k)})
        member_items: list[dict[str, Any]] = []
        seen_sids: set[int] = set()
        for k in acct_keys:
            for it in items_by_acct_key.get(k, []):
                sid = int(it.get("server_id") or 0)
                if sid and sid not in seen_sids:
                    seen_sids.add(sid)
                    member_items.append(it)
        member_servers = [
            servers_by_id[int(it["server_id"])]
            for it in member_items
            if int(it.get("server_id") or 0) in servers_by_id
        ]
        if not member_servers:
            continue
        stable_ident = f"{acct.get('site') or 'china'}:{'|'.join(acct_keys)}"
        acct_fp = hashlib.sha256(stable_ident.encode("utf-8")).hexdigest()[:16]
        pool_prepaid = acct.get("global_pool_prepaid_mtd")
        if pool_prepaid is None:
            pool_prepaid = acct.get("prepaid_month_to_date") or 0.0
        checks.append(
            {
                "scope_key": f"acct:{acct_fp}",
                "target_source": "global",
                "target_line": float(acct["target_line"]),
                "payg_mtd": acct.get("global_pool_payg_mtd"),
                "payg_proj": acct.get("global_pool_projected"),
                "prepaid_mtd": float(pool_prepaid or 0.0),
                "currency": str(acct.get("currency") or "CNY"),
                "site": str(acct.get("site") or "china"),
                "servers": member_servers,
            }
        )

    triggered = 0
    recovered = 0
    for chk in checks:
        target_line = float(chk["target_line"])
        if target_line <= 0:
            continue
        raw_mtd = chk["payg_mtd"]
        raw_proj = chk["payg_proj"]
        if raw_mtd is None and raw_proj is None:
            continue
        payg_mtd = max(0.0, float(raw_mtd)) if raw_mtd is not None else 0.0
        payg_proj = max(0.0, float(raw_proj)) if raw_proj is not None else payg_mtd
        # 按界面两位小数分位比对：避免 0.450002 触发「超出上限 $0.45（超额 $0.00）」的尴尬通知
        thr_2 = round(target_line, 2)
        mtd_2 = round(payg_mtd, 2)
        proj_2 = round(payg_proj, 2)
        actual_over = raw_mtd is not None and mtd_2 > thr_2
        proj_over = raw_proj is not None and proj_2 > thr_2

        scope_key = str(chk["scope_key"])
        flag_pred = f"cost_over:{cycle}:{scope_key}:pred"
        flag_mtd = f"cost_over:{cycle}:{scope_key}:mtd"
        currency = str(chk["currency"])
        site = str(chk["site"])
        site_label = "国际站" if site == "international" else "中国站"
        sign = _CURRENCY_SIGN.get(currency, f"{currency} ")
        mtd_txt = f"{sign}{payg_mtd:.2f}"
        proj_txt = f"{sign}{payg_proj:.2f}"
        thr_txt = f"{sign}{target_line:.2f}"
        srvs: list[dict[str, Any]] = chk["servers"]
        primary = srvs[0]
        primary_sid = int(primary["id"])
        primary_label = str(primary.get("label") or f"#{primary_sid}")
        if len(srvs) <= 1:
            ev_obj = messages.obj_server(primary_label)
        else:
            ev_obj = f"{site_label}账号：{primary_label} 等 {len(srvs)} 台"
        scope_desc = "实例目标上限" if chk["target_source"] == "instance" else f"{site_label}全局目标上限"
        prepaid_mtd = float(chk["prepaid_mtd"] or 0.0)

        if actual_over:
            if repo.get_flag(flag_mtd):
                continue
            repo.set_flag(flag_mtd)
            repo.set_flag(flag_pred)
            triggered += 1
            over_txt = f"{sign}{max(0.0, payg_mtd - target_line):.2f}"
            event_id = repo.add_event(
                "cost_over",
                messages.ev("本月费用已超目标上限", ev_obj),
                f"已超限 / 已出按量 {mtd_txt} > 上限 {thr_txt}（预计 {proj_txt}）",
                server_id=primary_sid,
                level="warning",
            )
            step_line = (
                f"{cycle} 按量已出 {mtd_txt}，已超出{scope_desc} {thr_txt}（超额 {over_txt}，"
                f"预计整月按量 {proj_txt}）"
            )
            if prepaid_mtd > 1e-4:
                step_line += f"；另含包年预付 {sign}{prepaid_mtd:.2f}（不计入目标比对）"
            repo.add_event_progress(event_id, step_line)
            if can_notify:
                try:
                    msg = messages.cost_over(
                        srvs,
                        payg_mtd=payg_mtd,
                        payg_projected=payg_proj,
                        target_line=target_line,
                        currency=currency,
                        site=site,
                        cycle=cycle,
                        mode="actual",
                        target_source=str(chk["target_source"]),
                        prepaid_mtd=prepaid_mtd,
                    )
                    results = notify.send_all(cfg, msg)
                    notify.note_notify(event_id, results)
                except Exception:  # noqa: BLE001
                    log.exception("费用已超限通知发送失败 scope=%s", scope_key)
            repo.finish_event(event_id, "done")
        elif proj_over:
            if repo.get_flag(flag_pred):
                continue
            repo.set_flag(flag_pred)
            triggered += 1
            over_txt = f"{sign}{max(0.0, payg_proj - target_line):.2f}"
            event_id = repo.add_event(
                "cost_over",
                messages.ev("费用预测超出目标上限", ev_obj),
                f"已预警 / 预计按量 {proj_txt} > 上限 {thr_txt}（已出 {mtd_txt}）",
                server_id=primary_sid,
                level="warning",
            )
            step_line = (
                f"{cycle} 预计整月按量 {proj_txt}，超出{scope_desc} {thr_txt}（超额 {over_txt}，"
                f"当前已出按量 {mtd_txt}）"
            )
            if prepaid_mtd > 1e-4:
                step_line += f"；另含包年预付 {sign}{prepaid_mtd:.2f}（不计入目标比对）"
            repo.add_event_progress(event_id, step_line)
            if can_notify:
                try:
                    msg = messages.cost_over(
                        srvs,
                        payg_mtd=payg_mtd,
                        payg_projected=payg_proj,
                        target_line=target_line,
                        currency=currency,
                        site=site,
                        cycle=cycle,
                        mode="projected",
                        target_source=str(chk["target_source"]),
                        prepaid_mtd=prepaid_mtd,
                    )
                    results = notify.send_all(cfg, msg)
                    notify.note_notify(event_id, results)
                except Exception:  # noqa: BLE001
                    log.exception("费用超限预警通知发送失败 scope=%s", scope_key)
            repo.finish_event(event_id, "done")
        else:
            had_flag = bool(repo.get_flag(flag_pred) or repo.get_flag(flag_mtd))
            if had_flag:
                repo.clear_flag(flag_pred)
                repo.clear_flag(flag_mtd)
                recovered += 1
                ev_id = repo.add_event(
                    "cost_over",
                    messages.ev("费用预测已回落至目标内", ev_obj),
                    f"已回落 / 预计按量 {proj_txt} ≤ 上限 {thr_txt}（已出 {mtd_txt}）",
                    server_id=primary_sid,
                    level="info",
                )
                repo.add_event_progress(
                    ev_id,
                    f"{cycle} 按量预计已回落至{scope_desc} {thr_txt} 以内（当前已出 {mtd_txt} · 预计 {proj_txt}），后续再次超限时将重新提醒",
                )
                repo.finish_event(ev_id, "done")

    return {"triggered": triggered, "recovered": recovered}


def snapshot(now_ts: float | None = None) -> dict[str, Any]:
    """费用页/组队推荐共用的只读快照：只读本地缓存，不出网。

    预测口径（两个单价，不含单独的固定费）：
    MTD + 剩余开机小时 × 开机单价 + 剩余停机小时 × 停机单价；
    剩余开机小时按当前托管配置（保活窗口 / 换班排班 / 均衡组 / 未托管 24h）现算。
    """
    config = repo.get_settings()
    tz = _tz(config.get("timezone") or "Asia/Shanghai")
    now_local = dt.datetime.now(tz)
    today = now_local.date()
    now_hours = now_local.hour + now_local.minute / 60.0 + now_local.second / 3600.0
    cycle = billing.current_cycle(config)
    month_days = calendar.monthrange(today.year, today.month)[1]
    days = _fetch_days(today)
    price_days = _price_days(config)
    servers = repo.list_servers()
    server_pos = {int(s["id"]): i for i, s in enumerate(servers)}
    states = {str(row["account_key"]): dict(row) for row in db.query("SELECT * FROM cost_accounts")}
    targets = load_targets()
    instance_targets = load_instance_targets()
    all_keys = {account_key(s) for s in servers} | set(states)
    rows_by = _window_rows(all_keys, days)
    hosting = _hosting_plan(servers, today, month_days)

    # 按归并身份（同站点同 OwnerID）分桶：同一阿里云账号用多个 AK 接入也只算一个账号
    buckets: dict[str, dict[str, Any]] = {}
    for key in all_keys:
        ident = _account_identity(key, states.get(key))
        bucket = buckets.setdefault(ident, {"keys": [], "servers": [], "states": []})
        bucket["keys"].append(key)
        if states.get(key):
            bucket["states"].append(states[key])
    for server in servers:
        key = account_key(server)
        buckets[_account_identity(key, states.get(key))]["servers"].append(server)

    items: list[dict[str, Any]] = []
    for bucket in buckets.values():
        state = max(
            bucket["states"],
            key=lambda st: (int(st.get("fetched_at") or 0), str(st.get("account_key") or "")),
            default=None,
        )
        canonical = str((state or {}).get("account_key") or sorted(bucket["keys"])[0])
        rows = _merge_rows([rows_by.get(k, []) for k in bucket["keys"]])
        fallback_site = repo.normalize_site(bucket["servers"][0].get("site")) if bucket["servers"] else ""
        site, currency = _site_currency(canonical, state, rows, fallback_site)
        global_target = target_line_for(canonical, site, currency, targets)
        rate_today = _analysis_anchor_day(state, today, cycle, tz)
        bucket_items: list[dict[str, Any]] = []
        for server in bucket["servers"]:
            profile = _profile(
                server,
                rows,
                today=today,
                cycle=cycle,
                month_days=month_days,
                price_days=price_days,
                hosting=hosting.get(int(server["id"])),
                now_hours=now_hours,
                rate_today=rate_today,
            )
            inst_target = instance_targets.get(int(server["id"]))
            if inst_target is not None:
                target_line, target_source = inst_target, "instance"
            elif global_target is not None:
                target_line, target_source = global_target, "global"
            else:
                target_line, target_source = None, "none"
            profile.update(
                {
                    "server_id": int(server["id"]),
                    "label": server.get("label") or "",
                    "instance_id": server.get("instance_id") or "",
                    "region_id": server.get("region_id") or "",
                    "site": site,
                    "currency": currency,
                    "secret_configured": bool(server.get("secret_configured")),
                    "account_key": account_key(server),
                    "stop_mode": repo.normalize_stop_mode(server.get("stop_mode")),
                    "stopped_mode": str(server.get("stopped_mode") or ""),
                    "stop_degraded": stop_degraded(server),
                    # 目标上限：实例级优先，留空则跟随站点级全局参数（全局目标是账号级预算）
                    "global_target": global_target,
                    "instance_target": inst_target,
                    "target_line": target_line,
                    "target_source": target_source,
                }
            )
            bucket_items.append(profile)
            items.append(profile)
        bucket.update(
            {
                "canonical": canonical,
                "state": state,
                "rows": rows,
                "site": site,
                "currency": currency,
                "items": bucket_items,
                "rate_today": rate_today,
            }
        )

    account_items: list[dict[str, Any]] = []
    summary_by_ident: dict[str, dict[str, Any]] = {}
    for ident, bucket in buckets.items():
        if not any(server.get("secret_configured") for server in bucket["servers"]):
            continue
        summary = _account_summary(
            str(bucket["canonical"]),
            bucket["servers"],
            bucket["rows"],
            bucket["state"],
            today=today,
            cycle=cycle,
            month_days=month_days,
            price_days=price_days,
            targets=targets,
            member_items=bucket["items"],
            now_hours=now_hours,
            rate_today=bucket.get("rate_today"),
        )
        summary["keys"] = sorted(bucket["keys"])
        account_items.append(summary)
        summary_by_ident[ident] = summary

    # 设了目标上限的账号排前，其次按账号键稳定排序
    account_items.sort(key=lambda item: (0 if item["target_line"] else 1, item["currency"], item["key"]))
    summary_by_key: dict[str, dict[str, Any]] = {}
    for ident, bucket in buckets.items():
        summary = summary_by_ident.get(ident)
        if summary is None:
            continue
        for key in bucket["keys"]:
            summary_by_key[key] = summary
    for item in items:
        acct = summary_by_key.get(str(item["account_key"])) or {}
        acct_inst_count = int(acct.get("instance_count") or 1)
        inst_mtd = item.get("month_to_date")
        inst_proj = item.get("projected_month")
        item["instance_month_to_date"] = inst_mtd
        item["instance_projected_month"] = inst_proj
        item["account_instance_count"] = acct_inst_count
        item["account_month_to_date"] = acct.get("month_to_date")
        item["account_projected_month"] = acct.get("projected_month")
        # 单实例账号直接按阿里云官网「月账单汇总」口径展示实时已出，预测与账号其他项则按上次分析基准对齐，
        # 避免 10 分钟轮询把本实例新出的账误算成「账号其他」或让预测值重复计费跳动；
        # 同账号多实例仍保留各实例独立费用，同时通过 account_* 字段透出账号汇总。
        if acct_inst_count == 1 and acct.get("month_to_date") is not None:
            ana_mtd = acct.get("analysis_month_to_date")
            item["month_to_date"] = acct["month_to_date"]
            item["analysis_month_to_date"] = ana_mtd if ana_mtd is not None else inst_mtd
            if acct.get("projected_month") is not None:
                item["projected_month"] = acct["projected_month"]
            item["projected_floored_by_live"] = bool(acct.get("projected_floored_by_live"))
            base_for_other = float(ana_mtd) if ana_mtd is not None else float(inst_mtd or 0.0)
            item["account_other_mtd"] = round(max(0.0, base_for_other - float(inst_mtd or 0.0)), 6)
        else:
            item["analysis_month_to_date"] = inst_mtd
            item["projected_floored_by_live"] = False
            item["account_other_mtd"] = 0.0
        # 扣掉当月包年包月预付订单金额，拆出「按量已出 / 按量预测」供目标上限与进度条对比
        inst_prepaid_mtd = float(item.get("prepaid_month_to_date") or 0.0)
        acct_prepaid_mtd = float(acct.get("prepaid_month_to_date") or 0.0)
        eff_prepaid_mtd = (
            acct_prepaid_mtd
            if (acct_inst_count == 1 and acct.get("month_to_date") is not None)
            else inst_prepaid_mtd
        )
        item["prepaid_month_to_date"] = round(eff_prepaid_mtd, 6)
        item["account_prepaid_month_to_date"] = round(acct_prepaid_mtd, 6)
        item["account_payg_month_to_date"] = acct.get("payg_month_to_date")
        item["global_pool_payg_mtd"] = acct.get("global_pool_payg_mtd")
        item["payg_month_to_date"] = (
            round(max(0.0, float(item["month_to_date"]) - eff_prepaid_mtd), 6)
            if item.get("month_to_date") is not None
            else None
        )
        item["payg_projected_month"] = (
            round(max(0.0, float(item["projected_month"]) - eff_prepaid_mtd), 6)
            if item.get("projected_month") is not None
            else None
        )
        # 国际站按账号整月按量消费判免单（< $0.50）：账号按量部分免单时，按量成员预计实付为 0
        threshold = acct.get("waiver_threshold")
        item["waiver_threshold"] = threshold
        if threshold is not None and bool(acct.get("payg_waived")):
            if eff_prepaid_mtd <= 1e-4:
                item["projected_payable"] = 0.0 if item.get("projected_month") is not None else None
            else:
                item["projected_payable"] = round(eff_prepaid_mtd, 6)
        else:
            item["projected_payable"] = item.get("projected_month")
        pool = acct.get("global_pool_projected")
        if item["target_source"] == "instance":
            payg_projected = item.get("payg_projected_month")
            item["global_pool_projected"] = None
            item["over_target"] = (
                None if payg_projected is None or item["target_line"] is None
                else bool(payg_projected > item["target_line"])
            )
        elif item["target_source"] == "global":
            item["global_pool_projected"] = pool
            item["over_target"] = (
                None if pool is None or item["target_line"] is None
                else bool(pool > item["target_line"])
            )
        else:
            item["global_pool_projected"] = None
            item["over_target"] = None

    # 列表顺序跟随「实例管理」里的手动排序（server 已按 sort_order 排好）
    items.sort(key=lambda it: server_pos.get(int(it["server_id"]), 1 << 30))
    last_refresh_at = max((int(acct.get("updated_at") or 0) for acct in account_items), default=0)

    # 聚合当月按日累计曲线（按币种）：
    # - by_currency：原账单毛消费（供悬停明细与纯国际站免单监控用）；
    # - payable_by_currency：扣除国际站免单账号按量消费后的实付曲线（供首页与「预测本月实付」严格对齐）。
    daily_by_cur: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    daily_pay_by_cur: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for ident, bucket in buckets.items():
        acct_sum = summary_by_ident.get(ident)
        if acct_sum is None:
            continue
        cur = str(bucket.get("currency") or "CNY")
        acct_payg_waived = (
            acct_sum.get("waiver_threshold") is not None and bool(acct_sum.get("payg_waived"))
        )
        for row in bucket.get("rows") or []:
            day_s = str(row.get("billing_date") or "")
            if not day_s.startswith(cycle) or day_s > today.isoformat():
                continue
            try:
                dnum = int(day_s[8:10])
            except ValueError:
                continue
            amt = _f(row.get("pretax_amount"))
            daily_by_cur[cur][dnum] += amt
            if (not acct_payg_waived) or is_subscription_row(row) or is_subscription_refund_row(row):
                daily_pay_by_cur[cur][dnum] += amt
    cur_mtd: dict[str, float] = defaultdict(float)
    cur_proj: dict[str, float] = defaultdict(float)
    cur_pay_mtd: dict[str, float] = defaultdict(float)
    cur_pay_proj: dict[str, float] = defaultdict(float)
    for acct in account_items:
        cur = str(acct.get("currency") or "CNY")
        acct_mtd = float(acct["month_to_date"]) if acct.get("month_to_date") is not None else None
        acct_proj = float(acct["projected_month"]) if acct.get("projected_month") is not None else None
        acct_prepaid = float(acct.get("prepaid_month_to_date") or 0.0)
        acct_waived = acct.get("waiver_threshold") is not None and bool(acct.get("payg_waived"))
        if acct_mtd is not None:
            cur_mtd[cur] += acct_mtd
            cur_pay_mtd[cur] += acct_prepaid if acct_waived else acct_mtd
        if acct_proj is not None:
            cur_proj[cur] += acct_proj
            pay_proj = (
                float(acct["projected_payable"])
                if acct.get("projected_payable") is not None
                else (acct_prepaid if acct_waived else acct_proj)
            )
            cur_pay_proj[cur] += pay_proj
    all_curs = sorted(set(daily_by_cur) | set(cur_mtd) | set(cur_proj))
    cum_cur: dict[str, float] = {c: 0.0 for c in all_curs}
    cum_pay_cur: dict[str, float] = {c: 0.0 for c in all_curs}
    daily_curve: list[dict[str, Any]] = []
    future_span = max(1, month_days - today.day)
    for dnum in range(1, month_days + 1):
        is_fc = dnum > today.day
        vals: dict[str, float] = {}
        pay_vals: dict[str, float] = {}
        for c in all_curs:
            if not is_fc:
                if dnum == today.day:
                    cum_cur[c] = cur_mtd.get(c, cum_cur[c] + daily_by_cur[c].get(dnum, 0.0))
                    cum_pay_cur[c] = cur_pay_mtd.get(c, cum_pay_cur[c] + daily_pay_by_cur[c].get(dnum, 0.0))
                else:
                    cum_cur[c] += daily_by_cur[c].get(dnum, 0.0)
                    cum_pay_cur[c] += daily_pay_by_cur[c].get(dnum, 0.0)
                    if c in cur_mtd:
                        cum_cur[c] = min(cum_cur[c], cur_mtd[c])
                    if c in cur_pay_mtd:
                        cum_pay_cur[c] = min(cum_pay_cur[c], cur_pay_mtd[c])
                vals[c] = round(max(0.0, cum_cur[c]), 4)
                pay_vals[c] = round(max(0.0, cum_pay_cur[c]), 4)
            else:
                ratio = (dnum - today.day) / future_span
                base_v = cur_mtd.get(c, cum_cur[c])
                end_v = cur_proj.get(c, base_v)
                vals[c] = round(max(0.0, base_v + (end_v - base_v) * ratio), 4)
                pay_base = cur_pay_mtd.get(c, cum_pay_cur[c])
                pay_end = cur_pay_proj.get(c, pay_base)
                pay_vals[c] = round(max(0.0, pay_base + (pay_end - pay_base) * ratio), 4)
        daily_curve.append(
            {
                "day": dnum,
                "date": f"{cycle}-{dnum:02d}",
                "is_forecast": is_fc,
                "by_currency": vals,
                "payable_by_currency": pay_vals,
            }
        )
    # 月末最后一天 24 点前整月账单尚未真正结清（阿里云 T+1 / 小时出账滞后），
    # 无论实付是否已追平或反超预测，当天全天保留月末预测终点与标签，过零点切新月。
    if today.day >= month_days:
        daily_curve.append(
            {
                "day": month_days,
                "date": today.isoformat(),
                "is_forecast": True,
                "by_currency": {c: round(max(0.0, cur_proj.get(c, cur_mtd.get(c, 0.0))), 4) for c in all_curs},
                "payable_by_currency": {
                    c: round(max(0.0, cur_pay_proj.get(c, cur_pay_mtd.get(c, 0.0))), 4) for c in all_curs
                },
            }
        )

    return {
        "now_ts": int(now_ts or time.time()),
        "today": today.isoformat(),
        "cycle": cycle,
        "month_days": month_days,
        "today_day": today.day,
        "target_line": None,
        "last_refresh_at": last_refresh_at,
        "billing_enabled": billing.enabled(config),
        "params": global_params(config),
        "targets": targets,
        "items": items,
        "accounts": account_items,
        "daily_curve": daily_curve,
        "fx_rate": get_fx_rate(config),
        "has_data": any(
            int(item.get("days_observed") or 0) > 0 or item.get("month_to_date") is not None
            for item in items
        ),
    }


# --------------------------------------------------------------------------
# 组队推荐
# --------------------------------------------------------------------------

_CURRENCY_SIGN = {"CNY": "¥", "USD": "$", "HKD": "HK$", "JPY": "JP¥", "EUR": "€", "GBP": "£"}


def _money(value: float, currency: str) -> str:
    return f"{_CURRENCY_SIGN.get(currency, currency + ' ')}{value:.2f}"


def _max_daily_hours(budget_for_open: float, unit_sum: float, rem_today: float, future_days: int) -> float:
    """按「今日剩余 rem_today 小时 + future_days 个整日」反推每日最长开机时长。

    开机增量 = unit_sum × (min(X, rem_today) + X × future_days)；先按 X ≤ rem_today 解，
    超过今日可开机时长再按分段线性解，最后夹到 0–24。
    """
    if budget_for_open <= 0 or unit_sum <= 0:
        return 0.0
    if future_days <= 0:
        return max(0.0, min(24.0, rem_today, budget_for_open / unit_sum))
    x_small = budget_for_open / (unit_sum * (future_days + 1.0))
    if x_small <= rem_today:
        return max(0.0, min(24.0, x_small))
    x_large = (budget_for_open / unit_sum - rem_today) / float(future_days)
    return max(0.0, min(24.0, x_large))


def _member_payload(
    server: dict[str, Any],
    profile: dict[str, Any],
    *,
    account_site: str,
    currency: str,
    recommended_hours: float | None,
    recommended_month_hours: float | None,
    estimated_monthly: float | None,
    reason: str,
    target_line: float | None = None,
    target_source: str = "none",
    month_to_date_override: float | None = None,
) -> dict[str, Any]:
    return {
        "server_id": int(server["id"]),
        "label": server.get("label") or "",
        "site": account_site,
        "currency": currency,
        "stop_mode": repo.normalize_stop_mode(server.get("stop_mode")),
        "open_hourly": profile.get("open_hourly"),
        "open_hourly_p90": profile.get("open_hourly_p90"),
        "idle_hourly": profile.get("idle_hourly"),
        "idle_hourly_p90": profile.get("idle_hourly_p90"),
        "avg_daily_hours": profile.get("avg_daily_hours"),
        "current_projected_month": profile.get("projected_month"),
        "days_observed": int(profile.get("days_observed") or 0),
        "price_days_used": int(profile.get("price_days_used") or 0),
        "open_days_used": int(profile.get("open_days_used") or 0),
        "idle_days_used": int(profile.get("idle_days_used") or 0),
        "recommended_hours": recommended_hours,
        # 本月剩余可开机小时 = min(每日最长, 今日剩余) + 每日最长 × 之后整日天数
        "recommended_month_hours": recommended_month_hours,
        "month_to_date": (
            round(month_to_date_override, 6)
            if month_to_date_override is not None
            else profile.get("month_to_date")
        ),
        "estimated_monthly": estimated_monthly,
        "source": profile.get("source") or "none",
        "reason": reason,
        # 该成员实际生效的目标上限：实例级优先于账号（站点全局）目标上限
        "target_line": target_line,
        "target_source": target_source,
    }


def recommend(server_ids: list[int]) -> dict[str, Any]:
    """按目标上限给出每台实例的建议每日开机时长（读缓存，毫秒级）。

    口径与费用预测一致：只有开机 / 停机两个单价（近 N 天，N 默认 7），
    按天判定真实状态分别计算（开机日计入开机单价、停机日计入停机单价）。

    目标上限生效顺序：
    - 成员在费用分析里单独设了「实例目标上限」→ 按它自己的目标单独算建议；
    - 其余成员共用账号（站点级全局参数）目标上限，平分可开机预算；
    - 全月停机也要花 = 账号非计算项 + 组外实例计算费 + 普通停机成员的整月计算费；
    - 每多开机 1 小时多花 = 开机单价（建议内部用偏高的 P90 留余量）。
    """
    config = repo.get_settings()
    tz = _tz(config.get("timezone") or "Asia/Shanghai")
    now_local = dt.datetime.now(tz)
    today = now_local.date()
    now_hours = now_local.hour + now_local.minute / 60.0 + now_local.second / 3600.0
    cycle = billing.current_cycle(config)
    month_days = calendar.monthrange(today.year, today.month)[1]
    days = _fetch_days(today)
    price_days = _price_days(config)
    targets = load_targets()
    instance_targets = load_instance_targets()

    servers_by_id = {int(s["id"]): s for s in repo.list_servers()}
    selected: list[dict[str, Any]] = []
    seen: set[int] = set()
    for raw in server_ids or []:
        try:
            sid = int(raw or 0)
        except (TypeError, ValueError):
            continue
        if sid and sid not in seen and sid in servers_by_id:
            seen.add(sid)
            selected.append(servers_by_id[sid])
    if not selected:
        return {
            "month_days": month_days,
            "today": today.isoformat(),
            "target_line": None,
            "price_days": price_days,
            "accounts": [],
            "members": [],
        }

    hosting = _hosting_plan(list(servers_by_id.values()), today, month_days)
    states = {str(row["account_key"]): dict(row) for row in db.query("SELECT * FROM cost_accounts")}
    all_keys = {account_key(s) for s in servers_by_id.values()}
    rows_by = _window_rows(all_keys, days)

    # 按归并身份分桶：同站点同 OwnerID 的多个 AK 共用一个账号预算池
    groups: dict[str, list[dict[str, Any]]] = {}
    for server in selected:
        key = account_key(server)
        groups.setdefault(_account_identity(key, states.get(key)), []).append(server)
    bucket_keys: dict[str, list[str]] = {
        ident: [k for k in all_keys if _account_identity(k, states.get(k)) == ident]
        for ident in groups
    }

    accounts_out: list[dict[str, Any]] = []
    members_flat: list[dict[str, Any]] = []

    for ident, acct_servers in groups.items():
        keys_in = bucket_keys.get(ident) or sorted({account_key(s) for s in acct_servers})
        states_in = [states[k] for k in keys_in if states.get(k)]
        state = max(
            states_in,
            key=lambda st: (int(st.get("fetched_at") or 0), str(st.get("account_key") or "")),
            default=None,
        )
        canonical = str((state or {}).get("account_key") or keys_in[0])
        rows = _merge_rows([rows_by.get(k, []) for k in keys_in])
        site, currency = _site_currency(canonical, state, rows, repo.normalize_site(acct_servers[0].get("site")))
        observed_days = sorted({str(row["billing_date"]) for row in rows})
        observed = len(observed_days)
        today_s = today.isoformat()
        rate_today = _analysis_anchor_day(state, today, cycle, tz)
        rate_today_s = rate_today.isoformat()
        yesterday_s = (rate_today - dt.timedelta(days=1)).isoformat()
        fixed_seconds_map = _fixed_seconds_by_day(rows)
        has_fixed = any(sp >= 86340.0 for sp in fixed_seconds_map.values())
        complete_days = [
            d
            for d in observed_days
            if d < rate_today_s and (d < yesterday_s or not has_fixed or fixed_seconds_map.get(d, 0.0) >= 86340.0)
        ]
        rate_source_days = complete_days if complete_days else observed_days
        line = target_line_for(canonical, site, currency, targets)
        waiver = 0.5 if site == "international" else None
        if line is not None:
            limit_line: float | None = line
            limit_source = "global"
        elif waiver is not None:
            # 国际站未设目标上限时，按账号整月 < $0.50 免单线给建议时长
            limit_line = waiver
            limit_source = "waiver"
        else:
            limit_line = None
            limit_source = "none"

        # 同一实例被重复添加（多个 server 行指向同一 instance_id）：只让首条参与预算，其余沿用它的结果
        canonical_by_sid: dict[int, int] = {}
        unique_servers: list[dict[str, Any]] = []
        first_by_instance: dict[str, int] = {}
        for server in acct_servers:
            iid = str(server.get("instance_id") or "")
            if iid and iid in first_by_instance:
                canonical_by_sid[int(server["id"])] = first_by_instance[iid]
                continue
            if iid:
                first_by_instance[iid] = int(server["id"])
            unique_servers.append(server)

        profiles = [
            (
                server,
                _profile(
                    server,
                    rows,
                    today=today,
                    cycle=cycle,
                    month_days=month_days,
                    price_days=price_days,
                    hosting=hosting.get(int(server["id"])),
                    now_hours=now_hours,
                    rate_today=rate_today,
                ),
            )
            for server in unique_servers
        ]
        profile_by_sid = {
            int(server["id"]): profile for server, profile in profiles
        }

        recent = rate_source_days[-max(1, price_days):]
        if len(recent) < 2:
            recent = rate_source_days
        recent_set = set(recent)
        inst_ids = {
            str(server.get("instance_id") or "") for server in unique_servers if server.get("instance_id")
        }
        # 有计算项（云服务器）∪ 同账号已纳管实例集合：防止长期节省停机的纳管实例漏计系统盘固定费地板
        all_acct_monitored_ids = {
            str(s.get("instance_id") or "")
            for s in servers_by_id.values()
            if _account_identity(account_key(s), states.get(account_key(s))) == ident
            and s.get("instance_id")
        }
        compute_inst_ids = {str(r.get("instance_id") or "") for r in rows if is_compute(r)} | all_acct_monitored_ids
        non_compute_daily = 0.0
        other_compute_daily = 0.0
        if recent:
            for row in rows:
                if str(row["billing_date"]) not in recent_set:
                    continue
                if is_non_recurring_row(row):
                    continue
                pay = _f(row.get("pretax_amount"))
                iid = str(row.get("instance_id") or "")
                if is_compute(row):
                    if iid not in inst_ids:
                        other_compute_daily += pay
                elif not iid or iid in compute_inst_ids:
                    # 固定项只算云服务器实例（含未监控）与账号级空 ID 的；
                    # EIP 保有费这类无计算项的组外残留不计入，避免污染地板与建议
                    non_compute_daily += pay
            non_compute_daily /= len(recent)
            other_compute_daily /= len(recent)

        # 有实例目标上限的成员单独按自己的目标算；其余成员共用账号目标上限
        shared: list[tuple[dict[str, Any], dict[str, Any]]] = []
        own: list[tuple[dict[str, Any], dict[str, Any], float]] = []
        for server, profile in profiles:
            sid = int(server["id"])
            override = instance_targets.get(sid)
            if override is not None:
                own.append((server, profile, float(override)))
            else:
                shared.append((server, profile))

        measurable_shared: list[tuple[dict[str, Any], dict[str, Any], float]] = []
        variable: list[tuple[dict[str, Any], dict[str, Any], float]] = []
        normal_stop: list[tuple[dict[str, Any], dict[str, Any], float]] = []
        for server, profile in shared:
            if profile.get("is_prepaid"):
                continue
            mean_u = profile.get("open_hourly")
            p90_u = profile.get("open_hourly_p90") or mean_u
            if int(profile.get("days_observed") or 0) > 0 and p90_u and float(p90_u) > 0:
                measurable_shared.append((server, profile, float(p90_u)))
                if repo.normalize_stop_mode(server.get("stop_mode")) == "StopCharging":
                    variable.append((server, profile, float(p90_u)))
                else:
                    normal_stop.append((server, profile, float(p90_u)))

        own_only = bool(own) and not shared

        # ---- 月中视角：本月已出账单（含今日账本已出部分）+ 今天账本截至时刻到月底的剩余时间 ----
        today_iso = today.isoformat()
        today_sp = float(fixed_seconds_map.get(today_iso) or 0.0)
        if today_sp > 0:
            cutoff = max(0.0, min(24.0, today_sp / 3600.0))
        else:
            cutoff = 0.0
        rem_today = max(0.0, 24.0 - cutoff)
        future_days = max(0, month_days - today.day)
        # 昨日部分未出账 / 历史断档天的待补账天数只计入不可改变的保底地板，不扭曲今天起每日时长
        prior_unbilled_days = float(len(_unbilled_gap_day_nums(observed_days[-1] if observed_days else "", today)))
        for day_s in observed_days:
            if day_s.startswith(cycle) and yesterday_s <= day_s < today_iso and has_fixed:
                sp_prior = float(fixed_seconds_map.get(day_s) or 0.0)
                if 0 < sp_prior < 86340.0:
                    prior_unbilled_days += max(0.0, 86400.0 - sp_prior) / 86400.0
        rem_equiv_days = future_days + rem_today / 24.0 + prior_unbilled_days
        rem_total_hours = rem_today + 24.0 * future_days
        own_inst_ids = {
            str(s.get("instance_id") or "") for s, _p, _l in own if s.get("instance_id")
        }
        all_acct_servers = [
            s
            for s in servers_by_id.values()
            if _account_identity(account_key(s), states.get(account_key(s))) == ident
        ]
        unique_acct_iids = {
            (str(s.get("instance_id") or "") or f"sid:{s.get('id')}") for s in all_acct_servers
        }
        single_inst_acct = len(unique_acct_iids) <= 1
        raw_ov_mtd = (state or {}).get("overview_mtd")
        has_overview = raw_ov_mtd is not None and str((state or {}).get("overview_cycle") or "") == cycle
        ov_mtd = max(0.0, float(raw_ov_mtd)) if has_overview else None
        raw_ana_mtd = (state or {}).get("analysis_overview_mtd")
        has_analysis_ov = raw_ana_mtd is not None and str((state or {}).get("analysis_cycle") or "") == cycle
        raw_acct_mtd = sum(
            _f(row.get("pretax_amount"))
            for row in rows
            if str(row["billing_date"]).startswith(cycle)
            and str(row["billing_date"]) <= today_iso
        )
        own_mtd = sum(
            _f(row.get("pretax_amount"))
            for row in rows
            if str(row["billing_date"]).startswith(cycle)
            and str(row["billing_date"]) <= today_iso
            and str(row.get("instance_id") or "") in own_inst_ids
        )
        pool_prepaid_mtd = max(
            0.0,
            sum(
                _f(row.get("pretax_amount"))
                for row in rows
                if str(row["billing_date"]).startswith(cycle)
                and str(row["billing_date"]) <= today_iso
                and (is_subscription_row(row) or is_subscription_refund_row(row))
                and str(row.get("instance_id") or "") not in own_inst_ids
            ),
        )
        # 组队建议的预算基准与费用预测对齐：使用上次分析时刻的官网已出基线（含抹零优惠），
        # 并扣除包年包月一次性预付订单，避免预付大额订单挤占同账号按量机的可用时长预算。
        if has_analysis_ov:
            ana_acct_mtd: float | None = max(0.0, float(raw_ana_mtd))
        elif observed:
            ana_acct_mtd = raw_acct_mtd
        elif ov_mtd is not None:
            ana_acct_mtd = ov_mtd
        else:
            ana_acct_mtd = None
        if ana_acct_mtd is not None:
            month_mtd = ana_acct_mtd if not own_inst_ids else max(0.0, ana_acct_mtd - own_mtd)
        else:
            month_mtd = max(0.0, raw_acct_mtd - own_mtd)
        month_mtd = max(0.0, month_mtd - pool_prepaid_mtd)

        def _member_mtd(prof: dict[str, Any]) -> float:
            if single_inst_acct and ana_acct_mtd is not None:
                return ana_acct_mtd
            return float(prof.get("month_to_date") or 0.0)

        # 混合目标：实例目标成员的费用由它自己的目标管，账号里它们的固定项不再计入全局预算池地板
        own_fixed_daily = sum(
            float(p.get("fixed_hourly") or 0.0) * 24.0 for _s, p, _line in own
        )
        shared_fixed_daily = max(0.0, non_compute_daily - own_fixed_daily) if own else non_compute_daily
        floor_daily = shared_fixed_daily + other_compute_daily
        for _s, p, u in normal_stop:
            # 普通停机照收计算项：只补计算部分，固定项已在 non_compute_daily 里
            floor_daily += max(0.0, u - float(p.get("fixed_hourly") or 0.0)) * 24.0
        # base_monthly = 到月底剩余保底（从今天账本截至时刻到月底，不开机也要花的固定项 + 组外费用）
        base_monthly: float | None = floor_daily * rem_equiv_days

        def _over_limit_reason(floor: float, scope: str = "account") -> str:
            tail = (
                f"已超过国际站 {_money(limit_line, currency)} 免单线：本月无法免单"
                if limit_source == "waiver"
                else f"已超过{scope}目标上限 {_money(limit_line, currency)}：需要减成员、缩盘或去掉多余固定项"
            )
            return (
                f"本月已出 {_money(month_mtd, currency)}（含今日账本）+ 到月底保底 {_money(floor, currency)}（不开机也收）"
                + tail
            )

        feasible: bool | None = None
        reason = ""
        budget: float | None = None
        if own_only:
            # 所有成员都按各自的实例目标上限，账号层不参与预算池
            base_monthly = None
            feasible = None
            reason = ""
        elif not observed:
            feasible = None
            reason = "暂无账单数据，先到「模块 → 费用分析」重新分析"
            base_monthly = None
        elif not measurable_shared:
            if limit_line is not None and base_monthly is not None and month_mtd + base_monthly > limit_line:
                feasible = False
                reason = _over_limit_reason(base_monthly)
            else:
                feasible = None
                reason = "账单里没有按量开机记录，算不出开机时长建议"
        elif limit_line is None:
            # 未设上限（国内站）：不限制，可全天开机
            feasible = None
            reason = ""
        else:
            budget = limit_line - month_mtd - base_monthly
            if budget <= 0:
                feasible = False
                reason = _over_limit_reason(base_monthly)
            elif not variable:
                feasible = None
                reason = "组内实例均为普通停机，停机也照收规格费，改成节省停机后才能按目标上限定时长"
            else:
                feasible = True

        # sid -> (建议每天小时, 预估月费, 原因, 生效目标上限, 目标来源)
        recs: dict[int, tuple[float | None, float | None, str, float | None, str]] = {}
        shared_source = limit_source
        if feasible and budget is not None and variable:
            # 开机每多 1 小时的增量 = P90 开机单价 - 固定项小时费（固定项到月底照扣，已在 base_monthly 里）
            sum_u = sum(
                max(0.0, u - float(p.get("fixed_hourly") or 0.0)) for _s, p, u in variable
            )
            if sum_u <= 1e-12:
                # 算力实付为 0（例如全额抵扣/免费算力，仅收固定盘费）且预算充足，可全天 24 小时开机
                recommended = 24.0
            else:
                raw_x = _max_daily_hours(budget, sum_u, rem_today, future_days)
                # 向下取到 0.1 小时：宁可少开一点，也不要四舍五入后把预估顶过目标上限
                recommended = min(24.0, math.floor(max(0.0, raw_x) * 10.0) / 10.0)
            for server, profile, _u in variable:
                mean_u = float(profile.get("open_hourly") or profile.get("open_hourly_p90") or 0.0)
                idle_u = float(profile.get("idle_hourly") or profile.get("idle_hourly_p90") or 0.0)
                open_rem = min(recommended, rem_today) + recommended * future_days
                member_mtd = _member_mtd(profile)
                estimated = (
                    member_mtd
                    + open_rem * mean_u
                    + max(0.0, rem_total_hours - open_rem) * idle_u
                )
                recs[int(server["id"])] = (
                    recommended, round(estimated, 6), "", limit_line, shared_source
                )
        elif limit_source == "none" and variable:
            # 未设目标上限：每日最长 24 小时
            for server, profile, _u in variable:
                mean_u = float(profile.get("open_hourly") or profile.get("open_hourly_p90") or 0.0)
                member_mtd = _member_mtd(profile)
                estimated = member_mtd + rem_total_hours * mean_u
                recs[int(server["id"])] = (24.0, round(estimated, 6), "", None, "none")
        for server, profile, _u in normal_stop:
            idle_u = float(profile.get("idle_hourly") or profile.get("idle_hourly_p90") or 0.0)
            member_mtd = _member_mtd(profile)
            estimated = member_mtd + rem_total_hours * idle_u
            recs[int(server["id"])] = (
                None,
                round(estimated, 6),
                (
                    "该实例是普通停机，停机也照收规格费；改成节省停机才能按开机时长省费用"
                    if limit_source == "none"
                    else "该实例是普通停机，停机也照收规格费；改成节省停机才能按目标上限省时长费"
                ),
                limit_line,
                shared_source,
            )
        for server, profile in shared:
            sid = int(server["id"])
            if sid in recs:
                continue
            if profile.get("is_prepaid"):
                recs[sid] = (
                    None,
                    profile.get("projected_month"),
                    "包年包月预付实例不按开机时长计费，无需按预算限时长",
                    limit_line,
                    shared_source,
                )
            elif int(profile.get("days_observed") or 0) == 0:
                recs[sid] = (
                    None,
                    profile.get("projected_month"),
                    "这台实例暂无账单明细，先到费用分析重新分析",
                    limit_line,
                    shared_source,
                )
            else:
                recs[sid] = (
                    0.0 if feasible is False else None,
                    profile.get("projected_month"),
                    reason or "该实例暂无计算项小时单价，无法折算时长",
                    limit_line,
                    shared_source,
                )

        # 实例级目标上限：权重高于全局参数，按自己的预算单独推算建议时长
        for server, profile, own_line in own:
            sid = int(server["id"])
            if profile.get("is_prepaid"):
                recs[sid] = (
                    None,
                    profile.get("projected_month"),
                    "包年包月预付实例不按开机时长计费，无需按预算限时长",
                    own_line,
                    "instance",
                )
                continue
            stop = repo.normalize_stop_mode(server.get("stop_mode")) != "StopCharging"
            mean_u = profile.get("open_hourly")
            p90_u = profile.get("open_hourly_p90") or mean_u
            idle_u = float(profile.get("idle_hourly") or profile.get("idle_hourly_p90") or 0.0)
            if int(profile.get("days_observed") or 0) == 0:
                recs[sid] = (
                    None,
                    profile.get("projected_month"),
                    "这台实例暂无账单明细，先到费用分析重新分析",
                    own_line,
                    "instance",
                )
            elif stop:
                member_mtd = _member_mtd(profile)
                estimated = member_mtd + rem_total_hours * idle_u
                recs[sid] = (
                    None,
                    round(estimated, 6),
                    "该实例是普通停机，停机也照收规格费；改成节省停机才能按目标上限省时长费",
                    own_line,
                    "instance",
                )
            elif not mean_u or not p90_u:
                fixed_u = float(profile.get("fixed_hourly") or 0.0)
                own_prepaid = max(0.0, float(profile.get("prepaid_month_to_date") or 0.0))
                member_mtd = max(0.0, _member_mtd(profile) - own_prepaid)
                base = member_mtd + fixed_u * rem_total_hours
                if base > own_line:
                    recs[sid] = (
                        0.0,
                        round(base, 6),
                        f"本月已出 {_money(member_mtd, currency)} + 到月底保底 {_money(fixed_u * rem_total_hours, currency)}（不开机也收）已超过实例目标上限 {_money(own_line, currency)}",
                        own_line,
                        "instance",
                    )
                else:
                    recs[sid] = (
                        None,
                        profile.get("projected_month"),
                        "账单里没有按量开机记录，算不出开机时长建议",
                        own_line,
                        "instance",
                    )
            else:
                fixed_u = float(profile.get("fixed_hourly") or 0.0)
                uplift_u = max(0.0, float(p90_u) - fixed_u)
                own_prepaid = max(0.0, float(profile.get("prepaid_month_to_date") or 0.0))
                member_mtd = max(0.0, _member_mtd(profile) - own_prepaid)
                floor_rem = fixed_u * rem_total_hours
                base = member_mtd + floor_rem
                own_budget = own_line - base
                if own_budget <= 0:
                    recs[sid] = (
                        0.0,
                        round(base, 6),
                        f"本月已出 {_money(member_mtd, currency)} + 到月底保底 {_money(floor_rem, currency)}（不开机也收）已超过实例目标上限 {_money(own_line, currency)}",
                        own_line,
                        "instance",
                    )
                elif uplift_u <= 1e-12:
                    estimated = member_mtd + rem_total_hours * float(mean_u)
                    recs[sid] = (24.0, round(estimated, 6), "", own_line, "instance")
                else:
                    raw_x = _max_daily_hours(own_budget, uplift_u, rem_today, future_days)
                    rec = min(24.0, math.floor(max(0.0, raw_x) * 10.0) / 10.0)
                    open_rem = min(rec, rem_today) + rec * future_days
                    estimated = (
                        member_mtd
                        + open_rem * float(mean_u)
                        + max(0.0, rem_total_hours - open_rem) * idle_u
                    )
                    rec_reason = (
                        ""
                        if rec > 0
                        else f"实例目标上限 {_money(own_line, currency)} 不足以覆盖开机费，建议先调高"
                    )
                    recs[sid] = (rec, round(estimated, 6), rec_reason, own_line, "instance")

        # 重复添加的同一实例沿用首条记录的建议结果
        for dup_sid, canon_sid in canonical_by_sid.items():
            recs[dup_sid] = recs[canon_sid]
            profile_by_sid[dup_sid] = profile_by_sid[canon_sid]

        members_out: list[dict[str, Any]] = []
        for server in acct_servers:
            sid = int(server["id"])
            hours, estimated, member_reason, member_target, member_source = recs[sid]
            rec_month_hours = (
                round(min(hours, rem_today) + hours * future_days, 2)
                if hours is not None
                else None
            )
            members_out.append(
                _member_payload(
                    server,
                    profile_by_sid[sid],
                    account_site=site,
                    currency=currency,
                    recommended_hours=hours,
                    recommended_month_hours=rec_month_hours,
                    estimated_monthly=estimated,
                    reason=member_reason,
                    target_line=member_target,
                    target_source=member_source,
                    month_to_date_override=(
                        _member_mtd(profile_by_sid[sid])
                        if single_inst_acct and (has_overview or observed)
                        else None
                    ),
                )
            )
        members_flat.extend(members_out)

        accounts_out.append(
            {
                "key": canonical,
                "site": site,
                "currency": currency,
                "target_line": None if own_only else line,
                "waiver_threshold": waiver,
                "limit_source": "instance" if own_only else limit_source,
                "instance_targets_only": own_only,
                "feasible": feasible,
                "reason": reason,
                # 月中口径：本月已出（含今日账本） / 到月底剩余保底 / 剩余可用于开机的预算
                "month_to_date": round(month_mtd, 6) if observed else None,
                "base_monthly": round(base_monthly, 6) if base_monthly is not None else None,
                "budget_monthly": round(budget, 6) if budget is not None else None,
                "ledger_cutoff_hours": round(cutoff, 2),
                "remaining_today_hours": round(rem_today, 2),
                "future_days": future_days,
                "days_observed": observed,
                "price_days": price_days,
                "members": members_out,
            }
        )

    accounts_out.sort(key=lambda item: (0 if item["site"] == "international" else 1, item["currency"]))
    return {
        "month_days": month_days,
        "today": today.isoformat(),
        "target_line": None,
        "price_days": price_days,
        "accounts": accounts_out,
        "members": members_flat,
    }
