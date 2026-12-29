#!/usr/bin/env python3
"""多 DNS 服务商驱动测试（请求全部打桩，不联网）。

覆盖：
  - 阿里云 AliDNS：RPC 签名、查询/更新/自动创建、snapshot/move 分发
  - 腾讯云 DNSPod：TC3 签名头、查询/修改、根域逐级识别（com.cn）
  - 通用 Webhook：占位符替换、方法/请求头、非 2xx 判失败
  - dns.py：按记录 provider 选择驱动、provider 持久化与快照字段

跑法：python scripts/test_dns_providers.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-dns-providers-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"

from app import db, ddns, dns, repo, settings  # noqa: E402


class FakeResp:
    def __init__(self, status_code: int = 200, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.content = b"{}"
        self.text = text or json.dumps(self._payload)

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError(f"HTTP {self.status_code}")


class AliFake:
    """按 Action 路由的阿里云 DNS 假网关。"""

    def __init__(self) -> None:
        self.records: list[dict] = []
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.created: list[dict] = []
        self.updated: list[dict] = []
        self.domains = {"example.com.cn"}

    def get(self, url: str, timeout=None):  # noqa: ANN001, ARG002
        query = urllib.parse.urlparse(url).query
        params = {key: values[0] for key, values in urllib.parse.parse_qs(query).items()}
        action = params.get("Action", "")
        self.calls.append((action, params))
        assert params.get("Signature"), "缺少 RPC Signature"
        if action == "DescribeSubDomainRecords":
            return FakeResp(200, {"DomainRecords": {"Record": list(self.records)}})
        if action == "UpdateDomainRecord":
            self.updated.append(params)
            for item in self.records:
                if item["RecordId"] == params.get("RecordId"):
                    item["Value"] = params.get("Value")
            return FakeResp(200, {"RecordId": params.get("RecordId")})
        if action == "AddDomainRecord":
            self.created.append(params)
            rid = f"rec-{len(self.records) + 1}"
            self.records.append({
                "RecordId": rid, "RR": params.get("RR"), "Type": "A",
                "Value": params.get("Value"), "TTL": int(params.get("TTL") or 600),
                "DomainName": params.get("DomainName"),
            })
            return FakeResp(200, {"RecordId": rid})
        if action == "DescribeDomainInfo":
            if params.get("DomainName") in self.domains:
                return FakeResp(200, {"DomainName": params.get("DomainName")})
            return FakeResp(400, {"Code": "InvalidDomainName.NoExist", "Message": "域名不存在"})
        if action == "DescribeDomains":
            return FakeResp(200, {"Domains": {"Domain": [{"DomainName": "example.com.cn"}]}})
        return FakeResp(400, {"Code": "Unsupported", "Message": action})


class DnspodFake:
    def __init__(self, zone: str = "example.com.cn") -> None:
        self.zone = zone
        self.records: list[dict] = []
        self.actions: list[tuple[str, dict]] = []
        self.auth_headers: list[dict] = []

    def post(self, url: str, data=None, headers=None, timeout=None):  # noqa: ANN001, ARG002
        body = json.loads((data or b"{}").decode("utf-8"))
        action = (headers or {}).get("X-TC-Action", "")
        self.actions.append((action, body))
        self.auth_headers.append(dict(headers or {}))
        if action == "DescribeDomain":
            if body.get("Domain") == self.zone:
                return FakeResp(200, {"Response": {"DomainInfo": {"Domain": self.zone}}})
            return FakeResp(200, {"Response": {"Error": {
                "Code": "ResourceNotFound.NoDataOfDomain", "Message": "域名不存在"}}})
        if action == "DescribeRecordList":
            if body.get("Domain") != self.zone:
                return FakeResp(200, {"Response": {"Error": {
                    "Code": "ResourceNotFound.NoDataOfDomain", "Message": "域名不存在"}}})
            return FakeResp(200, {"Response": {"RecordList": list(self.records)}})
        if action == "ModifyRecord":
            for item in self.records:
                if int(item["RecordId"]) == int(body.get("RecordId")):
                    item["Value"] = body.get("Value")
            return FakeResp(200, {"Response": {"RecordId": body.get("RecordId")}})
        if action == "CreateRecord":
            rid = len(self.records) + 1
            self.records.append({
                "RecordId": rid, "Name": body.get("SubDomain"), "Type": "A",
                "Value": body.get("Value"), "TTL": int(body.get("TTL") or 600),
                "Line": body.get("RecordLine") or "默认",
            })
            return FakeResp(200, {"Response": {"RecordId": rid}})
        if action == "DescribeDomainList":
            return FakeResp(200, {"Response": {"DomainList": [{"Domain": self.zone}]}})
        return FakeResp(200, {"Response": {"Error": {"Code": "Unsupported", "Message": action}}})


class WebhookFake:
    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code
        self.calls: list[dict] = []

    def get(self, url, headers=None, timeout=None, allow_redirects=True):  # noqa: ANN001, ARG002
        self.calls.append({"method": "GET", "url": url, "headers": headers, "data": None})
        return FakeResp(self.status_code, text="ok" if self.status_code < 300 else "bad")

    def request(self, method, url, headers=None, data=None, timeout=None, allow_redirects=True):  # noqa: ANN001, ARG002
        self.calls.append({
            "method": method, "url": url, "headers": headers,
            "data": data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else data,
        })
        return FakeResp(self.status_code, text="ok" if self.status_code < 300 else "bad")


class CfFake:
    """Cloudflare 假网关：支持 Zone 列表、记录查询/创建/更新/删除。"""

    def __init__(self, zones: list[dict], records: list[dict] | None = None, zone_status: int = 200) -> None:
        self.zones = zones
        self.records = records or []
        self.zone_status = zone_status
        self.zone_calls = 0
        self.created: list[dict] = []
        self.deleted: list[str] = []

    def get(self, url: str, headers=None, params=None, timeout=None):  # noqa: ANN001, ARG002
        params = params or {}
        if url.endswith("/zones"):
            self.zone_calls += 1
            if self.zone_status != 200:
                return FakeResp(self.zone_status, {"success": False, "errors": [{"code": 10000}]})
            return FakeResp(200, {"success": True, "result": self.zones, "result_info": {"total_pages": 1}})
        if "/dns_records" in url:
            name = params.get("name")
            items = [item for item in self.records if not name or item["name"] == name]
            return FakeResp(200, {"success": True, "result": items})
        return FakeResp(404, {"success": False})

    def post(self, url: str, headers=None, json=None, timeout=None):  # noqa: ANN001, ARG002
        payload = dict(json or {})
        item = {
            "id": f"rec-{len(self.records) + 1}",
            "name": payload.get("name"),
            "content": payload.get("content"),
            "type": "A",
        }
        self.records.append(item)
        self.created.append(payload)
        return FakeResp(200, {"success": True, "result": item})

    def put(self, url: str, headers=None, json=None, timeout=None):  # noqa: ANN001, ARG002
        rid = url.rsplit("/", 1)[-1]
        for item in self.records:
            if item["id"] == rid:
                item["content"] = (json or {}).get("content")
                return FakeResp(200, {"success": True, "result": item})
        return FakeResp(404, {"success": False})

    def delete(self, url: str, headers=None, timeout=None):  # noqa: ANN001, ARG002
        rid = url.rsplit("/", 1)[-1]
        self.deleted.append(rid)
        self.records = [item for item in self.records if item["id"] != rid]
        return FakeResp(200, {"success": True, "result": {"id": rid}})


def _config(**extra: str) -> dict[str, str]:
    base = {
        "ddns_enabled": "1",
        "ddns_ali_access_key_id": "LTAI-fake-id",
        "ddns_ali_access_key_secret": "fake-secret",
        "ddns_ali_ttl": "600",
        "ddns_dnspod_secret_id": "AKIDfake",
        "ddns_dnspod_secret_key": "fake-key",
        "ddns_dnspod_ttl": "600",
        "ddns_webhook_url": "https://hook.example.com/dns",
        "ddns_webhook_method": "POST",
        "ddns_webhook_headers": '{"X-Token":"abc"}',
        "ddns_webhook_body": "",
        "ddns_webhook_ttl": "600",
    }
    base.update(extra)
    return base


class MultiProvider(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_dry = settings.DRY_RUN
        settings.DRY_RUN = False
        self._orig_get = ddns.requests.get
        self._orig_post = ddns.requests.post
        self._orig_request = ddns.requests.request

    def tearDown(self) -> None:
        settings.DRY_RUN = self._orig_dry
        ddns.requests.get = self._orig_get
        ddns.requests.post = self._orig_post
        ddns.requests.request = self._orig_request

    # ---- 阿里云 ----
    def test_aliyun_update_existing(self) -> None:
        fake = AliFake()
        fake.records.append({"RecordId": "r1", "RR": "cd", "Type": "A", "Value": "1.0.0.1", "TTL": 600})
        ddns.requests.get = fake.get
        result = ddns.sync("1.1.1.1", _config(), record="cd.example.com.cn", provider="aliyun")
        self.assertEqual(result.status, ddns.STATUS_SYNCED)
        self.assertTrue(result.changed)
        self.assertEqual(result.previous, "1.0.0.1")
        self.assertEqual(fake.updated[0]["Value"], "1.1.1.1")
        self.assertEqual(fake.updated[0]["RR"], "cd")
        self.assertEqual(fake.updated[0]["TTL"], "600")
        self.assertEqual(fake.records[0]["Value"], "1.1.1.1")

    def test_aliyun_verify_same_ip_skips_update(self) -> None:
        fake = AliFake()
        fake.records.append({"RecordId": "r1", "RR": "cd", "Type": "A", "Value": "1.1.1.1", "TTL": 600})
        ddns.requests.get = fake.get
        result = ddns.sync("1.1.1.1", _config(), record="cd.example.com.cn", provider="aliyun", verify=True)
        self.assertEqual(result.status, ddns.STATUS_UNCHANGED)
        self.assertEqual(fake.updated, [])

    def test_aliyun_auto_create_walks_zone_candidates(self) -> None:
        fake = AliFake()
        ddns.requests.get = fake.get
        result = ddns.sync("1.1.1.1", _config(), record="cd.sub.example.com.cn", provider="aliyun")
        self.assertEqual(result.status, ddns.STATUS_SYNCED)
        self.assertEqual(result.previous, "")
        # 先试 cd.sub.example.com.cn / sub.example.com.cn，失败后落到 example.com.cn
        self.assertEqual(fake.created[0]["DomainName"], "example.com.cn")
        self.assertEqual(fake.created[0]["RR"], "cd.sub")
        self.assertEqual(fake.created[0]["Type"], "A")
        self.assertEqual(fake.created[0]["Value"], "1.1.1.1")
        actions = [action for action, _ in fake.calls]
        self.assertIn("DescribeDomainInfo", actions)
        self.assertEqual(actions.count("DescribeDomainInfo"), 3)

    def test_aliyun_snapshot_and_move(self) -> None:
        fake = AliFake()
        fake.records.append({"RecordId": "r1", "RR": "cd", "Type": "A", "Value": "1.0.0.1", "TTL": 600})
        ddns.requests.get = fake.get
        snap = ddns.snapshot_ip(_config(), "cd.example.com.cn", "9.9.9.9", provider="aliyun")
        self.assertEqual(snap["provider"], "aliyun")
        self.assertEqual(snap["record_id"], "r1")
        self.assertEqual(snap["ip"], "1.0.0.1")
        moved = ddns.move_ip(_config(), snap, "1.0.0.1", "1.1.1.1", "9.9.9.9")
        self.assertEqual(moved, "1.1.1.1")
        self.assertEqual(fake.records[0]["Value"], "1.1.1.1")
        # 云端被别人改成别的 IP：不覆盖，直接把实际值交回
        fake.records[0]["Value"] = "2.2.2.2"
        snap2 = ddns.snapshot_ip(_config(), "cd.example.com.cn", "9.9.9.9", provider="aliyun")
        moved2 = ddns.move_ip(_config(), snap2, "1.1.1.1", "3.3.3.3", "9.9.9.9")
        self.assertEqual(moved2, "2.2.2.2")

    def test_aliyun_signature_is_deterministic_and_sorted(self) -> None:
        params = {"B": "2", "A": "1", "Space": "a b"}
        sig1 = ddns._ali_signature(params, "secret")
        sig2 = ddns._ali_signature({"A": "1", "Space": "a b", "B": "2"}, "secret")
        self.assertEqual(sig1, sig2)
        self.assertTrue(len(sig1) > 10)
        self.assertNotEqual(sig1, ddns._ali_signature(params, "other"))

    # ---- DNSPod ----
    def test_dnspod_update_existing(self) -> None:
        fake = DnspodFake()
        fake.records.append({
            "RecordId": 11, "Name": "cd", "Type": "A", "Value": "1.0.0.1",
            "TTL": 600, "Line": "默认",
        })
        ddns.requests.post = fake.post
        result = ddns.sync("1.1.1.1", _config(), record="cd.example.com.cn", provider="dnspod")
        self.assertEqual(result.status, ddns.STATUS_SYNCED)
        self.assertEqual(result.previous, "1.0.0.1")
        self.assertEqual(fake.records[0]["Value"], "1.1.1.1")
        modify = [body for action, body in fake.actions if action == "ModifyRecord"][0]
        self.assertEqual(modify["Domain"], "example.com.cn")
        self.assertEqual(modify["SubDomain"], "cd")
        self.assertEqual(modify["RecordType"], "A")
        self.assertEqual(modify["RecordLine"], "默认")
        auth = fake.auth_headers[0].get("Authorization", "")
        self.assertTrue(auth.startswith("TC3-HMAC-SHA256 Credential=AKIDfake/"))
        self.assertIn("SignedHeaders=content-type;host", auth)
        self.assertIn("X-TC-Version", fake.auth_headers[0])

    def test_dnspod_create_and_apex(self) -> None:
        fake = DnspodFake()
        ddns.requests.post = fake.post
        result = ddns.sync("1.1.1.1", _config(), record="example.com.cn", provider="dnspod")
        self.assertEqual(result.status, ddns.STATUS_SYNCED)
        create = [body for action, body in fake.actions if action == "CreateRecord"][0]
        self.assertEqual(create["Domain"], "example.com.cn")
        self.assertEqual(create["SubDomain"], "@")
        self.assertEqual(create["RecordLine"], "默认")

    def test_dnspod_snapshot_move_keeps_line(self) -> None:
        fake = DnspodFake()
        fake.records.append({
            "RecordId": 11, "Name": "cd", "Type": "A", "Value": "1.0.0.1",
            "TTL": 600, "Line": "联通",
        })
        ddns.requests.post = fake.post
        snap = ddns.snapshot_ip(_config(), "cd.example.com.cn", "9.9.9.9", provider="dnspod")
        self.assertEqual(snap["domain"], "example.com.cn")
        self.assertEqual(snap["sub_domain"], "cd")
        self.assertEqual(snap["record_line"], "联通")
        self.assertEqual(ddns.move_ip(_config(), snap, "1.0.0.1", "1.1.1.1", "9.9.9.9"), "1.1.1.1")
        modify = [body for action, body in fake.actions if action == "ModifyRecord"][0]
        self.assertEqual(modify["RecordLine"], "联通")

    def test_dnspod_bad_credentials_do_not_loop_candidates(self) -> None:
        fake = DnspodFake()
        orig = fake.post

        def denied(url, data=None, headers=None, timeout=None):  # noqa: ANN001
            body = json.loads((data or b"{}").decode("utf-8"))
            fake.actions.append((headers.get("X-TC-Action", ""), body))
            return FakeResp(200, {"Response": {"Error": {
                "Code": "AuthFailure.SignatureFailure", "Message": "签名错误"}}})

        ddns.requests.post = denied
        result = ddns.sync("1.1.1.1", _config(), record="cd.example.com.cn", provider="dnspod")
        self.assertTrue(result.status.startswith("❌"))
        self.assertIn("签名错误", result.detail)
        # 鉴权失败不能把各级候选都试一遍：只打一次 DescribeDomain
        self.assertEqual(len(fake.actions), 1)
        ddns.requests.post = orig

    # ---- Webhook ----
    def test_webhook_post_placeholders(self) -> None:
        fake = WebhookFake()
        ddns.requests.request = fake.request
        cfg = _config(
            ddns_webhook_url="https://hook.example.com/{domain}?ip={ip}",
            ddns_webhook_body='{"d":"{domain}","n":"{ip}","o":"{old_ip}","ttl":{ttl}}',
            ddns_webhook_headers='X-Key: {domain}',
        )
        result = ddns.sync(
            "1.1.1.1", cfg, record="web.example.com", provider="webhook",
        )
        self.assertEqual(result.status, ddns.STATUS_SYNCED)
        call = fake.calls[0]
        self.assertEqual(call["url"], "https://hook.example.com/web.example.com?ip=1.1.1.1")
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["headers"]["X-Key"], "web.example.com")
        self.assertEqual(json.loads(call["data"]), {
            "d": "web.example.com", "n": "1.1.1.1", "o": "", "ttl": 600,
        })

    def test_webhook_get_and_failure(self) -> None:
        fake = WebhookFake(500)
        ddns.requests.get = fake.get
        ddns.requests.request = fake.request
        cfg = _config(ddns_webhook_url="https://hook.example.com/{ip}", ddns_webhook_method="GET")
        result = ddns.sync("1.1.1.1", cfg, record="web.example.com", provider="webhook")
        self.assertEqual(result.status, ddns.STATUS_UPDATE_FAILED)
        self.assertEqual(fake.calls[0]["method"], "GET")

    # ---- dns.py 分发与持久化 ----
    def test_record_provider_dispatch_and_snapshot(self) -> None:
        db.init_db()
        for table in ("dns_records", "servers", "events", "flags"):
            db.execute(f"DELETE FROM {table}")
        cfg = _config(ddns_records='["a.example.com","b.example.com"]')
        repo.set_settings(cfg)
        repo.ensure_dns_record("a.example.com")
        repo.ensure_dns_record("b.example.com", "aliyun")
        row = repo.get_dns_record("a.example.com")
        self.assertEqual(row["provider"], "")
        self.assertEqual(dns.provider_of(row, cfg), "cloudflare")
        row_b = repo.get_dns_record("b.example.com")
        self.assertEqual(dns.provider_of(row_b, cfg), "aliyun")

        seen: list[str] = []
        orig = ddns.sync

        def fake_sync(ip, config, force=False, record=None, verify=False, provider=None):  # noqa: ANN001, ARG001
            seen.append(provider or "default")
            return ddns.DDNSResult(ddns.STATUS_SYNCED, ip=ip)

        ddns.sync = fake_sync
        try:
            dns.sync_record("a.example.com", cfg, ip="1.1.1.1")
            dns.sync_record("b.example.com", cfg, ip="1.1.1.1")
        finally:
            ddns.sync = orig
        self.assertEqual(seen, ["default", "aliyun"])

        snap = dns.snapshot(cfg)
        providers = {item["record"]: item["provider"] for item in snap["records"]}
        self.assertEqual(providers, {"a.example.com": "cloudflare", "b.example.com": "aliyun"})
        self.assertIn("aliyun", snap["configured_providers"])
        self.assertIn("webhook", snap["configured_providers"])

        dns.set_provider("a.example.com", "dnspod")
        self.assertEqual(repo.get_dns_record("a.example.com")["provider"], "dnspod")
        with self.assertRaises(ValueError):
            dns.set_provider("a.example.com", "not-a-provider")
        with self.assertRaises(ValueError):
            dns.add_record("c.example.com", cfg, provider="not-a-provider")
        dns.add_record("c.example.com", cfg, provider="webhook")
        self.assertEqual(repo.get_dns_record("c.example.com")["provider"], "webhook")

    # ---- Cloudflare：多根域 / 多级后缀最长匹配、权限提示、账本回填与删除 ----
    def test_cf_zone_longest_suffix_match_supports_multi_level_and_multi_root(self) -> None:
        ddns.clear_zone_cache()
        fake = CfFake([
            {"id": "zone-co", "name": "co.uk"},
            {"id": "zone-ex", "name": "example.co.uk"},
            {"id": "zone-cn", "name": "example.com.cn"},
            {"id": "zone-other", "name": "other.com"},
        ])
        ddns.requests.get = fake.get
        headers = {"Authorization": "Bearer test-zone-token"}
        cfg = {"ddns_cf_token": "test-zone-token"}
        self.assertEqual(ddns._resolve_zone_id(headers, cfg, "a.b.example.co.uk"), "zone-ex")
        self.assertEqual(ddns._resolve_zone_id(headers, cfg, "cd.example.com.cn"), "zone-cn")
        self.assertEqual(ddns._resolve_zone_id(headers, cfg, "x.other.com"), "zone-other")
        self.assertEqual(ddns._resolve_zone_id(headers, cfg, "example.co.uk"), "zone-ex")
        # 只会拉一次 Zone 列表（缓存命中）
        self.assertEqual(fake.zone_calls, 1)
        # 手填 Zone ID 时不查列表
        self.assertEqual(
            ddns._resolve_zone_id(headers, {**cfg, "ddns_zone_id": "manual-zone"}, "x.unknown.dev"),
            "manual-zone",
        )
        self.assertEqual(fake.zone_calls, 1)
        # 不在任何可见 Zone 下的记录给明确提示
        with self.assertRaises(ValueError) as ctx:
            ddns._resolve_zone_id(headers, cfg, "a.unknown.dev")
        self.assertIn("Zone ID", str(ctx.exception))

    def test_cf_zone_permission_denied_explains_zone_read_or_manual_zone_id(self) -> None:
        ddns.clear_zone_cache()
        fake = CfFake([], zone_status=403)
        ddns.requests.get = fake.get
        ddns.requests.post = None  # 不需要
        res = ddns.test(
            {"ddns_cf_token": "test-no-zone-read", "ddns_enabled": "1"},
            provider="cloudflare", names=[],
        )
        self.assertFalse(res.status.startswith("✅"))
        self.assertIn("Zone:Read", res.detail)
        self.assertIn("手动填写 Zone ID", res.detail)

    def test_cf_test_with_manual_zone_id_uses_dns_records_api(self) -> None:
        ddns.clear_zone_cache()
        fake = CfFake([], zone_status=403)
        fake.records.append({"id": "r1", "name": "a.example.com", "content": "1.1.1.1", "type": "A"})
        ddns.requests.get = fake.get
        res = ddns.test(
            {"ddns_cf_token": "test-dns-edit-only", "ddns_zone_id": "zone-manual", "ddns_enabled": "1"},
            provider="cloudflare", names=[],
        )
        self.assertTrue(res.status.startswith("✅"), res.detail)
        self.assertEqual(fake.zone_calls, 0)

    def test_cf_sync_returns_cloud_ids_and_ledger_records_source(self) -> None:
        db.init_db()
        for table in ("dns_records", "events", "flags"):
            db.execute(f"DELETE FROM {table}")
        ddns.clear_zone_cache()
        cfg = {"ddns_cf_token": "test-cf-token", "ddns_enabled": "1"}
        fake = CfFake([{"id": "zone-1", "name": "example.com"}])
        ddns.requests.get = fake.get
        ddns.requests.post = fake.post
        ddns.requests.put = fake.put
        ddns.requests.delete = fake.delete
        repo.set_settings({**cfg, "ddns_records": '["a.example.com","b.example.com"]'})
        dns.add_record("a.example.com", repo.get_settings(), provider="cloudflare")
        dns.add_record("b.example.com", repo.get_settings(), provider="cloudflare")
        # a：云端没有 → 面板自动新建
        dns.sync_record("a.example.com", repo.get_settings(), ip="1.1.1.1")
        row_a = repo.get_dns_record("a.example.com")
        self.assertEqual(row_a["source"], "auto")
        self.assertEqual(row_a["zone_id"], "zone-1")
        self.assertTrue(row_a["cloud_record_id"])
        # b：云端已有 → 来源 = 云端已有
        fake.records.append({"id": "r-existing", "name": "b.example.com", "content": "2.2.2.2", "type": "A"})
        dns.sync_record("b.example.com", repo.get_settings(), ip="2.2.2.2")
        row_b = repo.get_dns_record("b.example.com")
        self.assertEqual(row_b["source"], "existing")
        self.assertEqual(row_b["cloud_record_id"], "r-existing")
        snap = {item["record"]: item for item in dns.snapshot(repo.get_settings())["records"]}
        self.assertEqual(snap["a.example.com"]["source"], "auto")
        self.assertEqual(snap["a.example.com"]["zone_id"], "zone-1")
        self.assertTrue(snap["a.example.com"]["cloud_record_id"])
        # 面板手动删除：云端 A 记录也删掉，本地账本移除
        removed = dns.remove_record("a.example.com", repo.get_settings())
        self.assertIn("已删除", removed["note"])
        self.assertIn(row_a["cloud_record_id"], fake.deleted)
        self.assertIsNone(repo.get_dns_record("a.example.com"))
        self.assertNotIn("a.example.com", ddns.records(repo.get_settings()))

    def test_provider_test_without_records(self) -> None:
        ali = AliFake()
        ddns.requests.get = ali.get
        res = ddns.test(_config(), provider="aliyun", names=[])
        self.assertTrue(res.status.startswith("✅"))
        dp = DnspodFake()
        ddns.requests.post = dp.post
        res2 = ddns.test(_config(), provider="dnspod", names=[])
        self.assertTrue(res2.status.startswith("✅"))
        wh = WebhookFake()
        ddns.requests.request = wh.request
        res3 = ddns.test(_config(), provider="webhook", names=[])
        self.assertTrue(res3.status.startswith("✅"))

    def test_aliyun_force_duplicate_returns_unchanged(self) -> None:
        fake = AliFake()
        fake.records.append({"RecordId": "r1", "RR": "cd", "Type": "A", "Value": "1.1.1.1", "TTL": 600})
        orig_get = fake.get

        def dup_get(url: str, timeout=None):  # noqa: ANN001
            params = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
            if params.get("Action") == "UpdateDomainRecord":
                return FakeResp(400, {"Code": "DomainRecordDuplicate", "Message": "记录已存在"})
            return orig_get(url, timeout=timeout)

        ddns.requests.get = dup_get
        result = ddns.sync("1.1.1.1", _config(), force=True, record="cd.example.com.cn", provider="aliyun")
        self.assertEqual(result.status, ddns.STATUS_UNCHANGED)
        self.assertFalse(result.changed)

    def test_dnspod_no_data_of_record_triggers_auto_create(self) -> None:
        fake = DnspodFake()
        orig_post = fake.post

        def nodata_post(url: str, data=None, headers=None, timeout=None):  # noqa: ANN001
            action = (headers or {}).get("X-TC-Action", "")
            if action == "DescribeRecordList" and not fake.records:
                fake.actions.append((action, json.loads((data or b"{}").decode("utf-8"))))
                return FakeResp(200, {"Response": {"Error": {
                    "Code": "ResourceNotFound.NoDataOfRecord", "Message": "记录列表为空"}}})
            return orig_post(url, data=data, headers=headers, timeout=timeout)

        ddns.requests.post = nodata_post
        result = ddns.sync("1.1.1.1", _config(), record="new.example.com.cn", provider="dnspod")
        self.assertEqual(result.status, ddns.STATUS_SYNCED)
        self.assertTrue(result.created)
        desc_body = [b for a, b in fake.actions if a == "DescribeRecordList"][0]
        self.assertEqual(desc_body.get("Subdomain"), "new")
        self.assertEqual(desc_body.get("RecordType"), "A")

    def test_cf_find_record_http_error_does_not_create_duplicate(self) -> None:
        ddns.clear_zone_cache()
        fake = CfFake([{"id": "zone-1", "name": "example.com"}])
        orig_get = fake.get

        def failing_get(url: str, headers=None, params=None, timeout=None):  # noqa: ANN001
            if "/dns_records" in url:
                return FakeResp(500, {"success": False})
            return orig_get(url, headers=headers, params=params, timeout=timeout)

        ddns.requests.get = failing_get
        ddns.requests.post = fake.post
        result = ddns.sync("1.1.1.1", {"ddns_enabled": "1", "ddns_cf_token": "tok"}, record="a.example.com", provider="cloudflare")
        self.assertTrue(result.status.startswith("❌"))
        self.assertEqual(fake.created, [])

    def test_switching_provider_clears_stale_cloud_ids_and_state(self) -> None:
        db.init_db()
        for table in ("dns_records", "events", "flags"):
            db.execute(f"DELETE FROM {table}")
        cfg = _config(ddns_records='["switch.example.com"]')
        repo.set_settings(cfg)
        repo.ensure_dns_record("switch.example.com", "cloudflare")
        repo.set_dns_cloud("switch.example.com", zone_id="cf-zone-hex", record_id="cf-rec-hex", source="auto")
        repo.set_dns_state("switch.example.com", "1.1.1.1", ddns.STATUS_SYNCED)
        dns.set_provider("switch.example.com", "dnspod")
        row = repo.get_dns_record("switch.example.com")
        self.assertEqual(row["provider"], "dnspod")
        self.assertEqual(row["zone_id"], "")
        self.assertEqual(row["cloud_record_id"], "")
        self.assertEqual(row["last_ip"], "")
        self.assertEqual(row["last_status"], "")


def tearDownModule() -> None:
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
