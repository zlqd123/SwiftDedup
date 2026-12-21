# -*- coding: utf-8 -*-
"""plugin_sdk：公共层契约与纯基础设施测试。"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from monitor.plugin_sdk import SDK_VERSION, FeedBuilder, WatchlistStore
from monitor.plugin_sdk.browser import BrowserUtilityMixin
from monitor.plugin_sdk.dashboard import DashboardBase
from monitor.plugin_sdk.routes import register_feed_routes

ROOT = Path(__file__).resolve().parents[1]


class WatchlistStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.file = Path(self._tmp.name) / "watchlist.json"
        self.store = WatchlistStore(self.file)
        await self.store._load_watchlist()

    async def asyncTearDown(self):
        self._tmp.cleanup()

    async def test_add_remove_and_reload(self):
        self.assertTrue(await self.store.add_to_watchlist("10001"))
        self.assertFalse(await self.store.add_to_watchlist("10001"))
        self.assertEqual(await self.store.get_watchlist(), {"10001"})
        self.store._watchlist_mtime = 0
        await self.store.check_watchlist_reload()
        self.assertEqual(await self.store.get_watchlist(), {"10001"})
        self.assertTrue(await self.store.remove_from_watchlist("10001"))
        self.assertFalse(await self.store.remove_from_watchlist("10001"))

    async def test_nickname_set_and_delete(self):
        await self.store.set_nickname("10001", "小明")
        self.assertEqual(self.store.get_nickname("10001"), "小明")
        await self.store.delete_nickname("10001")
        self.assertEqual(self.store.get_nickname("10001"), "")
        data = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(data["nicknames"], {})

    async def test_empty_name_keeps_existing_nickname(self):
        await self.store.set_nickname("10001", "小明")
        await self.store.set_nickname("10001", "")
        self.assertEqual(self.store.get_nickname("10001"), "小明")

    async def test_bad_json_keeps_memory_cache(self):
        await self.store.add_to_watchlist("10001")
        self.store._watchlist_loaded_once = True
        self.file.write_text("{bad", encoding="utf-8")
        self.store._watchlist_mtime = 0
        await self.store._load_watchlist()
        self.assertEqual(await self.store.get_watchlist(), {"10001"})

    async def test_save_protects_empty_cache(self):
        self.store._watchlist_loaded_once = True
        self.file.write_text('{"users": ["1"], "nicknames": {}}', encoding="utf-8")
        await self.store._save_watchlist()
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["users"], ["1"])


class FeedBuilderTests(unittest.TestCase):
    def test_rss_and_atom_contain_items(self):
        fb = FeedBuilder(title="T", link="https://e.test/u/1", description="D",
                         generator="test-gen")
        item = {"title": "标题", "link": "https://e.test/p/1", "guid": "https://e.test/p/1",
                "pub_date": "Tue, 14 Nov 2023 22:13:20 +0000",
                "html": "<p>x &amp; y</p>"}
        rss = fb.render_rss([item])
        atom = fb.render_atom([item], feed_id="tag:test,2026:user_1",
                              updated="2023-11-14T22:13:20+00:00",
                              self_link="https://e.test/atom/1",
                              alternate_link="https://e.test/u/1")
        self.assertIn("<rss version=\"2.0\">", rss)
        self.assertIn("<title>标题</title>", rss)
        self.assertIn("<content type=\"html\">", atom)
        self.assertIn("<id>https://e.test/p/1</id>", atom)
        self.assertIn("</feed>", atom)


class StubDashboard(DashboardBase):
    name = "stub"

    def _classify(self, t, lv, msg):
        self.events.append({"t": t, "kind": "info", "msg": msg})

    def _accounts(self):
        return []

    def _system_stats(self):
        return {"starts": 1}

    def _extra_stats(self):
        return {"extra": True}

    def _page_context(self):
        return {
            "page_title": "Stub · 面板", "brand": "Stub面板", "h1": "Stub监控",
            "latest_label": "最新", "config_json": json.dumps({"apiBase": "/ui/stub"}),
            "platform_js": "",
        }


class DashboardBaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.config = SimpleNamespace(
            name="stub", data_root=Path(self._tmp.name),
            logging={"dashboard_level": "INFO"}, browser={"channel": "chromium"},
            api={"port": 28801})
        self.dash = StubDashboard(self.config, None, None)

    def tearDown(self):
        self._tmp.cleanup()

    def test_stats_shape(self):
        stats = self.dash.stats()
        self.assertEqual(stats["system"], {"starts": 1})
        self.assertTrue(stats["extra"])
        self.assertEqual(stats["accounts"], [])
        self.assertEqual(stats["page_level"], "INFO")

    def test_note_request_counts_uid(self):
        self.dash.note_request("GET", "/data/stub/user/1234567")
        self.assertEqual(self.dash.uid_total["1234567"], 1)
        self.assertEqual(self.dash.api_stats["GET /data/stub/user/{id}"]["count"], 1)

    def test_page_uses_shared_template(self):
        resp = self.dash.page(None)
        self.assertEqual(resp.status, 200)
        self.assertIn("Stub监控", resp.text)
        self.assertIn("/ui/assets/platform-dashboard.js", resp.text)


class BrowserUtilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_media_route_blocks_and_allows(self):
        class Owner(BrowserUtilityMixin):
            pass

        owner = Owner()
        calls = []

        class Route:
            def __init__(self, resource_type, url):
                self.request = SimpleNamespace(resource_type=resource_type, url=url)

            async def abort(self):
                calls.append("abort")

            async def continue_(self):
                calls.append("continue")

        owner._block_media = True
        await owner._media_route(Route("image", "https://x.test/a.png"))
        await owner._media_route(Route("document", "https://x.test/page"))
        await owner._media_route(Route("xhr", "https://x.test/a.png"))
        owner._block_media = False
        await owner._media_route(Route("image", "https://x.test/a.png"))
        self.assertEqual(calls, ["abort", "continue", "abort", "continue"])


class ComplianceTests(unittest.TestCase):
    def test_sdk_version(self):
        self.assertGreaterEqual(SDK_VERSION, 1)

    def test_sdk_has_no_platform_specific_words(self):
        text = "\n".join(p.read_text(encoding="utf-8").lower()
                         for p in (Path(__file__).resolve().parents[1] / "monitor" / "plugin_sdk").glob("*.py"))
        for word in ("bilibili", "bili", "weibo", "微博", "b站"):
            self.assertNotIn(word, text)

    def test_route_helper_registers_feed_routes(self):
        from aiohttp import web

        app = web.Application()
        async def rss(request):
            return web.Response()
        async def atom(request):
            return web.Response()
        register_feed_routes(app, "/stub", rss, atom)
        paths = sorted(r.resource.canonical for r in app.router.routes())
        self.assertIn("/rss/stub/{id}", paths)
        self.assertIn("/atom/stub/{id}", paths)


if __name__ == "__main__":
    unittest.main()
