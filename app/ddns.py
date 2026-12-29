"""DDNS 多服务商驱动。

支持四家：Cloudflare / 阿里云 AliDNS / 腾讯云 DNSPod / 通用 Webhook。
所有驱动共用同一套结果语义（已同步 / IP 无效跳过 / 获取 ID 失败 / 更新失败），
上层 dns.py 按每条记录的 provider 选择驱动；provider 为空时回落默认服务商。

设计约定：
  - 各服务商的凭据放在同一份 settings 配置里（ddns_cf_* / ddns_ali_* /
    ddns_dnspod_* / ddns_webhook_*），不再依赖「全局只有一家」的旧结构；
  - 云上尚无 A 记录时，首次同步自动创建；
  - 更换 IP 用的 snapshot_ip / move_ip 返回/接收「不透明字段」，由各驱动自己解释。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import socket
import time
import urllib.parse
import uuid
from dataclasses import dataclass

import requests

from . import settings

log = logging.getLogger("cdt-management.ddns")

API = "https://api.cloudflare.com/client/v4"
ALI_API = "https://alidns.aliyuncs.com/"
DNSPOD_API = "https://dnspod.tencentcloudapi.com/"

PROVIDERS = ("cloudflare", "aliyun", "dnspod", "webhook")
PROVIDER_LABELS = {
    "cloudflare": "Cloudflare",
    "aliyun": "阿里云 DNS",
    "dnspod": "DNSPod",
    "webhook": "Webhook",
}

STATUS_SYNCED = "✅ 已同步"
# IP 没变、不需要动记录：对外文案和「已同步」统一，通知和事件进度里出现「无变化」
# 反而让用户以为没查。内部靠 DDNSResult.changed 区分，不靠文案。
STATUS_UNCHANGED = "✅ 已同步"
STATUS_INVALID_IP = "⚠️ IP 无效跳过"
STATUS_NO_RECORD_ID = "❌ 获取 ID 失败"
STATUS_UPDATE_FAILED = "❌ 更新失败"
# 状态值是「短句」：后面经常跟在「DDNS：」前缀后面（事件进度、通知里的
# `┃ ☁️ DDNS：…`），再带一个 DDNS 就重复了。概览那一行另由
# dns.STATUS_DISABLED_BRIEF 补前缀，和「✅ DDNS已同步（…）」对齐。
STATUS_DISABLED = "⏸ 未启用"
STATUS_ERROR = "❌ 同步异常"


class ProviderError(ValueError):
    """服务商 API 返回的业务错误（带 code 便于区分「域名不存在」这类预期错误）。"""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class DDNSResult:
    status: str
    detail: str = ""
    changed: bool = False
    ip: str = ""
    # 更新前记录里的值：事件详情要写「旧 → 新」，通知里也能看出改了什么。
    # verify=True 时取自云端实时内容；其余情况取本地缓存的上次 IP。
    previous: str = ""
    # 云端标识：同步成功时回填到记录账本，删除云端记录时直接用，免得多打一次查询
    zone_id: str = ""
    record_id: str = ""
    # 这次是不是在云端新建了 A 记录（首次同步自动创建）
    created: bool = False

    def __str__(self):  # 直接塞进通知文案
        return self.status


# --------------------------------------------------------------------------
# 服务商选择与配置
# --------------------------------------------------------------------------

def normalize_provider(value: str | None) -> str:
    text = str(value or "").strip().lower()
    return text if text in PROVIDERS else ""


def provider_label(provider: str) -> str:
    return PROVIDER_LABELS.get(normalize_provider(provider) or "cloudflare", "DNS")


def default_provider(config: dict[str, str]) -> str:
    """没有显式服务商的旧记录回落到哪一家。

    老版本只有 ddns_provider 一个全局值（默认 cloudflare），沿用这个字段即可，
    不需要数据迁移。
    """
    return normalize_provider(config.get("ddns_provider")) or "cloudflare"


def resolve_provider(config: dict[str, str], provider: str | None = None) -> str:
    return normalize_provider(provider) or default_provider(config)


def provider_configured(config: dict[str, str], provider: str) -> bool:
    prov = normalize_provider(provider)
    if prov == "cloudflare":
        mode = (config.get("ddns_cf_auth_mode") or "token").strip().lower()
        if mode == "global_key":
            return bool(
                (config.get("ddns_cf_email") or "").strip()
                and (config.get("ddns_cf_key") or "").strip()
            )
        return bool((config.get("ddns_cf_token") or "").strip())
    if prov == "aliyun":
        return bool(
            (config.get("ddns_ali_access_key_id") or "").strip()
            and (config.get("ddns_ali_access_key_secret") or "").strip()
        )
    if prov == "dnspod":
        return bool(
            (config.get("ddns_dnspod_secret_id") or "").strip()
            and (config.get("ddns_dnspod_secret_key") or "").strip()
        )
    if prov == "webhook":
        return bool((config.get("ddns_webhook_url") or "").strip())
    return False


def configured_providers(config: dict[str, str]) -> list[str]:
    return [item for item in PROVIDERS if provider_configured(config, item)]


def ttl_of(config: dict[str, str], provider: str) -> int:
    """各服务商的默认 TTL：Cloudflare 沿用旧的 ddns_ttl（默认 60），其余默认 600。"""
    prov = normalize_provider(provider) or "cloudflare"
    if prov == "cloudflare":
        raw = config.get("ddns_cf_ttl") or config.get("ddns_ttl") or "60"
        fallback = 60
    elif prov == "aliyun":
        raw = config.get("ddns_ali_ttl") or config.get("ddns_aliyun_ttl") or "600"
        fallback = 600
    elif prov == "dnspod":
        raw = config.get("ddns_dnspod_ttl") or "600"
        fallback = 600
    else:
        raw = config.get("ddns_webhook_ttl") or "600"
        fallback = 600
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = fallback
    return max(1, min(value, 86400))


# --------------------------------------------------------------------------
# 记录名
# --------------------------------------------------------------------------

def is_valid_record(name: str) -> bool:
    """能不能当域名用：至少一层点、不带空白。

    加这一层是因为 records() 的结果会直接拿去删绑定表 —— 把库里写坏的值
    （比如 "not json at all"）当成记录名，会先把真记录删掉，再建一条垃圾行。
    """
    name = (name or "").strip()
    return bool(name) and "." in name and not any(ch.isspace() for ch in name)


def parse_records(config: dict[str, str]) -> list[str] | None:
    """解析 ddns_records 里的记录名。

    返回 None 表示「值在、但读不懂」（不是列表，或列表里混了不是域名的东西）。
    调用方必须把 None 和空列表分开：空列表是用户清空，None 是配置坏了 ——
    后者不许拿来删绑定表，否则手改一次库就把所有域名解绑了。
    """
    raw = (config.get("ddns_records") or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        # 手改过配置文件、写成一行一条的也认
        parsed = raw.splitlines()
    if not isinstance(parsed, list):
        return None
    items = [str(item).strip().lower().rstrip(".") for item in parsed]
    items = [item for item in items if item]
    if any(not is_valid_record(item) for item in items):
        return None
    return items


def records(config: dict[str, str]) -> list[str]:
    """全部 DDNS 记录名。第一条是默认记录：单机保活和没单独指定域名的换班组都用它。

    ddns_records 存 JSON 数组；老库里只有单条 ddns_record 时自动当成一条，
    所以升级不需要迁移脚本。
    """
    items = parse_records(config)
    if items is None:
        # 读不懂就当没有：展示层退回「未配置」，不把垃圾值当域名去解析
        items = []
    if not items:
        single = (config.get("ddns_record") or "").strip().lower().rstrip(".")
        if is_valid_record(single):
            items = [single]
    # 去重但保留顺序
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        norm = item.strip().lower().rstrip(".")
        if norm and norm not in seen:
            seen.add(norm)
            unique.append(norm)
    return unique


def default_record(config: dict[str, str]) -> str:
    items = records(config)
    return items[0] if items else ""


def _record_of(config: dict[str, str], record: str | None = None) -> str:
    return (record or "").strip() or default_record(config)


def _force_ipv4() -> None:
    try:
        import requests.packages.urllib3.util.connection as conn

        conn.allowed_gai_family = lambda: socket.AF_INET
    except Exception:
        pass


def is_public_ipv4(value: str) -> bool:
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return False
    return address.version == 4 and not (
        address.is_private or address.is_loopback or address.is_link_local or address.is_reserved
    )


def _retry_sleep(attempt: int, attempts: int = 3) -> None:
    if attempt < attempts:
        time.sleep(1)


# --------------------------------------------------------------------------
# 通用：按域名逐级剥离根域（阿里云 / DNSPod 创建新记录时需要 Domain + RR）
# --------------------------------------------------------------------------

def _zone_candidates(record: str) -> list[tuple[str, str]]:
    """从最具体的根域往最宽推：a.b.example.com -> (b.example.com, a) / (example.com, a.b)。

    不能简单取最后两段：com.cn / co.uk 这类多级后缀会把根域算错。
    真正的根域由各驱动调用「查询域名信息」接口校验，这里只负责给出候选顺序。
    """
    parts = [part for part in record.strip().strip(".").split(".") if part]
    if len(parts) < 2:
        return []
    pairs: list[tuple[str, str]] = []
    for index in range(0, len(parts) - 1):
        zone = ".".join(parts[index:])
        if "." not in zone:
            break
        rr = "@" if index == 0 else ".".join(parts[:index])
        pairs.append((zone, rr))
    return pairs


# --------------------------------------------------------------------------
# Cloudflare
# --------------------------------------------------------------------------

def _headers(config: dict[str, str]) -> dict[str, str]:
    mode = (config.get("ddns_cf_auth_mode") or "token").strip().lower()
    if mode == "global_key":
        email = (config.get("ddns_cf_email") or "").strip()
        key = (config.get("ddns_cf_key") or "").strip()
        if not email or not key:
            raise ValueError("Cloudflare Global API Key 模式需要同时填写邮箱和 Key")
        return {"X-Auth-Email": email, "X-Auth-Key": key, "Content-Type": "application/json"}
    token = (config.get("ddns_cf_token") or "").strip()
    if not token:
        raise ValueError("Cloudflare API Token 未配置")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


_ZONE_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}
_ZONE_CACHE_TTL = 300


def clear_zone_cache() -> None:
    """清空 Zone 列表缓存（保存/切换 Token 后可调）。"""
    _ZONE_CACHE.clear()


def _zone_cache_key(headers: dict[str, str]) -> str:
    raw = "|".join(
        sorted(
            f"{key.lower()}:{value}"
            for key, value in headers.items()
            if key.lower() in ("authorization", "x-auth-email", "x-auth-key")
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cf_permission_denied(status_code: int, payload: dict) -> bool:
    if status_code in (401, 403):
        return True
    codes = {
        str((item or {}).get("code") or "")
        for item in (payload.get("errors") or [])
        if isinstance(item, dict)
    }
    # 9109 Invalid access token / 10000 认证失败 / 6003/6103 权限不足等
    return bool(codes & {"9109", "10000", "10001", "6003", "6100", "6103"})


def _cf_zones(headers: dict[str, str]) -> list[dict[str, str]]:
    """拉取 Token 可见的 Zone 列表（带缓存），按记录名后缀最长匹配。"""
    key = _zone_cache_key(headers)
    now = time.time()
    cached = _ZONE_CACHE.get(key)
    if cached and now - cached[0] < _ZONE_CACHE_TTL:
        return cached[1]
    zones: list[dict[str, str]] = []
    page = 1
    total_pages = 1
    while page <= total_pages and page <= 20:
        response = requests.get(
            f"{API}/zones",
            headers=headers,
            params={"per_page": 50, "page": page, "status": "active"},
            timeout=settings.HTTP_TIMEOUT,
        )
        payload = _safe_json(response) if response.content else {}
        if response.status_code != 200 or not payload.get("success"):
            if _cf_permission_denied(response.status_code, payload):
                raise ValueError(
                    "Token 无法读取域名列表：请给 Token 加 Zone:Read 权限，或手动填写 Zone ID"
                )
            raise ValueError(
                f"无法读取 Cloudflare 域名列表（HTTP {response.status_code}）：请检查 Token，或手动填写 Zone ID"
            )
        for item in payload.get("result") or []:
            name = str(item.get("name") or "").strip().lower().rstrip(".")
            zone_id = str(item.get("id") or "")
            if name and zone_id:
                zones.append({"id": zone_id, "name": name})
        info = payload.get("result_info") or {}
        try:
            total_pages = int(info.get("total_pages") or 1)
        except (TypeError, ValueError):
            total_pages = 1
        page += 1
    _ZONE_CACHE[key] = (time.time(), zones)
    return zones


def _resolve_zone_id(headers: dict[str, str], config: dict[str, str], record: str) -> str:
    zone_id = (config.get("ddns_zone_id") or "").strip()
    if zone_id:
        return zone_id
    if not record:
        raise ValueError("DDNS 记录名未配置")
    name = record.strip().strip(".").lower()
    zones = _cf_zones(headers)
    # 最长后缀匹配：a.b.example.co.uk 同时能匹配 example.co.uk / co.uk，
    # 取最长的那条才是真正的根域；多根域共用一个 Token 也能各自落到自己的 Zone。
    matched = [
        zone for zone in zones
        if name == zone["name"] or name.endswith("." + zone["name"])
    ]
    if not matched:
        raise ValueError(
            f"无法自动识别 {record} 的 Zone ID：请确认域名已托管在 Cloudflare，"
            "并给 Token 加 Zone:Read 权限，或手动填写 Zone ID"
        )
    best = max(matched, key=lambda zone: len(zone["name"]))
    return best["id"]


def _safe_json(response: requests.Response) -> dict[str, Any]:
    """安全解析响应 JSON；网关返回 HTML 502/503 时回退空字典，由外层 HTTP 状态码统一报错。"""
    if not response.content:
        return {}
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _find_record(
    headers: dict[str, str], zone_id: str, record: str, *, unique: bool = False,
) -> tuple[str, str] | None:
    """查询记录，返回 (记录 ID, 当前指向的 IP)。查询失败抛错，不返回 None 误导上层新建重复记录。"""
    response = requests.get(
        f"{API}/zones/{zone_id}/dns_records",
        headers=headers,
        params={"name": record, "type": "A"},
        timeout=settings.HTTP_TIMEOUT,
    )
    payload = _safe_json(response)
    if response.status_code != 200 or not payload.get("success"):
        log.warning("查询 DNS 记录失败 HTTP %s", response.status_code)
        raise ProviderError(f"查询 Cloudflare DNS 失败（HTTP {response.status_code}）")
    items = payload.get("result") or []
    if items:
        # unique：换 IP 时必须确认只有一条 A 记录，多条时不能瞎挑一条改
        if unique and (len(items) != 1 or (payload.get("result_info") or {}).get("total_count", 1) != 1):
            raise ValueError(f"{record} 有多条 A 记录，无法安全切换 IP")
        item = items[0]
        return str(item["id"]), str(item.get("content") or "")
    return None


def _cf_snapshot(config: dict[str, str], name: str, mock_ip: str) -> dict[str, str]:
    headers = _headers(config)
    zone_id = _resolve_zone_id(headers, config, name)
    record = _find_record(headers, zone_id, name, unique=True)
    if record is None:
        raise ValueError(f"无法读取 {name} 的 Cloudflare A 记录")
    record_id, ip = record
    return {"name": name, "ip": ip, "record_id": record_id, "zone_id": zone_id, "provider": "cloudflare"}


def _cf_move(config: dict[str, str], record: dict[str, str], previous: str, ip: str) -> str:
    headers = _headers(config)
    url = f"{API}/zones/{record['zone_id']}/dns_records/{record['record_id']}"
    last_error = ""
    for attempt in range(3):
        try:
            response = requests.get(url, headers=headers, timeout=settings.HTTP_TIMEOUT)
            response.raise_for_status()
            payload = _safe_json(response)
            result = payload.get("result") or {}
            if (
                not payload.get("success")
                or str(result.get("name") or "").strip(".").lower() != record["name"].strip(".").lower()
                or result.get("type") != "A" or not result.get("content")
            ):
                raise ValueError(f"{record['name']} 的 Cloudflare 记录已变更")
            current = str(result["content"])
            if current != previous:
                return current
            if attempt < 2:
                response = requests.patch(
                    url, headers=headers, json={"content": ip}, timeout=settings.HTTP_TIMEOUT,
                )
                response.raise_for_status()
                payload = _safe_json(response)
                if payload.get("success") and (payload.get("result") or {}).get("content") == ip:
                    return ip
                last_error = "Cloudflare 未确认写入"
        except (ValueError, requests.RequestException) as exc:
            last_error = str(exc)
        _retry_sleep(attempt)
    raise ValueError(f"无法确认 {record['name']} 的 DNS 已更新（{last_error or '仍指向先前的 IP'}）")


def _cf_sync(ip: str, name: str, config: dict[str, str], *, force: bool, verify: bool) -> DDNSResult:
    # 认证/Zone 这类配置问题重试也没用，先一次性判掉，别白等 6 秒
    try:
        headers = _headers(config)
        zone_id = _resolve_zone_id(headers, config, name)
    except ValueError as exc:
        return DDNSResult(STATUS_ERROR, str(exc), ip=ip)
    except Exception as exc:  # noqa: BLE001 - 网络异常
        log.warning("DDNS 初始化失败: %s", exc)
        return DDNSResult(STATUS_ERROR, f"无法连接 Cloudflare：{exc}", ip=ip)

    ttl = ttl_of(config, "cloudflare")
    proxied = config.get("ddns_proxied") == "1"
    last_error = ""
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            found = _find_record(headers, zone_id, name)
            if not found:
                # 云端还没有这条 A 记录：首次同步时自动创建
                response = requests.post(
                    f"{API}/zones/{zone_id}/dns_records",
                    headers=headers,
                    json={"type": "A", "name": name, "content": ip, "ttl": ttl, "proxied": proxied},
                    timeout=settings.HTTP_TIMEOUT,
                )
                payload = _safe_json(response)
                if response.status_code == 200 and payload.get("success"):
                    log.info("DDNS 创建记录成功 %s -> %s", name, ip)
                    created_id = str((payload.get("result") or {}).get("id") or "")
                    return DDNSResult(
                        STATUS_SYNCED, f"{name} → {ip}", changed=True, ip=ip, previous="",
                        zone_id=zone_id, record_id=created_id, created=True,
                    )
                last_error = f"创建记录失败：HTTP {response.status_code}"
                log.warning("DDNS 第 %s 次更新失败: %s", attempt, last_error)
                _retry_sleep(attempt, attempts)
                continue
            record_id, current = found

            # 已查到云端真实值：CF 上就是这台机器的 IP，非强制同步直接跳过 PUT，
            # 既不白白刷新修改时间，也不会在事件里误报「已更新」。
            if not force and current == ip:
                log.info("DDNS 已是最新 %s -> %s，跳过更新", name, ip)
                return DDNSResult(
                    STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=current,
                    zone_id=zone_id, record_id=record_id,
                )

            response = requests.put(
                f"{API}/zones/{zone_id}/dns_records/{record_id}",
                headers=headers,
                json={"type": "A", "name": name, "content": ip, "ttl": ttl, "proxied": proxied},
                timeout=settings.HTTP_TIMEOUT,
            )
            payload = _safe_json(response)
            if response.status_code == 200 and payload.get("success"):
                log.info("DDNS 更新成功 %s -> %s", name, ip)
                return DDNSResult(
                    STATUS_SYNCED, f"{name} → {ip}", changed=True, ip=ip, previous=current,
                    zone_id=zone_id, record_id=record_id,
                )
            last_error = f"HTTP {response.status_code}"
            log.warning("DDNS 第 %s 次更新失败: %s", attempt, last_error)
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            log.warning("DDNS 第 %s 次更新异常: %s", attempt, exc)
        _retry_sleep(attempt, attempts)

    failed = _failure_result(last_error, ip)
    failed.zone_id = zone_id
    return failed


def _cf_test(config: dict[str, str], names: list[str]) -> DDNSResult:
    headers = _headers(config)
    if names:
        zones: list[str] = []
        missing: list[str] = []
        for name in names:
            zone_id = _resolve_zone_id(headers, config, name)
            zones.append(zone_id)
            if not _find_record(headers, zone_id, name):
                missing.append(name)
        if missing:
            return DDNSResult(STATUS_NO_RECORD_ID, f"{'、'.join(missing)} 未找到 A 记录")
        detail = (
            f"Zone {zones[0][:8]}… / {names[0]} 已就绪"
            if len(names) == 1
            else f"{len(names)} 条记录均就绪"
        )
        return DDNSResult("✅ 连接正常", detail)
    # 没有记录（配置弹窗里测试凭据）：验证凭据与权限
    zone_id = (config.get("ddns_zone_id") or "").strip()
    if zone_id:
        # 手填了 Zone ID：只给 Zone.DNS:Edit 也能测（读该 Zone 的记录列表）
        response = requests.get(
            f"{API}/zones/{zone_id}/dns_records",
            headers=headers,
            params={"per_page": 1},
            timeout=settings.HTTP_TIMEOUT,
        )
        payload = _safe_json(response) if response.content else {}
        if response.status_code != 200 or not payload.get("success"):
            if _cf_permission_denied(response.status_code, payload):
                raise ValueError(
                    "Token 无法访问该 Zone：需要 Zone.DNS:Edit 权限，或 Zone ID 不正确"
                )
            raise ValueError(f"Cloudflare 返回 HTTP {response.status_code}，请检查 Token / 权限")
        return DDNSResult("✅ 连接正常", f"Token 有效，可读写 Zone {zone_id[:8]}… 的 DNS 记录")
    zones = _cf_zones(headers)
    return DDNSResult("✅ 连接正常", f"Token 有效，可见 {len(zones)} 个域名")


# --------------------------------------------------------------------------
# 阿里云 AliDNS（RPC 签名 HMAC-SHA1）
# --------------------------------------------------------------------------

def _ali_credentials(config: dict[str, str]) -> tuple[str, str]:
    ak = (config.get("ddns_ali_access_key_id") or "").strip()
    sk = (config.get("ddns_ali_access_key_secret") or "").strip()
    if not ak or not sk:
        raise ValueError("阿里云 AccessKey ID / Secret 未配置")
    return ak, sk


def _percent_encode(value: object) -> str:
    return urllib.parse.quote(str(value), safe="~")


def _ali_signature(params: dict[str, str], secret: str) -> str:
    canonical = "&".join(
        f"{_percent_encode(key)}={_percent_encode(params[key])}" for key in sorted(params)
    )
    string_to_sign = "GET&%2F&" + _percent_encode(canonical)
    digest = hmac.new((secret + "&").encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def _ali_call(config: dict[str, str], action: str, **extra: object) -> dict:
    ak, sk = _ali_credentials(config)
    params: dict[str, str] = {
        "AccessKeyId": ak,
        "Action": action,
        "Format": "JSON",
        "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": uuid.uuid4().hex,
        "SignatureVersion": "1.0",
        "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "Version": "2015-01-09",
    }
    for key, value in extra.items():
        if value is not None:
            params[key] = str(value)
    params["Signature"] = _ali_signature(params, sk)
    query = "&".join(f"{_percent_encode(key)}={_percent_encode(params[key])}" for key in sorted(params))
    try:
        response = requests.get(f"{ALI_API}?{query}", timeout=settings.HTTP_TIMEOUT)
    except requests.RequestException as exc:
        # requests 异常会携带完整签名 URL（含 AccessKeyId 与 Signature），绝不原样外抛
        raise ProviderError(f"无法连接阿里云 DNS（{exc.__class__.__name__}）", "NetworkError") from exc
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if response.status_code != 200 or (isinstance(payload, dict) and payload.get("Code")):
        code = str(payload.get("Code") or "") if isinstance(payload, dict) else ""
        message = str(payload.get("Message") or "") if isinstance(payload, dict) else ""
        raise ProviderError(message or f"阿里云 DNS 返回 HTTP {response.status_code}", code)
    return payload if isinstance(payload, dict) else {}


def _ali_records(config: dict[str, str], name: str) -> list[dict]:
    # 阿里云 DescribeSubDomainRecords 限制 PageSize 上限 100（传 500 会报 InvalidParameter）
    collected: list[dict] = []
    page = 1
    page_size = 100
    while page <= 20:
        payload = _ali_call(
            config,
            "DescribeSubDomainRecords",
            SubDomain=name,
            Type="A",
            PageNumber=page,
            PageSize=page_size,
        )
        items = ((payload.get("DomainRecords") or {}).get("Record")) or []
        for item in items:
            if str(item.get("Type") or "A").upper() == "A":
                collected.append(item)
        try:
            total = int(payload.get("TotalCount") or 0)
        except (TypeError, ValueError):
            total = 0
        if not items or len(items) < page_size or (total > 0 and page * page_size >= total):
            break
        page += 1
    return collected


def _ali_zone(config: dict[str, str], name: str) -> tuple[str, str]:
    errors: list[str] = []
    for zone, rr in _zone_candidates(name):
        try:
            _ali_call(config, "DescribeDomainInfo", DomainName=zone)
            return zone, rr
        except ProviderError as exc:
            errors.append(f"{zone}: {exc}")
        except requests.RequestException as exc:
            raise ProviderError(f"无法连接阿里云 DNS：{exc}") from exc
    raise ProviderError(f"无法识别 {name} 的根域名，请确认域名已添加到阿里云 DNS" + (f"（{errors[0]}）" if errors else ""))


def _ali_ttl_value(record: dict | None, config: dict[str, str]) -> int:
    if record is not None:
        try:
            value = int(record.get("TTL") or 0)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    return ttl_of(config, "aliyun")


def _ali_snapshot(config: dict[str, str], name: str, mock_ip: str) -> dict[str, str]:
    records = _ali_records(config, name)
    if len(records) != 1:
        msg = "有多条 A 记录，无法安全切换 IP" if records else "未找到 A 记录"
        raise ValueError(f"无法读取 {name} 的阿里云 DNS 记录：{msg}")
    item = records[0]
    return {
        "name": name,
        "ip": str(item.get("Value") or ""),
        "record_id": str(item.get("RecordId") or ""),
        "rr": str(item.get("RR") or ""),
        "provider": "aliyun",
    }


def _ali_move(config: dict[str, str], record: dict[str, str], previous: str, ip: str) -> str:
    last_error = ""
    for attempt in range(3):
        try:
            records = _ali_records(config, record["name"])
            found = next((item for item in records if str(item.get("RecordId") or "") == record.get("record_id")), None)
            if found is None:
                raise ValueError(f"{record['name']} 的阿里云 DNS 记录已变更")
            current = str(found.get("Value") or "")
            if current != previous:
                return current
            if attempt < 2:
                _ali_call(
                    config, "UpdateDomainRecord",
                    RecordId=record["record_id"],
                    RR=str(found.get("RR") or record.get("rr") or "@"),
                    Type="A", Value=ip, TTL=_ali_ttl_value(found, config),
                    Line=str(found.get("Line") or "default"),
                )
                after = _ali_records(config, record["name"])
                match = next((item for item in after if str(item.get("RecordId") or "") == record.get("record_id")), None)
                if match is not None and str(match.get("Value") or "") == ip:
                    return ip
                last_error = "阿里云 DNS 未确认写入"
        except ProviderError as exc:
            last_error = str(exc)
        except requests.RequestException as exc:
            last_error = str(exc)
        _retry_sleep(attempt)
    raise ValueError(f"无法确认 {record['name']} 的 DNS 已更新（{last_error or '仍指向先前的 IP'}）")


def _ali_is_auth_error(exc: ProviderError) -> bool:
    code = (exc.code or "").lower()
    return any(
        token in code
        for token in ("invalidaccesskey", "signaturedoesnotmatch", "forbidden", "unauthorized", "accessdenied")
    )


def _ali_sync(ip: str, name: str, config: dict[str, str], *, force: bool, verify: bool) -> DDNSResult:
    try:
        _ali_credentials(config)
    except ValueError as exc:
        return DDNSResult(STATUS_ERROR, str(exc), ip=ip)

    last_error = ""
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            records = _ali_records(config, name)
            if records:
                current = str(records[0].get("Value") or "")
                meta = {
                    "zone_id": str(records[0].get("DomainName") or ""),
                    "record_id": str(records[0].get("RecordId") or ""),
                }
                if not force and current == ip:
                    return DDNSResult(
                        STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=current, **meta,
                    )
                try:
                    _ali_call(
                        config, "UpdateDomainRecord",
                        RecordId=records[0].get("RecordId"),
                        RR=records[0].get("RR") or "@",
                        Type="A", Value=ip, TTL=_ali_ttl_value(records[0], config),
                        Line=str(records[0].get("Line") or "default"),
                    )
                except ProviderError as exc:
                    # 阿里云在记录值与 TTL 完全未变化时返回 DomainRecordDuplicate（例如手动 force=True 强制同步）
                    if (exc.code or "").lower() == "domainrecordduplicate" and current == ip:
                        log.info("DDNS 已是最新 %s -> %s（阿里云 DomainRecordDuplicate）", name, ip)
                        return DDNSResult(
                            STATUS_UNCHANGED, "IP 未变化", changed=False, ip=ip, previous=current, **meta,
                        )
                    raise
                log.info("DDNS 更新成功 %s -> %s（阿里云）", name, ip)
                return DDNSResult(
                    STATUS_SYNCED, f"{name} → {ip}", changed=True, ip=ip, previous=current, **meta,
                )
            zone, rr = _ali_zone(config, name)
            created = _ali_call(
                config, "AddDomainRecord",
                DomainName=zone, RR=rr, Type="A", Value=ip, TTL=ttl_of(config, "aliyun"),
            )
            log.info("DDNS 创建记录成功 %s -> %s（阿里云）", name, ip)
            return DDNSResult(
                STATUS_SYNCED, f"{name} → {ip}", changed=True, ip=ip, previous="",
                zone_id=zone, record_id=str((created or {}).get("RecordId") or ""), created=True,
            )
        except ProviderError as exc:
            if _ali_is_auth_error(exc):
                return DDNSResult(STATUS_ERROR, str(exc), ip=ip)
            last_error = str(exc)
            log.warning("DDNS 第 %s 次更新异常: %s", attempt, exc)
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            log.warning("DDNS 第 %s 次更新异常: %s", attempt, exc)
        _retry_sleep(attempt, attempts)

    return _failure_result(last_error, ip)


def _ali_test(config: dict[str, str], names: list[str]) -> DDNSResult:
    _ali_credentials(config)
    if names:
        missing: list[str] = []
        for name in names:
            if not _ali_records(config, name):
                missing.append(name)
        if missing:
            return DDNSResult(STATUS_NO_RECORD_ID, f"{'、'.join(missing)} 未找到 A 记录")
        return DDNSResult("✅ 连接正常", f"{len(names)} 条记录均就绪")
    _ali_call(config, "DescribeDomains", PageNumber=1, PageSize=1)
    return DDNSResult("✅ 连接正常", "AccessKey 有效，可读取阿里云 DNS 域名列表")


# --------------------------------------------------------------------------
# 腾讯云 DNSPod（TC3-HMAC-SHA256）
# --------------------------------------------------------------------------

def _dnspod_credentials(config: dict[str, str]) -> tuple[str, str]:
    sid = (config.get("ddns_dnspod_secret_id") or "").strip()
    skey = (config.get("ddns_dnspod_secret_key") or "").strip()
    if not sid or not skey:
        raise ValueError("DNSPod SecretId / SecretKey 未配置")
    return sid, skey


def _tc3_post(config: dict[str, str], action: str, params: dict) -> dict:
    sid, skey = _dnspod_credentials(config)
    payload = json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    timestamp = int(time.time())
    date = time.strftime("%Y-%m-%d", time.gmtime(timestamp))
    content_type = "application/json; charset=utf-8"
    host = "dnspod.tencentcloudapi.com"
    canonical_headers = f"content-type:{content_type}\nhost:{host}\n"
    signed_headers = "content-type;host"
    canonical_request = (
        f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n{hashlib.sha256(payload).hexdigest()}"
    )
    scope = f"{date}/dnspod/tc3_request"
    string_to_sign = (
        f"TC3-HMAC-SHA256\n{timestamp}\n{scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    secret_date = _sign(("TC3" + skey).encode("utf-8"), date)
    secret_service = _sign(secret_date, "dnspod")
    secret_signing = _sign(secret_service, "tc3_request")
    signature = hmac.new(secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    authorization = (
        f"TC3-HMAC-SHA256 Credential={sid}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    headers = {
        "Authorization": authorization,
        "Content-Type": content_type,
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(timestamp),
        "X-TC-Version": "2021-03-23",
    }
    response = requests.post(
        DNSPOD_API, data=payload, headers=headers, timeout=settings.HTTP_TIMEOUT,
    )
    try:
        data = response.json()
    except Exception:  # noqa: BLE001
        data = {}
    body = (data.get("Response") or {}) if isinstance(data, dict) else {}
    err = body.get("Error") or {}
    if err:
        raise ProviderError(str(err.get("Message") or err.get("Code") or "DNSPod 请求失败"), str(err.get("Code") or ""))
    if not body and response.status_code >= 400:
        raise ProviderError(f"DNSPod 返回 HTTP {response.status_code}")
    return body


def _dnspod_zone(config: dict[str, str], name: str) -> tuple[str, str]:
    errors: list[str] = []
    for zone, rr in _zone_candidates(name):
        try:
            _tc3_post(config, "DescribeDomain", {"Domain": zone})
            return zone, rr
        except ProviderError as exc:
            code = (exc.code or "").lower()
            # 域名不在当前账号：继续尝试更短的候选；鉴权/网络类错误直接抛出
            if "notfound" in code or "nodata" in code or "notexist" in code or "domain" in code and "invalid" in code:
                errors.append(f"{zone}: {exc}")
                continue
            raise
        except requests.RequestException as exc:
            raise ProviderError(f"无法连接 DNSPod：{exc}") from exc
    raise ProviderError(f"无法识别 {name} 的根域名，请确认域名已添加到 DNSPod" + (f"（{errors[0]}）" if errors else ""))


def _dnspod_sub(zone: str, name: str) -> str:
    if name.lower() == zone.lower():
        return "@"
    suffix = "." + zone.lower()
    if name.lower().endswith(suffix):
        return name[: -len(suffix)]
    return name


def _dnspod_records(config: dict[str, str], zone: str, sub: str) -> list[dict]:
    try:
        body = _tc3_post(
            config,
            "DescribeRecordList",
            {"Domain": zone, "Subdomain": sub, "RecordType": "A", "Limit": 3000, "Offset": 0},
        )
    except ProviderError as exc:
        # DNSPod 在子域名尚无任何 A 记录时会返回 ResourceNotFound.NoDataOfRecord，
        # 这不是错误，而是「还没有记录，可以自动新建」
        if "nodataofrecord" in (exc.code or "").lower():
            return []
        raise
    items = body.get("RecordList") or []
    target = sub.lower()
    return [
        item for item in items
        if str(item.get("Name") or "").lower() == target and str(item.get("Type") or "A").upper() == "A"
    ]


def _dnspod_line(record: dict | None) -> str:
    return str((record or {}).get("Line") or (record or {}).get("RecordLine") or "默认")


def _dnspod_snapshot(config: dict[str, str], name: str, mock_ip: str) -> dict[str, str]:
    zone, sub = _dnspod_zone(config, name)
    records = _dnspod_records(config, zone, sub)
    if len(records) != 1:
        msg = "有多条 A 记录，无法安全切换 IP" if records else "未找到 A 记录"
        raise ValueError(f"无法读取 {name} 的 DNSPod 记录：{msg}")
    item = records[0]
    return {
        "name": name,
        "ip": str(item.get("Value") or ""),
        "record_id": str(item.get("RecordId") or ""),
        "domain": zone,
        "sub_domain": sub,
        "record_line": _dnspod_line(item),
        "provider": "dnspod",
    }


def _dnspod_move(config: dict[str, str], record: dict[str, str], previous: str, ip: str) -> str:
    zone = str(record.get("domain") or "")
    sub = str(record.get("sub_domain") or "")
    if not zone or not sub:
        zone, sub = _dnspod_zone(config, record["name"])
    last_error = ""
    for attempt in range(3):
        try:
            records = _dnspod_records(config, zone, sub)
            found = next((item for item in records if str(item.get("RecordId") or "") == str(record.get("record_id") or "")), None)
            if found is None:
                raise ValueError(f"{record['name']} 的 DNSPod 记录已变更")
            current = str(found.get("Value") or "")
            if current != previous:
                return current
            if attempt < 2:
                _tc3_post(config, "ModifyRecord", {
                    "Domain": zone,
                    "SubDomain": sub,
                    "RecordId": int(found.get("RecordId") or record.get("record_id") or 0),
                    "RecordType": "A",
                    "RecordLine": _dnspod_line(found),
                    "Value": ip,
                    "TTL": int(found.get("TTL") or ttl_of(config, "dnspod")),
                })
                after = _dnspod_records(config, zone, sub)
                match = next((item for item in after if str(item.get("RecordId") or "") == str(record.get("record_id") or "")), None)
                if match is not None and str(match.get("Value") or "") == ip:
                    return ip
                last_error = "DNSPod 未确认写入"
        except (ProviderError, ValueError, requests.RequestException) as exc:
            last_error = str(exc)
        _retry_sleep(attempt)
    raise ValueError(f"无法确认 {record['name']} 的 DNS 已更新（{last_error or '仍指向先前的 IP'}）")


def _dnspod_sync(ip: str, name: str, config: dict[str, str], *, force: bool, verify: bool) -> DDNSResult:
    try:
        _dnspod_credentials(config)
    except ValueError as exc:
        return DDNSResult(STATUS_ERROR, str(exc), ip=ip)

    last_error = ""
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            zone, sub = _dnspod_zone(config, name)
            records = _dnspod_records(config, zone, sub)
            if records:
                current = str(records[0].get("Value") or "")
                meta = {
                    "zone_id": zone,
                    "record_id": str(records[0].get("RecordId") or ""),
                }
                if not force and current == ip:
                    return DDNSResult(
                        STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=current, **meta,
                    )
                try:
                    _tc3_post(config, "ModifyRecord", {
                        "Domain": zone,
                        "SubDomain": sub,
                        "RecordId": int(records[0].get("RecordId") or 0),
                        "RecordType": "A",
                        "RecordLine": _dnspod_line(records[0]),
                        "Value": ip,
                        "TTL": int(records[0].get("TTL") or ttl_of(config, "dnspod")),
                    })
                except ProviderError as exc:
                    low = (exc.code or "").lower()
                    if current == ip and ("exist" in low or "duplicate" in low):
                        return DDNSResult(
                            STATUS_UNCHANGED, "IP 未变化", changed=False, ip=ip, previous=current, **meta,
                        )
                    raise
                log.info("DDNS 更新成功 %s -> %s（DNSPod）", name, ip)
                return DDNSResult(
                    STATUS_SYNCED, f"{name} → {ip}", changed=True, ip=ip, previous=current, **meta,
                )
            created = _tc3_post(config, "CreateRecord", {
                "Domain": zone,
                "SubDomain": sub,
                "RecordType": "A",
                "RecordLine": "默认",
                "Value": ip,
                "TTL": ttl_of(config, "dnspod"),
            })
            log.info("DDNS 创建记录成功 %s -> %s（DNSPod）", name, ip)
            return DDNSResult(
                STATUS_SYNCED, f"{name} → {ip}", changed=True, ip=ip, previous="",
                zone_id=zone, record_id=str((created or {}).get("RecordId") or ""), created=True,
            )
        except ProviderError as exc:
            last_error = str(exc)
            log.warning("DDNS 第 %s 次更新异常: %s", attempt, exc)
            low = (exc.code or "").lower()
            # 凭据/鉴权类错误无需重试 3 次
            if "authfailure" in low or "unauthorized" in low or "forbidden" in low or "invalidsecret" in low:
                break
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            log.warning("DDNS 第 %s 次更新异常: %s", attempt, exc)
        _retry_sleep(attempt, attempts)

    return _failure_result(last_error, ip)


def _dnspod_test(config: dict[str, str], names: list[str]) -> DDNSResult:
    _dnspod_credentials(config)
    if names:
        missing: list[str] = []
        for name in names:
            zone, sub = _dnspod_zone(config, name)
            if not _dnspod_records(config, zone, sub):
                missing.append(name)
        if missing:
            return DDNSResult(STATUS_NO_RECORD_ID, f"{'、'.join(missing)} 未找到 A 记录")
        return DDNSResult("✅ 连接正常", f"{len(names)} 条记录均就绪")
    _tc3_post(config, "DescribeDomainList", {"Offset": 0, "Limit": 1})
    return DDNSResult("✅ 连接正常", "SecretId/SecretKey 有效，可读取 DNSPod 域名列表")


# --------------------------------------------------------------------------
# 通用 Webhook
# --------------------------------------------------------------------------

DEFAULT_WEBHOOK_BODY = '{"domain":"{domain}","ip":"{ip}","old_ip":"{old_ip}","ttl":{ttl}}'


def _webhook_settings(config: dict[str, str]) -> tuple[str, str, dict[str, str], str]:
    url = (config.get("ddns_webhook_url") or "").strip()
    if not url:
        raise ValueError("Webhook 地址未配置")
    if not url.startswith(("http://", "https://")):
        raise ValueError("Webhook 地址需要以 http:// 或 https:// 开头")
    method = (config.get("ddns_webhook_method") or "POST").upper()
    if method not in ("GET", "POST", "PUT"):
        method = "POST"
    raw_headers = (config.get("ddns_webhook_headers") or "").strip()
    headers: dict[str, str] = {}
    if raw_headers:
        try:
            parsed = json.loads(raw_headers)
            if isinstance(parsed, dict):
                headers = {str(key): str(value) for key, value in parsed.items()}
            else:
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            # 也接受一行一个 "Key: Value"
            for line in raw_headers.splitlines():
                if ":" not in line:
                    continue
                key, value = line.split(":", 1)
                if key.strip():
                    headers[key.strip()] = value.strip()
    body = config.get("ddns_webhook_body")
    if body is None or not str(body).strip():
        body = DEFAULT_WEBHOOK_BODY
    return url, method, headers, str(body)


def _webhook_fill(template: str, values: dict[str, str]) -> str:
    # 单趟正则替换，避免替换值里自带占位符被后续循环二次展开
    return re.sub(
        r"\{(domain|ip|old_ip|ttl)\}",
        lambda m: values.get(m.group(1), m.group(0)),
        template,
    )


def _webhook_request(config: dict[str, str], domain: str, ip: str, old_ip: str, ttl: int) -> tuple[int, str]:
    url, method, headers, body = _webhook_settings(config)
    values = {"domain": domain, "ip": ip, "old_ip": old_ip, "ttl": str(ttl)}
    final_url = _webhook_fill(url, values)
    final_headers = {key: _webhook_fill(value, values) for key, value in headers.items()}
    final_body = _webhook_fill(body, values)
    try:
        if method == "GET":
            response = requests.get(
                final_url, headers=final_headers, timeout=settings.HTTP_TIMEOUT, allow_redirects=False
            )
        else:
            if not any(key.lower() == "content-type" for key in final_headers):
                final_headers["Content-Type"] = "application/json"
            response = requests.request(
                method,
                final_url,
                headers=final_headers,
                data=final_body.encode("utf-8"),
                timeout=settings.HTTP_TIMEOUT,
                allow_redirects=False,
            )
    except requests.RequestException as exc:
        # requests 异常会携带完整 URL（可能含查询串里的 token/secret），绝不原样外抛
        raise ProviderError(f"无法连接 Webhook（{exc.__class__.__name__}）", "NetworkError") from exc
    return response.status_code, (response.text or "")[:120]


def _webhook_snapshot(config: dict[str, str], name: str, mock_ip: str) -> dict[str, str]:
    # Webhook 没有读取接口：沿用上一次同步到的 IP 当作「当前指向」
    return {"name": name, "ip": mock_ip, "provider": "webhook"}


def _webhook_move(config: dict[str, str], record: dict[str, str], previous: str, ip: str) -> str:
    ttl = ttl_of(config, "webhook")
    last_error = ""
    for attempt in range(3):
        try:
            status, text = _webhook_request(config, record["name"], ip, previous, ttl)
            if 200 <= status < 300:
                return ip
            last_error = f"HTTP {status} {text}".strip()
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
        _retry_sleep(attempt)
    raise ValueError(f"无法确认 {record['name']} 的 DNS 已更新（{last_error or 'Webhook 未返回 2xx'}）")


def _webhook_sync(ip: str, name: str, config: dict[str, str], *, force: bool, verify: bool) -> DDNSResult:
    _ = verify  # Webhook 无读取接口，没有「去查真实值」这一说
    last_ip = str(config.get("ddns_last_ip") or "")
    if not force and last_ip == ip and (config.get("ddns_last_status") or "").startswith("✅"):
        return DDNSResult(STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=last_ip)
    try:
        _webhook_settings(config)
    except ValueError as exc:
        return DDNSResult(STATUS_ERROR, str(exc), ip=ip)

    ttl = ttl_of(config, "webhook")
    last_error = ""
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            status, text = _webhook_request(config, name, ip, last_ip, ttl)
            if 200 <= status < 300:
                log.info("DDNS 更新成功 %s -> %s（Webhook）", name, ip)
                return DDNSResult(STATUS_SYNCED, f"{name} → {ip}", changed=True, ip=ip, previous=last_ip)
            last_error = f"HTTP {status} {text}".strip()
            log.warning("DDNS 第 %s 次更新失败: %s", attempt, last_error)
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            log.warning("DDNS 第 %s 次更新异常: %s", attempt, exc)
        _retry_sleep(attempt, attempts)

    return _failure_result(last_error, ip)


def _webhook_test(config: dict[str, str], names: list[str]) -> DDNSResult:
    _webhook_settings(config)
    domain = names[0] if names else "test.example.com"
    ttl = ttl_of(config, "webhook")
    status, text = _webhook_request(config, domain, "1.1.1.1", "1.0.0.1", ttl)
    if 200 <= status < 300:
        return DDNSResult("✅ 连接正常", f"Webhook 返回 HTTP {status}")
    raise ValueError(f"Webhook 返回 HTTP {status} {text}".strip())


# --------------------------------------------------------------------------
# 删除云端 A 记录（面板手动删除记录时调用）
# --------------------------------------------------------------------------

def _cf_delete(
    config: dict[str, str], name: str, *, zone_id: str = "", record_id: str = "",
) -> DDNSResult:
    headers = _headers(config)
    zone = (zone_id or "").strip() or _resolve_zone_id(headers, config, name)
    rid = (record_id or "").strip()
    if not rid:
        found = _find_record(headers, zone, name, unique=True)
        if not found:
            return DDNSResult(STATUS_UNCHANGED, f"{name} 云端没有 A 记录", ip="")
        rid = found[0]
    response = requests.delete(
        f"{API}/zones/{zone}/dns_records/{rid}",
        headers=headers,
        timeout=settings.HTTP_TIMEOUT,
    )
    payload = _safe_json(response)
    if response.status_code == 404:
        return DDNSResult(STATUS_UNCHANGED, f"{name} 云端记录已不存在", ip="")
    if response.status_code == 200 and payload.get("success"):
        return DDNSResult("✅ 已删除", f"{name} 的云端 A 记录已删除", ip="")
    raise ValueError(f"删除 {name} 的云端 A 记录失败：HTTP {response.status_code}")


def _ali_delete(
    config: dict[str, str], name: str, *, record_id: str = "", zone_id: str = "",
) -> DDNSResult:
    _ = zone_id
    _ali_credentials(config)
    rid = (record_id or "").strip()
    if not rid:
        records = _ali_records(config, name)
        if not records:
            return DDNSResult(STATUS_UNCHANGED, f"{name} 云端没有 A 记录", ip="")
        if len(records) > 1:
            raise ValueError(f"{name} 有多条 A 记录，请到阿里云 DNS 控制台手动删除")
        rid = str(records[0].get("RecordId") or "")
    try:
        _ali_call(config, "DeleteDomainRecord", RecordId=rid)
    except ProviderError as exc:
        code = (exc.code or "").lower()
        if "notfound" in code or "notexist" in code or "invalidrecordid" in code:
            return DDNSResult(STATUS_UNCHANGED, f"{name} 云端记录已不存在", ip="")
        raise ValueError(f"删除 {name} 的云端 A 记录失败：{exc}") from exc
    return DDNSResult("✅ 已删除", f"{name} 的云端 A 记录已删除", ip="")


def _dnspod_delete(
    config: dict[str, str], name: str, *, zone_id: str = "", record_id: str = "",
) -> DDNSResult:
    _dnspod_credentials(config)
    zone = (zone_id or "").strip()
    rid = (record_id or "").strip()
    # 切换服务商或历史数据可能残留非数字 ID（如 Cloudflare 十六进制 ID），直接忽略重查
    if rid and not rid.isdigit():
        rid = ""
        zone = ""
    if not rid:
        zone, sub = _dnspod_zone(config, name)
        records = _dnspod_records(config, zone, sub)
        if not records:
            return DDNSResult(STATUS_UNCHANGED, f"{name} 云端没有 A 记录", ip="")
        if len(records) > 1:
            raise ValueError(f"{name} 有多条 A 记录，请到 DNSPod 控制台手动删除")
        rid = str(records[0].get("RecordId") or "")
    if not zone:
        zone, _sub = _dnspod_zone(config, name)
    try:
        _tc3_post(config, "DeleteRecord", {"Domain": zone, "RecordId": int(rid)})
    except ProviderError as exc:
        code = (exc.code or "").lower()
        if "notfound" in code or "notexist" in code or "nodata" in code:
            return DDNSResult(STATUS_UNCHANGED, f"{name} 云端记录已不存在", ip="")
        raise ValueError(f"删除 {name} 的云端 A 记录失败：{exc}") from exc
    return DDNSResult("✅ 已删除", f"{name} 的云端 A 记录已删除", ip="")


# --------------------------------------------------------------------------
# 统一对外入口
# --------------------------------------------------------------------------

_SYNCERS = {
    "cloudflare": _cf_sync,
    "aliyun": _ali_sync,
    "dnspod": _dnspod_sync,
    "webhook": _webhook_sync,
}
_SNAPSHOTERS = {
    "cloudflare": _cf_snapshot,
    "aliyun": _ali_snapshot,
    "dnspod": _dnspod_snapshot,
    "webhook": _webhook_snapshot,
}
_MOVERS = {
    "cloudflare": _cf_move,
    "aliyun": _ali_move,
    "dnspod": _dnspod_move,
    "webhook": _webhook_move,
}
_TESTERS = {
    "cloudflare": _cf_test,
    "aliyun": _ali_test,
    "dnspod": _dnspod_test,
    "webhook": _webhook_test,
}


def _failure_result(last_error: str, ip: str) -> DDNSResult:
    if "Zone ID" in last_error:
        return DDNSResult(STATUS_ERROR, last_error, ip=ip)
    if "记录" in last_error:
        return DDNSResult(STATUS_NO_RECORD_ID, last_error, ip=ip)
    return DDNSResult(STATUS_UPDATE_FAILED, last_error, ip=ip)


def snapshot_ip(
    config: dict[str, str], name: str, mock_ip: str, provider: str | None = None,
) -> dict[str, str]:
    """读取实际 A 记录及其标识，供 IP 切换和断点恢复使用。"""
    prov = resolve_provider(config, provider)
    if settings.DRY_RUN:
        return {"name": name, "ip": mock_ip, "record_id": "", "zone_id": "", "provider": prov}
    _force_ipv4()
    return _SNAPSHOTERS[prov](config, name, mock_ip)


def move_ip(
    config: dict[str, str], record: dict[str, str], previous: str, ip: str, mock_ip: str,
) -> str:
    """只移动这条 A 记录的 IP，保留 TTL、代理设置等属性。返回最后确认的指向。

    previous 是「动手之前它指向哪」：读回来不等于 previous 就说明别人已经改过，
    这时候不再覆盖，直接把实际值交回给调用方判断。
    """
    prov = resolve_provider(config, record.get("provider"))
    if settings.DRY_RUN:
        return ip if mock_ip in (previous, ip) else mock_ip
    _force_ipv4()
    return _MOVERS[prov](config, record, previous, ip)


def sync(
    ip: str,
    config: dict[str, str],
    force: bool = False,
    record: str | None = None,
    verify: bool = False,
    provider: str | None = None,
) -> DDNSResult:
    """把 ip 同步到 A 记录（服务商由 provider 参数或默认服务商决定）。

    record 为空时用默认记录（第一条）；换班组可以指定自己那一条。

    verify=True 用于「实例刚开机 / 刚换班」这类关键时刻：不信本地缓存，先查一次
    云上记录的真实值，一致就不写、直接算「未变化」。巡检对账不走这条
    （verify 默认关），否则每分钟一次读请求白花。
    """
    if config.get("ddns_enabled", "1") != "1":
        return DDNSResult(STATUS_DISABLED, ip=ip)

    name = _record_of(config, record)
    if not name:
        return DDNSResult(STATUS_ERROR, "记录名未配置", ip=ip)
    if not is_public_ipv4(ip):
        log.warning("DDNS 跳过：IP 不可用 (%s)", ip)
        return DDNSResult(STATUS_INVALID_IP, f"IP={ip or '空'}", ip=ip)

    prov = resolve_provider(config, provider)

    if settings.DRY_RUN:
        # 演示/截图模式：照常走完上面的校验，但不碰真实的服务商
        previous = str(config.get("ddns_last_ip") or "")
        log.info("DRY RUN：假装已把 %s 同步到 %s（%s）", name, ip, provider_label(prov))
        same = verify and not force and previous == ip
        return DDNSResult(
            STATUS_UNCHANGED if same else STATUS_SYNCED,
            "IP 未变化" if same else f"{name} → {ip}",
            changed=not same,
            ip=ip,
            previous=previous,
        )

    # 记录名与 IP 都没变就免掉一次 API 调用。verify 时不走这条：用户要的就是
    # 「去云端看一眼真实值」，本地缓存算出来的结论不作数（webhook 无读取接口，
    # 它自己在实现里另做一次缓存判断）。
    if (
        not force
        and not verify
        and config.get("ddns_last_ip") == ip
        and (config.get("ddns_last_status") or "").startswith("✅")
    ):
        return DDNSResult(
            STATUS_UNCHANGED, "IP 未变化", ip=ip, previous=str(config.get("ddns_last_ip") or "")
        )

    _force_ipv4()
    return _SYNCERS[prov](ip, name, config, force=force, verify=verify)


def delete_record(
    name: str,
    config: dict[str, str],
    provider: str | None = None,
    zone_id: str = "",
    record_id: str = "",
) -> DDNSResult:
    """删除云端 A 记录（面板手动删除记录时调用，失败抛 ValueError，由上层阻止本地删除）。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("域名不能为空")
    prov = resolve_provider(config, provider)
    if prov == "webhook":
        return DDNSResult("✅ 已删除", "Webhook 无删除接口，仅从面板移除", ip="")
    if settings.DRY_RUN:
        return DDNSResult("✅ 已删除", f"DRY RUN：未真的删除 {name} 的云端 A 记录", ip="")
    _force_ipv4()
    if prov == "cloudflare":
        return _cf_delete(config, name, zone_id=zone_id, record_id=record_id)
    if prov == "aliyun":
        return _ali_delete(config, name, record_id=record_id, zone_id=zone_id)
    if prov == "dnspod":
        return _dnspod_delete(config, name, zone_id=zone_id, record_id=record_id)
    raise ValueError("不支持的服务商")


def test(config: dict[str, str], provider: str | None = None, names: list[str] | None = None) -> DDNSResult:
    """连通性自检：只读（Webhook 会发一条测试请求），不改记录。

    - 不传 provider：沿用旧行为，用默认服务商检查设置里的记录名列表；
    - 传 provider（配置弹窗的单家测试）：只验这一家的凭据，没有记录也能测；
      names 传空列表表示不检查具体记录。
    """
    prov = resolve_provider(config, provider)
    label = provider_label(prov)
    if names is None:
        names = records(config) if provider is None else []
    if settings.DRY_RUN:
        if provider is None and not names:
            return DDNSResult(STATUS_ERROR, "记录名未配置")
        detail = f"{len(names)} 条记录" if names else "未检查记录"
        return DDNSResult("✅ 连接正常", f"{detail}（DRY RUN，未真的访问 {label}）")
    if provider is None and not names:
        return DDNSResult(STATUS_ERROR, "记录名未配置")
    try:
        return _TESTERS[prov](config, names)
    except ProviderError as exc:
        return DDNSResult(STATUS_ERROR, str(exc))
    except Exception as exc:  # noqa: BLE001
        return DDNSResult(STATUS_ERROR, str(exc))
