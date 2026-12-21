# -*- coding: utf-8 -*-
"""Deterministic regressions for burst suppression and fuzzy evidence limits."""

import json
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from monitor.core import platform as platforms
from monitor.dedup import engine as engine_module
from monitor.dedup import fingerprint as FP
from monitor.dedup.engine import DedupEngine
from monitor.dedup.ledger import Ledger
from monitor.dedup.registry import SourceRegistry


class DedupRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='sd_dedup_regression_')
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        plugins = {
            name: SimpleNamespace(
                name=name, display_name=name,
                publish_ts=lambda post: float(post['ts']),
                fingerprint_text=lambda post: post['content'])
            for name in ('alpha', 'beta', 'gamma')
        }
        self.plugin_patch = patch.dict(platforms._PLUGINS, plugins, clear=True)
        self.plugin_patch.start()
        self.addCleanup(self.plugin_patch.stop)
        yml = root / 'sources.yaml'
        yml.write_text('sources: []\n', encoding='utf-8')
        self.registry = SourceRegistry(str(yml), str(root / 'registry'))
        for sid in (1, 2):
            self.registry.create_source(sid=sid, name=f'pool{sid}')
        for name in plugins:
            self.registry.upsert_link(name, name, 1)
        self.ledger = Ledger(str(root / 'dedup'))
        self.config = SimpleNamespace(dedup={
            'enabled': True, 'fuzzy_threshold': 0.6, 'window_hours': 1,
            'near_miss_low': 0.4, 'sync_burst_window': 0})
        self.engine = DedupEngine(self.config, self.registry, self.ledger)

    async def ingest(self, platform, pid, ts=2000, text=None):
        # Different low-diversity bodies keep these burst tests independent of fuzzy matching.
        post = {'id': pid, 'ts': ts, 'content': text if text is not None else pid * 12}
        return await self.engine.ingest(platform, platform, post)

    async def test_burst_excludes_future_posts_outside_window(self):
        self.engine.burst_window = 60
        await self.ingest('alpha', 'a1', 2000)
        result = await self.ingest('beta', 'b1', 1900)
        self.assertEqual(result['decision'], 'canonical')

    async def test_burst_excludes_old_posts_outside_window(self):
        self.engine.burst_window = 60
        await self.ingest('alpha', 'a1', 1900)
        result = await self.ingest('beta', 'b1', 2000)
        self.assertEqual(result['decision'], 'canonical')

    async def test_burst_accepts_in_window_out_of_order_and_boundary(self):
        self.engine.burst_window = 60
        await self.ingest('alpha', 'a1', 2060)
        result = await self.ingest('beta', 'b1', 2000)
        self.assertEqual(result.get('reason'), 'sync_burst')
        self.assertEqual(self.ledger.get_alias('beta', 'b1')['dup_of']['pid'], 'a1')

    async def test_burst_filters_every_record_after_reordered_arrivals(self):
        self.engine.burst_window = 60
        await self.ingest('alpha', 'a1', 2000)
        await self.ingest('alpha', 'a2', 1800)
        await self.ingest('alpha', 'a3', 2010)
        result = await self.ingest('beta', 'b1', 2010)
        self.assertEqual(result['decision'], 'canonical')
        # Only the two in-window alpha events count, so beta's second post aligns.
        result = await self.ingest('beta', 'b2', 2010)
        self.assertEqual(result.get('reason'), 'sync_burst')
        self.assertEqual(self.ledger.get_alias('beta', 'b2')['dup_of']['pid'], 'a3')

    async def test_burst_counts_three_platforms_separately(self):
        self.engine.burst_window = 60
        for pid in ('a1', 'a2'):
            self.assertEqual((await self.ingest('alpha', pid))['decision'], 'canonical')
        self.assertEqual((await self.ingest('beta', 'b1'))['decision'], 'canonical')
        for pid in ('c1', 'c2', 'c3'):
            self.assertEqual((await self.ingest('gamma', pid))['decision'], 'canonical')

    async def test_burst_equal_counts_can_align_three_platforms(self):
        self.engine.burst_window = 60
        await self.ingest('alpha', 'a1')
        self.assertEqual((await self.ingest('beta', 'b1')).get('reason'), 'sync_burst')
        self.assertEqual((await self.ingest('gamma', 'c1')).get('reason'), 'sync_burst')
        self.assertEqual(self.ledger.get_alias('gamma', 'c1')['dup_of']['platform'], 'alpha')

    async def test_burst_counts_duplicates_and_does_not_count_refetches(self):
        self.engine.burst_window = 60
        await self.ingest('alpha', 'a1')
        await self.ingest('alpha', 'a2')
        await self.ingest('beta', 'b1')
        self.assertEqual((await self.ingest('beta', 'b2')).get('reason'), 'sync_burst')
        self.assertEqual((await self.ingest('beta', 'b3'))['decision'], 'canonical')
        self.assertEqual((await self.ingest('beta', 'b2'))['decision'], 'known')
        self.assertEqual((await self.ingest('alpha', 'a3')).get('reason'), 'sync_burst')
        self.assertEqual((await self.ingest('alpha', 'a4'))['decision'], 'canonical')

    async def test_burst_expires_by_reception_time_even_when_publish_time_stalls(self):
        self.engine.burst_window = 60
        clock = [100.0]
        fake_time = SimpleNamespace(time=time.time, monotonic=lambda: clock[0])
        with patch.object(engine_module, 'time', fake_time):
            await self.ingest('alpha', 'a1')
            clock[0] += 60.001
            result = await self.ingest('beta', 'b1')
        self.assertEqual(result['decision'], 'canonical')

    async def test_burst_does_not_follow_account_into_old_pool(self):
        self.engine.burst_window = 60
        await self.ingest('alpha', 'a1')
        self.registry.upsert_link('alpha', 'alpha', 2)
        self.engine.reissue_for_account('alpha', 'alpha', 2)
        result = await self.ingest('beta', 'b1')
        self.assertEqual(result['decision'], 'canonical')

    async def test_reissue_replaces_old_sid_index_and_keeps_aid_history(self):
        await self.ingest('alpha', 'a1')
        old = self.ledger.get_alias('alpha', 'a1')
        old_aid = old['aid']
        self.registry.upsert_link('alpha', 'alpha', 2)
        self.assertEqual(self.engine.reissue_for_account('alpha', 'alpha', 2), 1)
        new = self.ledger.get_alias('alpha', 'a1')
        self.assertIsNot(new, old)
        self.assertEqual(self.ledger.sid_index.get('1', []), [])
        self.assertEqual(self.ledger.sid_index.get('2', []), [new])
        self.assertIs(self.ledger.aid_index[old_aid], new)
        self.assertIs(self.ledger.aid_index[new['aid']], new)
        self.assertEqual(self.engine.reissue_for_account('alpha', 'alpha', 2), 0)

    async def test_short_phrase_does_not_swallow_long_post(self):
        await self.ingest('alpha', 'a1', text='抽奖转发')
        result = await self.ingest('beta', 'b1', text='抽奖转发用户评论有机会获得奖品还有活动细则')
        self.assertEqual(result['decision'], 'canonical')

    async def test_long_post_does_not_swallow_short_phrase(self):
        await self.ingest('alpha', 'a1', text='抽奖转发用户评论有机会获得奖品还有活动细则')
        result = await self.ingest('beta', 'b1', text='抽奖转发')
        self.assertEqual(result['decision'], 'canonical')

    async def test_exact_short_text_still_deduplicates(self):
        await self.ingest('alpha', 'a1', text='抽奖转发')
        result = await self.ingest('beta', 'b1', text='抽奖转发')
        self.assertEqual(result.get('reason'), 'exact')

    async def test_repetitive_low_information_text_does_not_fuzzy_match(self):
        await self.ingest('alpha', 'a1', text='哈' * 20)
        result = await self.ingest('beta', 'b1', text='哈' * 20 + '我们今天发布一条全新消息')
        self.assertEqual(result['decision'], 'canonical')

    async def test_sufficient_long_text_still_fuzzy_matches(self):
        text = '明天我们将在城市中心广场举行一场面向所有观众的精彩表演欢迎大家参与'
        await self.ingest('alpha', 'a1', text=text)
        result = await self.ingest('beta', 'b1', text=text + '具体时间稍后公布')
        self.assertEqual(result.get('reason'), 'fuzzy')

    async def test_old_short_fingerprint_is_guarded_after_restart(self):
        rec = {'h': FP.exact_hash('抽奖转发'), 'g': [['抽奖转发', 1]],
               'platform': 'alpha', 'pid': 'legacy', 'uid': 'alpha',
               't': 2000, 'bucket': 'sid:1'}
        path = self.ledger.fpr_dir / 'sid_1.jsonl'
        path.write_text(json.dumps(rec, ensure_ascii=False) + '\n', encoding='utf-8')
        self.ledger = Ledger(str(self.ledger.dir))
        self.engine = DedupEngine(self.config, self.registry, self.ledger)
        result = await self.ingest('beta', 'b1', text='抽奖转发用户评论有机会获得奖品还有活动细则')
        self.assertEqual(result['decision'], 'canonical')

    def test_empty_and_low_evidence_bags_are_incomparable(self):
        self.assertEqual(FP.containment(None, Counter()), 0)
        self.assertEqual(FP.containment(Counter({'test': 100}), Counter({'test': 100})), 0)


if __name__ == '__main__':
    unittest.main()
