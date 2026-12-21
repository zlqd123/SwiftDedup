# -*- coding: utf-8 -*-

"""统一清理调度 — 所有定时清理集中在这里

两类清理：

1. 启动期（进程/浏览器启动时，一次性）：
   - 判重指纹库按天裁剪 + 轮转日志（在 Ledger 加载之前跑，避免删了内存里还在用的记录）
   - 浏览器 profile 的可丢弃缓存（在浏览器启动之前跑；由 HubBrowser.start 调用
     prune_browser_cache，因为它才知道最终的 user_data_dir）
2. 运行期（主循环 tick，按各自间隔）：
   - 平台缓存过期清理（插件在 Service.cleanup_jobs() 里登记）
   - 微博响应归档等

平台相关的清理实现仍留在各插件，框架只负责到点触发、失败隔离与日志；
所有调度与框架级清理逻辑都在本文件，插件只需提供 CleanupJob。

配置（config.yaml）：
    maintenance:
      cleanup:
        enabled: true
        browser_cache_days: 30   # 浏览器可丢弃缓存保留天数（0=不清）
        dedup_fpr_days: 365      # 判重指纹保留天数（0=不裁）
        dedup_log_days: 30       # 轮转日志 dedup_log.jsonl.1 保留天数
"""

import functools
import inspect
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List

from loguru import logger

# 可丢弃的 Chromium 缓存目录（相对 user_data_dir）；登录态目录绝不在此列
_BROWSER_CACHE_DIRS = (
    'Default/Cache',
    'Default/Code Cache',
    'Default/GPUCache',
    'Default/DawnGraphiteCache',
    'Default/DawnWebGPUCache',
    'Default/Shared Dictionary/cache',
    'ShaderCache',
    'GrShaderCache',
    'GraphiteDawnCache',
)


def prune_browser_cache(profile_dir, days: float = 30) -> int:
    """删除浏览器 profile 里超过保留期的可丢弃缓存，返回释放的字节数。

    只碰 _BROWSER_CACHE_DIRS 白名单内的文件（Cookies / Local Storage /
    IndexedDB / Login Data 等登录态目录永远不动）。必须在浏览器未运行时调用。
    """
    if days <= 0:
        return 0
    profile = Path(profile_dir)
    if not profile.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    freed = 0
    for rel in _BROWSER_CACHE_DIRS:
        d = profile / rel
        if not d.is_dir():
            continue
        for f in d.rglob('*'):
            if not f.is_file():
                continue
            try:
                st = f.stat()
                if st.st_mtime >= cutoff:
                    continue
                f.unlink()
                freed += st.st_size
            except OSError:
                continue
        # 删除空目录（自底向上）
        for sub in sorted((p for p in d.rglob('*') if p.is_dir()),
                          key=lambda p: len(p.parts), reverse=True):
            try:
                sub.rmdir()
            except OSError:
                pass
    if freed:
        logger.info(f"🧹 浏览器缓存清理: 释放 {freed / 1048576:.1f} MB（保留 {days:g} 天）")
    return freed


def prune_dedup_ledger(dedup_dir, fpr_days: float = 365, log_days: float = 30) -> int:
    """裁剪判重指纹库并按保留期删除轮转日志，返回删除的指纹条数。

    必须在 Ledger 加载之前调用（删的是磁盘文件，内存索引随后从文件重建）。
    只删 fpr/ 下超过保留期的行；alias.json 是订阅流与聚合号的历史，永久保留。
    """
    root = Path(dedup_dir)
    removed = 0
    if fpr_days > 0:
        cutoff = time.time() - fpr_days * 86400
        for f in sorted((root / 'fpr').glob('*.jsonl')):
            keep: List[str] = []
            try:
                lines = f.read_text(encoding='utf-8').splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    keep.append(line)      # 解析不了的保留，绝不误删
                    continue
                if float(rec.get('t') or 0) >= cutoff:
                    keep.append(line)
                else:
                    removed += 1
            try:
                f.write_text('\n'.join(keep) + ('\n' if keep else ''),
                             encoding='utf-8')
            except OSError as e:
                logger.warning(f"指纹裁剪写回失败 {f.name}: {e}")
    if log_days > 0:
        rotated = root / 'dedup_log.jsonl.1'
        try:
            if rotated.exists() and rotated.stat().st_mtime < time.time() - log_days * 86400:
                rotated.unlink()
        except OSError:
            pass
    if removed:
        logger.info(f"🧹 判重指纹裁剪: 删除 {removed} 条（保留 {fpr_days:g} 天）")
    return removed


@dataclass
class CleanupJob:
    """一条定时清理任务：interval 秒到期后执行 runner（同步/异步均可）"""

    name: str
    interval: float
    runner: Callable[[], Any]
    enabled: bool = True
    run_on_startup: bool = False
    repeat: bool = True          # False = 只在启动期跑一次
    last_run: float = field(default=0.0)


class CleanupScheduler:
    """清理任务统一调度：启动期一次性任务 + 主循环内的周期任务。

    - 任务之间互相隔离：一个失败只记日志，不影响其它任务与主流程；
    - 平台任务由 Service.cleanup_jobs() 提供（插件实现留在插件里）。
    """

    def __init__(self, config):
        cleanup_cfg = ((getattr(config, 'maintenance', None) or {})
                       .get('cleanup') or {})
        self.config = config
        self.settings: Dict[str, Any] = dict(cleanup_cfg)
        self.enabled = bool(cleanup_cfg.get('enabled', True))
        self._jobs: Dict[str, CleanupJob] = {}
        # 框架级启动任务：判重指纹裁剪（在 Ledger 加载之前跑一次）
        data_root = Path(getattr(config, 'data_root', './data'))
        self.register(CleanupJob(
            name='dedup-ledger',
            interval=86400,
            run_on_startup=True,
            repeat=False,       # 只在启动期（Ledger 加载前）跑，运行期不动账本文件
            runner=functools.partial(
                prune_dedup_ledger,
                data_root / 'dedup',
                float(cleanup_cfg.get('dedup_fpr_days', 365)),
                float(cleanup_cfg.get('dedup_log_days', 30))),
        ))

    # ---------- 注册 ----------

    def register(self, job: CleanupJob) -> None:
        self._jobs[job.name] = job

    def register_service(self, service) -> None:
        """收集插件提供的清理任务（Service.cleanup_jobs() -> [CleanupJob]）"""
        fn = getattr(service, 'cleanup_jobs', None)
        if not callable(fn):
            return
        try:
            jobs = fn() or []
        except Exception as e:
            logger.warning(f"[清理] 收集 {getattr(service, 'name', '?')} 任务失败: {e}")
            return
        for job in jobs:
            self.register(job)

    def jobs(self) -> List[CleanupJob]:
        return list(self._jobs.values())

    # ---------- 执行 ----------

    async def _run(self, job: CleanupJob) -> None:
        job.last_run = time.time()
        try:
            result = job.runner()
            if inspect.isawaitable(result):
                await result
        except Exception as e:
            logger.warning(f"[清理] {job.name} 执行失败（跳过本轮）: {e}")

    async def run_startup(self) -> None:
        if not self.enabled:
            return
        for job in self.jobs():
            if job.enabled and job.run_on_startup:
                await self._run(job)

    async def tick(self) -> None:
        if not self.enabled:
            return
        now = time.time()
        for job in self.jobs():
            if job.enabled and job.repeat and now - job.last_run >= job.interval:
                await self._run(job)
