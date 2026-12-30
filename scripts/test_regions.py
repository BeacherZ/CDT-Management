#!/usr/bin/env python3
"""阿里云动态地域目录与中文翻译表回归测试（dry-run + 桩，不联网）。

覆盖：
1. 基线地域包含中国站墨西哥（na-south-1）、巴西（sa-east-1）及巴黎/阿姆斯特丹/中卫/柔佛州；
2. 国际站严格排除中国大陆地域（即使阿里云 DescribeRegions 返回 cn-beijing 等）；
3. 已关停（含「已关停」字样）与本地地域不进新建下拉，但保留在中文翻译表；
4. 阿里云新增未知地域经 DescribeRegions 动态同步后，前后端目录与通知文案自动显示中文。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="cdt-regions-")
os.environ["CDT_DATA_DIR"] = _TMP
os.environ["CDT_DRY_RUN"] = "1"

from app import aliyun, db, messages, regions, repo  # noqa: E402


class RegionsTest(unittest.TestCase):
    def setUp(self) -> None:
        db.init_db()
        db.execute("DELETE FROM servers")
        repo.set_settings({regions.SETTING_KEY: ""})
        regions.clear_caches()

    def _add_server(self, label: str, site: str, region: str, ak: str) -> int:
        return repo.upsert_server(
            {
                "label": label,
                "access_key_id": ak,
                "access_key_secret": "fake-sk",
                "region_id": region,
                "site": site,
                "instance_id": f"i-{site}-01",
                "quota_gb": 200,
                "threshold_gb": 188,
            }
        )

    def test_baseline_includes_issue_15_and_isolates_international_mainland(self) -> None:
        cat = regions.catalog()
        by_id = {it["value"]: it for it in cat["items"]}
        self.assertIn("china", by_id["na-south-1"]["sites"])
        self.assertIn("international", by_id["na-south-1"]["sites"])
        self.assertIn("china", by_id["sa-east-1"]["sites"])
        self.assertIn("international", by_id["sa-east-1"]["sites"])
        self.assertIn("eu-west-2", by_id)
        self.assertIn("eu-west-3", by_id)
        self.assertIn("cn-zhongwei", by_id)
        self.assertEqual(by_id["me-central-1"]["sites"], ["international"])
        # 国际站绝不包含中国大陆地域
        intl_ids = {it["value"] for it in cat["items"] if "international" in it["sites"]}
        self.assertNotIn("cn-beijing", intl_ids)
        self.assertNotIn("cn-hangzhou", intl_ids)
        self.assertIn("cn-hongkong", intl_ids)

    def test_dynamic_refresh_filters_closed_and_mainland_and_learns_new_region(self) -> None:
        self._add_server("CN", "china", "ap-northeast-1", "AK-CN")
        self._add_server("INTL", "international", "cn-hongkong", "AK-INTL")

        def _fake_describe(acct: dict, *, accept_language: str = "zh-CN"):  # noqa: ARG001
            base = [
                {"region_id": "cn-beijing", "local_name": "华北2（北京）"},
                {"region_id": "cn-nanjing", "local_name": "华东5（南京-本地地域）已关停"},
                {"region_id": "cn-wuhan-lr", "local_name": "华中1（武汉-本地地域）"},
                {"region_id": "cn-hongkong", "local_name": "中国香港"},
                {"region_id": "na-south-1", "local_name": "墨西哥"},
                {"region_id": "sa-east-1", "local_name": "巴西（圣保罗）"},
                {"region_id": "af-south-1", "local_name": "南非（约翰内斯堡）"},
            ]
            if acct["site"] == "international":
                base.append({"region_id": "me-central-1", "local_name": "沙特（利雅得）"})
            return base

        with patch.object(aliyun, "describe_regions", side_effect=_fake_describe):
            res = regions.refresh_all(now_ts=1_700_000_000)

        self.assertTrue(res["ok"])
        self.assertEqual(set(res["updated_sites"]), {"china", "international"})
        cat = regions.catalog()
        by_id = {it["value"]: it for it in cat["items"]}

        # 新发现地域自动进入目录与通知翻译，中文排版规整
        self.assertIn("af-south-1", by_id)
        self.assertEqual(by_id["af-south-1"]["label"], "南非（约翰内斯堡）")
        self.assertEqual(by_id["af-south-1"]["group"], "其他海外")
        self.assertEqual(messages._region({"region_id": "af-south-1"}), "南非（约翰内斯堡）")
        self.assertEqual(by_id["cn-beijing"]["label"], "华北 2（北京）")

        # 国际站即使接口返回了 cn-beijing 也绝不进国际站下拉
        self.assertEqual(by_id["cn-beijing"]["sites"], ["china"])
        self.assertEqual(by_id["me-central-1"]["sites"], ["international"])

        # 已关停 / 本地地域不进新建下拉，但翻译表照常可查
        self.assertNotIn("cn-nanjing", by_id)
        self.assertNotIn("cn-wuhan-lr", by_id)
        self.assertEqual(regions.label_of("cn-nanjing"), "华东 5（南京-本地地域）")
        self.assertEqual(regions.label_of("cn-wuhan-lr"), "华中 1（武汉-本地地域）")

    def test_partial_site_failure_keeps_cached_regions(self) -> None:
        self._add_server("CN", "china", "ap-northeast-1", "AK-CN")
        self._add_server("INTL", "international", "cn-hongkong", "AK-INTL")

        def _flaky(acct: dict, *, accept_language: str = "zh-CN"):  # noqa: ARG001
            if acct["site"] == "china":
                raise RuntimeError("timeout")
            return [
                {"region_id": "cn-hongkong", "local_name": "中国香港"},
                {"region_id": "eu-west-2", "local_name": "法国（巴黎）"},
            ]

        with patch.object(aliyun, "describe_regions", side_effect=_flaky):
            res = regions.refresh_all(now_ts=1_700_000_000)
        self.assertTrue(res["ok"])
        self.assertEqual(res["updated_sites"], ["international"])
        cat = regions.catalog()
        china_ids = {it["value"] for it in cat["items"] if "china" in it["sites"]}
        # 中国站拉取失败时自动保留基线清单，不丢失任何选项
        self.assertIn("cn-hangzhou", china_ids)
        self.assertIn("na-south-1", china_ids)


def tearDownModule() -> None:
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
