# -*- coding: utf-8 -*-
"""判重日志时间轴分组与卡片字段。"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import make_mocked_request

from monitor.sd_api import SDHub
from monitor.sd_query import _first_sentence


class LogTimelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_groups_cards_and_other_events(self):
        hub = object.__new__(SDHub)
        posts = {
            ("weibo", "c1"): {"content": "主帖一完整首句。后续内容"},
        }
        hub.services = {"weibo": SimpleNamespace(storage=self._store(posts)),
                        "bili": SimpleNamespace(storage=self._store(posts))}
        hub.ledger = SimpleNamespace(
            alias={
                "weibo:c1": {"platform": "weibo", "pid": "c1", "uid": "u1",
                             "role": "canonical", "t": 200, "aid": "A1",
                             "released": True},
                "bili:d1": {"platform": "bili", "pid": "d1", "uid": "u2",
                            "role": "alias", "t": 205, "released": True,
                            "dup_of": {"platform": "weibo", "pid": "c1", "aid": "A1"}},
                "bili:c2": {"platform": "bili", "pid": "c2", "uid": "u3",
                            "role": "canonical", "t": 300, "aid": "A2",
                            "released": True},
                "weibo:d2": {"platform": "weibo", "pid": "d2", "uid": "u4",
                             "role": "alias", "t": 310, "released": False,
                             "dup_of": {"platform": "bili", "pid": "c2", "aid": "A2"}},
                "bili:d3": {"platform": "bili", "pid": "d3", "uid": "u3",
                            "role": "alias", "t": 320, "released": False,
                            "dup_of": {"platform": "bili", "pid": "c2", "aid": "A2"}},
            },
            read_log=lambda limit: [
                {"kind": "duplicate", "platform": "bili", "pid": "d3", "uid": "u3",
                 "t": 320, "time": 900, "dup_of": {"platform": "bili", "pid": "c2"},
                 "text": "重复三。其余"},
                {"kind": "near_miss", "platform": "bili", "pid": "c2", "uid": "u3",
                 "t": 300, "time": 860, "new_platform": "weibo", "new_pid": "x",
                 "text": "近失内容"},
                {"kind": "duplicate", "platform": "weibo", "pid": "d2", "uid": "u4",
                 "t": 310, "time": 850, "dup_of": {"platform": "bili", "pid": "c2"},
                 "text": "重复二。其余"},
                {"kind": "canonical", "platform": "bili", "pid": "c2", "uid": "u3",
                 "t": 300, "time": 800, "aid": "A2", "text": "主帖二。其余"},
                {"kind": "duplicate", "platform": "bili", "pid": "d1", "uid": "u2",
                 "t": 205, "time": 500, "dup_of": {"platform": "weibo", "pid": "c1"},
                 "released": True, "text": "重复一。其余"},
                {"kind": "canonical", "platform": "weibo", "pid": "c1", "uid": "u1",
                 "t": 200, "time": 400, "aid": "A1", "text": "主帖一日志快照。其余"},
            ],
        )
        hooks = {
            "display_text": lambda post: (post or {}).get("content") or "",
            "post_link": lambda uid, post: (
                f"https://posts.test/{post.get('id') or post.get('pid') or ''}", ""),
            "user_url": lambda uid: f"https://users.test/{uid}",
        }
        with patch("monitor.sd_query._plat_attr",
                   side_effect=lambda platform, name: hooks.get(name)):
            result = await hub.log_timeline(limit=1)
            self.assertTrue(result["has_more"])
            self.assertEqual(len(result["groups"]), 1)
            g = result["groups"][0]
            # 最新一组是 c2（时间 900），但只取 1 组再按时间正序返回
            self.assertEqual(g["key"], "bili:c2")
            self.assertEqual(g["canonical"]["sentence"], "主帖二。")
            self.assertEqual(len(g["duplicates"]), 2)
            self.assertEqual([d["sentence"] for d in g["duplicates"]],
                             ["重复二。", "重复三。"])
            self.assertFalse(g["duplicates"][0]["released"])
            self.assertEqual(g["canonical"]["post_link"], "https://posts.test/c2")
            self.assertEqual(g["canonical"]["user_link"], "https://users.test/u3")
            self.assertIn("near_miss", [e["kind"] for e in result["other_events"]])

            result2 = await hub.log_timeline(limit=10)
            self.assertFalse(result2["has_more"])
            self.assertEqual([x["key"] for x in result2["groups"]],
                             ["weibo:c1", "bili:c2"])
            c1 = result2["groups"][0]
            self.assertEqual(c1["canonical"]["sentence"], "主帖一完整首句。")
            self.assertEqual(c1["canonical"]["nickname"], "昵称-u1")
            d1 = c1["duplicates"][0]
            self.assertTrue(d1["released"])
            self.assertEqual(d1["sentence"], "重复一。")
            self.assertEqual(d1["post_link"], "https://posts.test/d1")

            req = make_mocked_request(
                "GET", "/api/sd/log/dedup?timeline=1&limit=1")
            resp = await hub.api_log(req)
            payload = json.loads(resp.text)
            self.assertEqual(len(payload["groups"]), 1)
            self.assertTrue(payload["has_more"])

    def _store(self, posts):
        class Store:
            def get_nickname(self, uid):
                return f"昵称-{uid}"

            async def load_post(self, uid, pid):
                for (plat, p), post in posts.items():
                    if p == pid:
                        return post
                return None
        return Store()


class FirstSentenceTests(unittest.TestCase):
    def test_first_sentence(self):
        self.assertEqual(_first_sentence("\u200b你好！后文。"), "你好！")
        self.assertEqual(_first_sentence("没有标点\n第二行"), "没有标点")
        self.assertEqual(_first_sentence(""), "")


if __name__ == "__main__":
    unittest.main()
