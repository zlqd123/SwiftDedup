# -*- coding: utf-8 -*-
"""迁移前 golden：RSS/Atom 输出与面板 stats 字段形状。"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
PLATFORM = ROOT / "platform"


def _ensure_platform():
    import sys
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))


class FeedGoldenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_platform()
        cls.golden = json.loads((FIXTURES / "feed_golden.json").read_text(encoding="utf-8"))

    def test_bili_feed_output(self):
        from bili.storage import APIServer
        cfg = SimpleNamespace(api={"host": "127.0.0.1", "port": 28801, "prefix": "/bili"},
                              temp_user_ids=[], external_base_url="https://feeds.example.test",
                              name="bili")
        srv = object.__new__(APIServer)
        srv.config = cfg
        srv.host, srv.port = "127.0.0.1", 28801
        dynamics = [
            {"id": "BV1xx411c7mD", "bvid": "BV1xx411c7mD", "publish_ts": 1700000000,
             "content": "第一条动态 https://example.com/a\n第二行", "title": "标题",
             "url": "https://t.bilibili.com/1", "author": "作者A",
             "images": ["https://i0.hdslb.com/a.jpg"]},
            {"id": "2", "publish_ts": 1700003600, "content": "第二条\n无图",
             "url": "//t.bilibili.com/2"},
        ]
        self.assertEqual(srv._build_rss("测试用户", "10001", dynamics, "https://feeds.example.test"),
                         self.golden["bili"]["rss"])
        self.assertEqual(srv._build_atom("测试用户", "10001", dynamics, "https://feeds.example.test"),
                         self.golden["bili"]["atom"])

    def test_weibo_feed_output(self):
        from weibo.storage import APIServer
        cfg = SimpleNamespace(api={"host": "127.0.0.1", "port": 28801, "prefix": "/weibo"},
                              temp_user_ids=[], external_base_url="https://feeds.example.test",
                              name="weibo")
        srv = object.__new__(APIServer)
        srv.config = cfg
        srv.host, srv.port = "127.0.0.1", 28801
        posts = [
            {"idstr": "W1", "mblogid": "Abc123", "timestamp": 1700000000,
             "text_raw": "微博正文 https://t.cn/abc\n第二行",
             "user": {"screen_name": "作者B"}, "images": ["https://wx1.sinaimg.cn/a.jpg"]},
            {"idstr": "W2", "mblogid": "Def456", "timestamp": 1700003600,
             "text_raw": "第二条", "images": []},
        ]
        self.assertEqual(srv._build_rss("测试用户", "10002", posts, "https://feeds.example.test"),
                         self.golden["weibo"]["rss"])
        self.assertEqual(srv._build_atom("测试用户", "10002", posts, "https://feeds.example.test"),
                         self.golden["weibo"]["atom"])

    def test_sd_feed_output(self):
        from monitor.sd_api import SDHub
        hub = object.__new__(SDHub)
        hub.external_base_url = "https://feeds.example.test"
        src = {"sid": 1, "name": "主站"}
        items = [
            {"aid": "A1", "platform": "weibo", "pid": "W1", "text": "聚合正文\n第二行",
             "images": ["https://img.test/1.jpg"], "link": "https://weibo.com/1/Abc123",
             "published": "2023-11-14T22:13:20+00:00",
             "pubDate": "Tue, 14 Nov 2023 22:13:20 +0000"},
            {"aid": "", "platform": "bili", "pid": "B2", "text": "第二条", "images": [],
             "link": "https://t.bilibili.com/2",
             "published": "2023-11-15T01:00:00+00:00",
             "pubDate": "Wed, 15 Nov 2023 01:00:00 +0000"},
        ]
        self.assertEqual(hub._build_feed("rss", src, items), self.golden["sd"]["rss"])
        self.assertEqual(hub._build_feed("atom", src, items), self.golden["sd"]["atom"])


class DashboardShapeGoldenTests(unittest.TestCase):
    def test_stats_shape(self):
        _ensure_platform()
        import importlib
        golden = json.loads((FIXTURES / "dashboard_golden.json").read_text(encoding="utf-8"))
        for plat, modname in (("bili", "bili.dashboard"), ("weibo", "weibo.dashboard")):
            with self.subTest(platform=plat), tempfile.TemporaryDirectory() as td:
                mod = importlib.import_module(modname)
                cfg = SimpleNamespace(name=plat, data_root=Path(td),
                                      logging={"dashboard_level": "INFO"},
                                      browser={"channel": "chromium", "headless": True},
                                      api={"port": 28801}, monitor={})
                stats = mod.Dashboard(cfg, None, None).stats()
                self.assertEqual(sorted(stats), golden[plat]["top"])
                self.assertEqual(sorted(stats["system"]), golden[plat]["system"])


if __name__ == "__main__":
    unittest.main()
