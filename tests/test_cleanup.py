# -*- coding: utf-8 -*-

"""统一清理调度的核心回归：裁剪、缓存清理、任务调度与失败隔离。"""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from monitor.cleanup import (CleanupJob, CleanupScheduler, prune_browser_cache,
                             prune_dedup_ledger)


def _old(path: Path, days: float):
    ts = time.time() - days * 86400
    os.utime(path, (ts, ts))


class PruneDedupLedgerTests(unittest.TestCase):
    def test_prunes_old_fingerprints_and_rotated_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            dedup = Path(tmp)
            (dedup / 'fpr').mkdir()
            f = dedup / 'fpr' / 'acct_p_1.jsonl'
            old = {'h': 'old', 't': time.time() - 400 * 86400}
            new = {'h': 'new', 't': time.time() - 10 * 86400}
            f.write_text(
                json.dumps(old) + '\n' + json.dumps(new) + '\n'
                + 'not-json\n' + '\n', encoding='utf-8')
            rotated = dedup / 'dedup_log.jsonl.1'
            rotated.write_text('x\n', encoding='utf-8')
            _old(rotated, 40)

            removed = prune_dedup_ledger(dedup, fpr_days=365, log_days=30)

            self.assertEqual(removed, 1)
            kept = [json.loads(l) for l in
                    f.read_text(encoding='utf-8').splitlines() if l.startswith('{')]
            self.assertEqual([r['h'] for r in kept], ['new'])
            # 解析不了的行不误删
            self.assertIn('not-json', f.read_text(encoding='utf-8'))
            self.assertFalse(rotated.exists())

    def test_fresh_log_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            dedup = Path(tmp)
            (dedup / 'fpr').mkdir()
            rotated = dedup / 'dedup_log.jsonl.1'
            rotated.write_text('x\n', encoding='utf-8')
            prune_dedup_ledger(dedup, fpr_days=365, log_days=30)
            self.assertTrue(rotated.exists())


class PruneBrowserCacheTests(unittest.TestCase):
    def test_only_disposable_cache_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            cache = profile / 'Default' / 'Cache'
            cache.mkdir(parents=True)
            old = cache / 'old.bin'
            new = cache / 'new.bin'
            old.write_bytes(b'x' * 1024)
            new.write_bytes(b'y' * 1024)
            _old(old, 40)

            cookies = profile / 'Default' / 'Cookies'
            cookies.write_bytes(b'login')
            _old(cookies, 400)

            freed = prune_browser_cache(profile, days=30)

            self.assertGreater(freed, 0)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
            self.assertTrue(cookies.exists())      # 登录态绝不删除

    def test_disabled_by_zero_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            cache = profile / 'Default' / 'Cache'
            cache.mkdir(parents=True)
            f = cache / 'old.bin'
            f.write_bytes(b'x')
            _old(f, 40)
            self.assertEqual(prune_browser_cache(profile, days=0), 0)
            self.assertTrue(f.exists())


class CleanupSchedulerTests(unittest.IsolatedAsyncioTestCase):
    def _scheduler(self, tmp, enabled=True):
        config = SimpleNamespace(
            maintenance={'cleanup': {'enabled': enabled}},
            data_root=Path(tmp))
        return CleanupScheduler(config)

    async def test_interval_and_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            sched = self._scheduler(tmp)
            calls = []
            sched.register(CleanupJob('fast', 0, lambda: calls.append('fast')))
            sched.register(CleanupJob('slow', 3600, lambda: calls.append('slow'),
                                     run_on_startup=True))

            await sched.run_startup()
            self.assertEqual(calls, ['slow'])

            await sched.tick()
            self.assertEqual(calls, ['slow', 'fast'])   # slow 刚在启动期跑过，未到期
            calls.clear()
            await sched.tick()          # fast 到期，slow 未到期
            self.assertEqual(calls, ['fast'])

    async def test_async_runner_and_failure_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            sched = self._scheduler(tmp)
            calls = []

            def boom():
                calls.append('boom')
                raise RuntimeError('expected')

            async def ok():
                calls.append('ok')

            sched.register(CleanupJob('boom', 0, boom))
            sched.register(CleanupJob('ok', 0, ok))

            await sched.tick()
            self.assertEqual(calls, ['boom', 'ok'])

    async def test_disabled_does_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sched = self._scheduler(tmp, enabled=False)
            calls = []
            sched.register(CleanupJob('x', 0, lambda: calls.append('x')))
            await sched.run_startup()
            await sched.tick()
            self.assertEqual(calls, [])

    async def test_register_service_collects_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            sched = self._scheduler(tmp)

            class Svc:
                name = 'svc'

                def cleanup_jobs(self):
                    return [CleanupJob('svc-job', 0, lambda: None)]

            sched.register_service(Svc())
            self.assertIn('svc-job', [j.name for j in sched.jobs()])


if __name__ == '__main__':
    unittest.main(verbosity=2)
