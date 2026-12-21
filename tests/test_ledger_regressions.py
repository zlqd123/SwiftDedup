#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Account ownership and timeline cursor regressions; no live services or plugins.

Run: python -m unittest discover -s tests -p test_ledger_regressions.py -v
"""

import json
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from aiohttp.test_utils import make_mocked_request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from monitor.dedup import fingerprint as FP
from monitor.dedup.engine import DedupEngine
from monitor.dedup.ledger import Ledger
from monitor.dedup.registry import SourceRegistry
from monitor.sd_api import SDHub


class TempLedgerMixin:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='ledger-regressions-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'dedup'

    def legacy_file(self, name, records):
        fpr = self.data / 'fpr'
        fpr.mkdir(parents=True, exist_ok=True)
        path = fpr / name
        path.write_text(''.join(json.dumps(r) + chr(10) for r in records), encoding='utf-8')
        return path

    def assert_indexes(self, ledger):
        indexed = []
        for bucket, records in ledger.buckets.items():
            times = [r.get('t') or 0 for r in records]
            self.assertEqual(times, sorted(times))
            self.assertEqual(times, ledger._bucket_times[bucket])
            for rec in records:
                self.assertEqual(rec['bucket'], bucket)
                self.assertTrue(any(r is rec for r in ledger.exact_index[rec['h']]))
                indexed.append(id(rec))
        self.assertCountEqual(indexed, [id(r) for rs in ledger.exact_index.values() for r in rs])
        self.assertEqual(set(ledger.buckets), set(ledger._bucket_times))

    def make_registry(self):
        yaml_path = self.root / 'sources.yaml'
        yaml_path.write_text('sources: []', encoding='utf-8')
        reg = SourceRegistry(str(yaml_path), str(self.root / 'registry'))
        for sid in (1, 2, 3):
            reg.create_source(sid=sid, name=f'pool {sid}')
            reg.upsert_link('ledger-peer', f'peer-{sid}', sid)
        reg.upsert_link('ledger-source', 'moving', 1)
        reg.upsert_link('ledger-source', 'staying', 1)
        return reg

    @staticmethod
    def make_engine(registry, ledger):
        config = SimpleNamespace(dedup={'enabled': True, 'fuzzy_threshold': 0.6,
                                       'window_hours': 1, 'sync_burst_window': 0})
        engine = DedupEngine(config, registry, ledger)
        engine.publish_ts = lambda platform, post: float(post['ts'])
        return engine

    @staticmethod
    def fingerprint(pid, uid='moving', ts=100, bucket='sid:1', text=None):
        normalized = FP.normalize(text or f'fingerprint {pid}')
        return {'h': FP.exact_hash(normalized), 'g': FP.bags_to_json(FP.ngram_bags(normalized)),
                'platform': 'ledger-source', 'pid': pid, 'uid': uid, 't': ts,
                'bucket': bucket}


class FingerprintBucketsTests(TempLedgerMixin, unittest.TestCase):
    def test_legacy_sid_files_merge_into_account_without_rewrite(self):
        a = self.legacy_file('sid_1.jsonl', [self.fingerprint('later', ts=300),
                                           self.fingerprint('other', uid='staying', ts=200)])
        b = self.legacy_file('sid_2.jsonl', [self.fingerprint('earlier', ts=100, bucket='sid:2')])
        c = self.legacy_file('acct_ledger-source_moving.jsonl',
                             [self.fingerprint('middle', ts=200, bucket='acct:ledger-source:moving')])
        before = {p: p.read_bytes() for p in (a, b, c)}
        ledger = Ledger(str(self.data))
        self.assertEqual(set(ledger.buckets), {'acct:ledger-source:moving',
                                               'acct:ledger-source:staying'})
        self.assertEqual([r['pid'] for r in ledger.buckets['acct:ledger-source:moving']],
                         ['earlier', 'middle', 'later'])
        window = ledger.window_records(['acct:ledger-source:moving'], 100, 200)
        self.assertEqual([r['pid'] for r in window], ['earlier', 'middle'])
        self.assert_indexes(ledger)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        restarted = Ledger(str(self.data))
        self.assertEqual(ledger.buckets, restarted.buckets)
        self.assert_indexes(restarted)
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_append_uses_account_bucket_for_memory_disk_and_exact_index(self):
        ledger = Ledger(str(self.data))
        incoming = self.fingerprint('later', ts=300)
        incoming['g'] = Counter({'gram': 2})
        original = dict(incoming)
        ledger.append_fingerprint('sid:1', incoming)
        ledger.append_fingerprint('sid:2', self.fingerprint('earlier', ts=100, bucket='sid:99'))
        self.assertEqual(incoming, original)
        self.assertIsInstance(incoming['g'], Counter)
        self.assertEqual(set(ledger.buckets), {'acct:ledger-source:moving'})
        self.assertEqual(ledger._bucket_times['acct:ledger-source:moving'], [100, 300])
        self.assert_indexes(ledger)
        paths = list(ledger.fpr_dir.glob('*.jsonl'))
        self.assertEqual([p.name for p in paths], ['acct_ledger-source_moving.jsonl'])
        persisted = [json.loads(line) for line in paths[0].read_text(encoding='utf-8').splitlines()]
        self.assertTrue(all(r['bucket'] == 'acct:ledger-source:moving' for r in persisted))
        self.assertEqual(persisted[0]['g'], [['gram', 2]])
        restarted = Ledger(str(self.data))
        self.assertEqual(ledger.buckets, restarted.buckets)
        self.assert_indexes(restarted)

    def test_legacy_missing_uid_recovers_only_from_matching_alias(self):
        rec = self.fingerprint('recover')
        del rec['uid']
        path = self.legacy_file('sid_1.jsonl', [rec])
        alias = {'platform': 'ledger-source', 'pid': 'recover', 'uid': 'moving',
                 'sid': '2', 'role': 'canonical', 't': 100}
        (self.data / 'alias.json').write_text(json.dumps({'ledger-source:recover': alias}),
                                             encoding='utf-8')
        original = path.read_bytes()
        ledger = Ledger(str(self.data))
        recovered = ledger.buckets['acct:ledger-source:moving'][0]
        self.assertEqual(recovered['uid'], 'moving')
        self.assertNotIn('sid:1', ledger.buckets)
        self.assert_indexes(ledger)
        self.assertEqual(path.read_bytes(), original)

    def test_unidentifiable_legacy_record_keeps_sid_and_warns(self):
        rec = self.fingerprint('unknown')
        rec.pop('uid')
        path = self.legacy_file('sid_1.jsonl', [rec])
        original = path.read_bytes()
        with patch('monitor.dedup.ledger.logger.warning') as warning:
            ledger = Ledger(str(self.data))
        warning.assert_called_once()
        self.assertIn('无法随账号换源', warning.call_args.args[0])
        self.assertEqual(set(ledger.buckets), {'sid:1'})
        self.assertNotIn('uid', ledger.buckets['sid:1'][0])
        self.assert_indexes(ledger)
        self.assertEqual(path.read_bytes(), original)

    def test_legacy_identity_is_sufficient_even_without_bucket_field(self):
        rec = self.fingerprint('no-bucket', uid=0)
        del rec['bucket']
        self.legacy_file('sid_1.jsonl', [rec])
        ledger = Ledger(str(self.data))
        self.assertEqual(set(ledger.buckets), {'acct:ledger-source:0'})
        self.assert_indexes(ledger)


class AccountOwnershipTests(TempLedgerMixin, unittest.IsolatedAsyncioTestCase):
    async def test_seeded_history_follows_current_registry_without_alias(self):
        text = '历史播种账号指纹用于验证换源后按当前归属查询指纹池' * 4
        path = self.legacy_file('sid_1.jsonl', [self.fingerprint('seed', text=text)])
        original = path.read_bytes()
        registry = self.make_registry()
        ledger = Ledger(str(self.data))
        engine = self.make_engine(registry, ledger)
        registry.upsert_link('ledger-source', 'moving', 2)
        self.assertEqual(engine.reissue_for_account('ledger-source', 'moving', 2), 0)
        found = await engine.ingest('ledger-peer', 'peer-2',
                                    {'id': 'new-pool', 'ts': 110, 'content': text})
        self.assertEqual((found['decision'], found['reason']), ('duplicate', 'exact'))
        old = await engine.ingest('ledger-peer', 'peer-1',
                                  {'id': 'old-pool', 'ts': 110, 'content': text})
        self.assertEqual(old['decision'], 'canonical')
        self.assertEqual(path.read_bytes(), original)
        self.assert_indexes(ledger)

    async def test_live_fingerprints_follow_repeated_moves_and_restarts(self):
        registry = self.make_registry()
        ledger = Ledger(str(self.data))
        engine = self.make_engine(registry, ledger)
        text = '账号换源指纹归属必须保持精确和模糊索引同步并排除旧池成员' * 4
        initial = await engine.ingest('ledger-source', 'moving',
                                      {'id': 'origin', 'ts': 1700000000, 'content': text})
        self.assertEqual(initial['decision'], 'canonical')
        current = 1
        for turn, destination in enumerate((2, 3, 1, 2)):
            with self.subTest(destination=destination, turn=turn):
                self.assertTrue(registry.upsert_link('ledger-source', 'moving', destination))
                self.assertGreaterEqual(engine.reissue_for_account('ledger-source', 'moving', destination), 1)
                owned = [r for rs in ledger.buckets.values() for r in rs
                         if r.get('platform') == 'ledger-source' and r.get('uid') == 'moving']
                self.assertEqual(len(owned), 1)
                for sid in (1, 2, 3):
                    pool = registry.buckets_for_sid(sid)
                    actual = [r for r in ledger.bucket_records(pool)
                              if r.get('platform') == 'ledger-source' and r.get('uid') == 'moving']
                    self.assertEqual(actual, owned if sid == destination else [])
                    window = [r for r in ledger.window_records(pool, 1699999999, 1700000001)
                              if r.get('platform') == 'ledger-source' and r.get('uid') == 'moving']
                    self.assertEqual(window, actual)
                if turn == 0:
                    exact = await engine.ingest('ledger-peer', f'peer-{destination}',
                                                {'id': 'exact', 'ts': 1700000001, 'content': text})
                    self.assertEqual((exact['decision'], exact['reason']), ('duplicate', 'exact'))
                    fuzzy = await engine.ingest('ledger-peer', f'peer-{destination}',
                                                {'id': 'fuzzy', 'ts': 1700000002,
                                                 'content': text + '增加新的附加文字'})
                    self.assertEqual((fuzzy['decision'], fuzzy['reason']), ('duplicate', 'fuzzy'))
                    old = await engine.ingest('ledger-peer', f'peer-{current}',
                                              {'id': 'old-exact', 'ts': 1700000001, 'content': text})
                    self.assertEqual(old['decision'], 'canonical')
                ledger.flush(force=True)
                ledger = Ledger(str(self.data))
                registry = SourceRegistry(str(registry.yaml_path), str(self.root / 'registry'))
                engine = self.make_engine(registry, ledger)
                self.assertEqual(registry.sid_of('ledger-source', 'moving'), destination)
                self.assertEqual(ledger.get_alias('ledger-source', 'origin')['sid'], str(destination))
                self.assert_indexes(ledger)
                current = destination


def populate_timeline(ledger):
    visible = [(101, '0', 'alpha'), (99, '999', 'zulu')]
    visible += [(100, pid, platform) for pid in ('9', '7', '10')
                for platform in ('alpha', 'beta', 'zulu')]
    visible.append((100, '7', 'released'))
    for ts, pid, platform in reversed(visible):
        rec = {'platform': platform, 'pid': pid, 'uid': 'user', 'sid': '7',
               'role': 'alias' if platform == 'released' else 'canonical',
               'released': True, 't': ts, 'aid': f'{platform}-{pid}'}
        ledger.put_alias(platform, pid, rec)
    ledger.put_alias('hidden', 'hidden', {'platform': 'hidden', 'pid': 'hidden', 'sid': '7',
                                         'role': 'alias', 'released': False, 't': 200})
    ledger.put_alias('elsewhere', 'elsewhere', {'platform': 'elsewhere', 'pid': 'elsewhere',
                                               'sid': '8', 'role': 'canonical', 't': 200})
    return sorted(visible, reverse=True)


def timeline_keys(records):
    return [(r['t'], str(r['pid']), r['platform']) for r in records]


class TimelineCursorTests(TempLedgerMixin, unittest.TestCase):
    def test_every_page_size_preserves_all_cross_platform_ties(self):
        ledger = Ledger(str(self.data))
        expected = populate_timeline(ledger)
        self.assertEqual(expected[1:4], [(100, '9', 'zulu'), (100, '9', 'beta'),
                                         (100, '9', 'alpha')])
        for size in (1, 2, 3, 4, 10):
            with self.subTest(page_size=size):
                actual, cursor = [], {}
                for _ in range(len(expected) + 1):
                    page = ledger.timeline_for_sid(7, limit=size, **cursor)
                    if not page:
                        break
                    actual.extend(timeline_keys(page))
                    last = page[-1]
                    cursor = {'before_ts': last['t'], 'before_pid': last['pid'],
                              'before_platform': last['platform']}
                self.assertEqual(actual, expected)
                self.assertEqual(len(actual), len(set(actual)))

    def test_legacy_cursor_semantics_are_unchanged(self):
        ledger = Ledger(str(self.data))
        expected = populate_timeline(ledger)
        only_time = ledger.timeline_for_sid(7, before_ts=100)
        self.assertEqual(timeline_keys(only_time), [r for r in expected if r[0] < 100])
        old_pair = ledger.timeline_for_sid(7, before_ts=100, before_pid='7')
        self.assertEqual(timeline_keys(old_pair), [r for r in expected if r[:2] < (100, '7')])
        no_pid = ledger.timeline_for_sid(7, before_ts=100, before_platform='zulu')
        self.assertEqual(timeline_keys(no_pid), timeline_keys(only_time))

    def test_tie_order_and_cursor_survive_restart(self):
        ledger = Ledger(str(self.data))
        expected = populate_timeline(ledger)
        ledger.flush(force=True)
        restarted = Ledger(str(self.data))
        self.assertEqual(timeline_keys(restarted.timeline_for_sid(7)), expected)
        self.assertEqual(timeline_keys(restarted.timeline_for_sid(
            7, before_ts=100, before_pid='7', before_platform='zulu')),
            [r for r in expected if r < (100, '7', 'zulu')])


class SourcePostsCursorTests(TempLedgerMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.ledger = Ledger(str(self.data))
        self.expected = populate_timeline(self.ledger)
        config = SimpleNamespace(api={}, dedup={'tail_note': False})
        self.hub = SDHub(config, SimpleNamespace(ledger=self.ledger),
                         SimpleNamespace(has_sid=lambda sid: sid == 7))

    async def fetch(self, query=None, sid='7'):
        uri = f'/data/sd/source/{sid}/posts?' + urlencode(query or {})
        request = make_mocked_request('GET', uri, match_info={'sid': sid})
        return await self.hub.source_posts(request)

    async def test_http_pagination_round_trips_all_three_cursor_fields(self):
        actual, query = [], {'limit': 1}
        for _ in range(len(self.expected) + 1):
            response = await self.fetch(query)
            self.assertEqual(response.status, 200)
            payload = json.loads(response.text)
            actual.extend((r['ts'], r['pid'], r['platform']) for r in payload['items'])
            if not payload['has_more']:
                self.assertIsNone(payload['next_before'])
                self.assertIsNone(payload['next_before_pid'])
                self.assertIsNone(payload['next_before_platform'])
                break
            last = payload['items'][-1]
            self.assertEqual((payload['next_before'], payload['next_before_pid'],
                              payload['next_before_platform']),
                             (last['ts'], last['pid'], last['platform']))
            query = {'limit': 1, 'before': payload['next_before'],
                     'before_pid': payload['next_before_pid'],
                     'before_platform': payload['next_before_platform']}
        self.assertEqual(actual, self.expected)
        self.assertEqual(len(actual), len(set(actual)))

    async def test_http_forwards_the_platform_and_preserves_pair_cursor(self):
        with patch.object(self.ledger, 'timeline_for_sid', wraps=self.ledger.timeline_for_sid) as timeline:
            response = await self.fetch({'limit': 2, 'before': 100, 'before_pid': '7',
                                         'before_platform': 'zulu'})
            timeline.assert_called_once_with(7, limit=3, before_ts=100.0,
                                             before_pid='7', before_platform='zulu')
        payload = json.loads(response.text)
        self.assertEqual([(r['ts'], r['pid'], r['platform']) for r in payload['items']],
                         [r for r in self.expected if r < (100, '7', 'zulu')][:2])
        old = json.loads((await self.fetch({'limit': 100, 'before': 100, 'before_pid': '7'})).text)
        self.assertEqual([(r['ts'], r['pid'], r['platform']) for r in old['items']],
                         [r for r in self.expected if r[:2] < (100, '7')])

    async def test_http_timestamp_only_empty_page_and_source_errors(self):
        payload = json.loads((await self.fetch({'before': 100})).text)
        self.assertEqual([(r['ts'], r['pid'], r['platform']) for r in payload['items']],
                         [r for r in self.expected if r[0] < 100])
        empty = json.loads((await self.fetch({'before': 0})).text)
        self.assertEqual(empty['items'], [])
        self.assertFalse(empty['has_more'])
        self.assertIsNone(empty['next_before_platform'])
        self.assertEqual((await self.fetch(sid='bad')).status, 400)
        self.assertEqual((await self.fetch(sid='8')).status, 404)


if __name__ == '__main__':
    unittest.main()
