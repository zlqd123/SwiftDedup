#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""SwiftDedup — 多平台动态聚合监控（入口）

架构：
    HubBrowser      一个 Playwright + 一个持久化 context（全平台共用登录 profile）
    各平台 Service  每平台一个监控页（由 platform/ 插件提供），转换成标准 Post
    HubAPIServer    一个 HTTP 端口承载全部平台路由（/{platform}/api/...、/{platform}/rss/{id}）
    Maintenance     每日维护重启（uptime 判定 + 避开整/半点 + 全平台投票）
    config/sources.yaml 信源映射（Phase 2：跨平台竞速去重，先落位不生效）

每个平台可在 config/config.yaml 的 platforms.<name>.enabled 单独开关；平台代码
不认识其它平台，互不影响。

崩溃可观测：
    hub.log 只记录 loguru 业务日志；进程级死亡（未捕获异常 / C 层 abort /
    被系统强杀）不会经过 loguru。因此入口处注册：
    - sys.excepthook        未捕获异常 → data/logs/crash.log（含完整 traceback）
    - threading.excepthook  子线程未捕获异常 → 同上（aiohttp/playwright 常驻线程）
    - faulthandler          段错误/abort 等硬崩溃 → 同文件（原生栈 dump）
    控制台输出完全不受影响，bat 保持原样（彩色实时日志）。
"""

import asyncio
import os
import signal
import sys
import time
from pathlib import Path
from typing import Dict, Optional

sys.path.insert(0, str(Path(__file__).parent))

from loguru import logger

from monitor.cleanup import CleanupScheduler
from monitor.hub_config import HubConfig, PlatformConfig, resolve_sources_path
from monitor.hub_browser import HubBrowser
from monitor.hub_api import HubAPIServer
from monitor.process_guard import (install_console_close_handler,
                                   install_crash_hooks, setup_logging,
                                   wait_port_free)

# 收尾总闸：端口在第一秒就释放了，剩下的清理再慢也不影响新实例启动
STOP_TIMEOUT = 12
from monitor.maintenance import MaintenanceScheduler

class SwiftDedupApp:
    """监控系统主类 — 编排 HubBrowser / 平台服务 / 统一 API / 维护调度"""

    def __init__(self, config_path: Optional[str] = None):
        self.config = HubConfig(config_path)
        self.hub_browser: Optional[HubBrowser] = None
        self.api: Optional[HubAPIServer] = None
        self.scheduler: Optional[MaintenanceScheduler] = None
        self.cleanup: Optional[CleanupScheduler] = None
        self.services: Dict[str, object] = {}
        # Phase 2 — 信源判重
        self.registry = None
        self.ledger = None
        self.engine = None
        self.sdhub = None
        self.console = None
        self.ready: Dict[str, object] = {}
        self._seed_task = None
        self.is_running = False
        self._stopping = False
        api_cfg = (self.config.api or {})
        self.api_host = api_cfg.get('host', '127.0.0.1')
        self.api_port = int(api_cfg.get('port', 28801))
        self._console_handler = None      # 必须持有引用，否则 ctypes 回调会被 GC

    # ========== 端口预检（方案 A）==========
    # 旧实例「关窗口」后进程要 8~10s 才消失，这段时间 bind 必崩（WinError 10048）。
    # 与其让浏览器白启动一遍再崩，不如在一切开始之前就盯着端口。




    # ========== 关窗口快速退出 ==========
    # Ctrl+C 走 Python 的 SIGINT（优雅收尾）；「关窗口」是 CTRL_CLOSE_EVENT，
    # Python 的 handler 不管它，Windows 只给 5s 然后强杀，期间进程半死不活还占着端口。
    # 这里抢先接管：立刻落账 + TerminateProcess，进程秒退、端口秒放。



    # ========== 日志 ==========
    # 平台代码统一走 loguru；Phase 1 共用一个 hub 日志文件
    # （后续可用 logger.bind(platform=...) 按平台拆分日志）


    # ========== 信号 ==========
    # 规则与两个前身一致：第一次 Ctrl+C 走限时优雅收尾，第二次强制退出

    def _signal_handler(self, signum, frame):
        logger.info(f"收到信号 {signum}，准备退出...")
        if self._stopping:
            # 第二次 Ctrl+C：优雅退出大概率卡在 aiohttp SSE 收尾或 Windows
            # 驱动收尾，直接强制退出（信号处理里不能 await，只能 os._exit）
            logger.warning("收到第二次退出信号，强制退出")
            os._exit(130)
        self._stopping = True
        self.is_running = False

    # ========== 生命周期 ==========

    def _make_service(self, name: str, platform_config):
        from monitor.core.platform import get as _plat_get
        plugin = _plat_get(name)
        if plugin is None:
            raise ValueError(f"平台 {name} 无插件：请把平台代码仓库放入 platform/ 后重启")
        return plugin.create_service(platform_config, self.hub_browser)

    async def start(self):
        setup_logging(self.config)
        self.is_running = True

        # 0. 端口预检 + 关窗口快速退出（放在浏览器启动之前：冲突时 0 成本失败）
        install_console_close_handler(self)
        await wait_port_free(self.api_host, self.api_port)

        # 0.1 统一清理调度：启动期任务必须先跑（判重指纹裁剪要在账本加载之前）
        self.cleanup = CleanupScheduler(self.config)
        await self.cleanup.run_startup()

        # 0.5 平台插件目录自动检测：存在 platform/ 即注册其中的平台
        from monitor.core.platform import load_plugins, names as plat_names
        load_plugins(Path(__file__).parent / 'platform')
        logger.info(f"[平台] 插件目录检索完成：注册 {len(plat_names())} 个")

        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

        enabled = [n for n, s in (self.config.platforms or {}).items()
                   if (s or {}).get('enabled', False)]
        logger.info("=" * 60)
        logger.info(f"SwiftDedup 启动 ({'有头' if self.config.development else '无头'}模式) "
                    f"启用平台: {', '.join(enabled) if enabled else '（无）'}")
        logger.info("=" * 60)

        try:
            # 1. 共享浏览器（一个 playwright + 一个登录 profile）；无平台启用时跳过
            if enabled:
                self.hub_browser = HubBrowser(self.config)
                await self.hub_browser.start()
            else:
                logger.warning("未启用任何平台插件：仅启动控制台与判重层"
                               "（把平台插件仓库放入 platform/ 后重启即可接入）")

            # 启动过程中按了 Ctrl+C：别再往后走了（否则要等登录/扫码才收尾）
            if not self.is_running:
                logger.info("收到退出信号，跳过后续启动步骤")
                return

            # 2. Phase 2 — 判重引擎（服务前建好，落盘回调即可用）
            dd = self.config.dedup
            if bool(dd.get('enabled', True)):
                dedup_dir = dd.get('data_dir') or str(self.config.data_root / 'dedup')
                from monitor.dedup.registry import SourceRegistry
                from monitor.dedup.ledger import Ledger
                from monitor.dedup.engine import DedupEngine
                from monitor.dedup.seeder import Seeder
                from monitor.sd_api import SDHub
                sources_path = resolve_sources_path(self.config,
                                                    dd.get('sources_file'))
                self.registry = SourceRegistry(str(sources_path), dedup_dir)
                self.ledger = Ledger(dedup_dir)
                self.engine = DedupEngine(self.config, self.registry, self.ledger)
                self.sdhub = SDHub(self.config, self.engine, self.registry)
                self.sdhub.seeder = Seeder(self.engine, dd.get('seeds') or [])
                logger.debug(f"[判重] 引擎就绪 (信源 {len(self.registry.all_sources())}, "
                            f"日志 data/dedup/)")

            # 3. 平台"准备"阶段（不登录）：建存储/浏览器/API 对象
            #    → 路由可注册 → 控制台立刻可用（用户可在网页扫码）
            for name in enabled:
                platform_config = PlatformConfig(name, self.config)
                try:
                    svc = self._make_service(name, platform_config)
                    if self.engine:
                        svc.engine = self.engine
                    svc.on_login_ok = lambda p=name: self._platform_ready(p)
                    await svc.prepare()
                    self.services[name] = svc
                except Exception as e:
                    logger.error(f"平台 {name} 准备异常: {e}")

            # 4. 统一 API + 控制台（一个端口承载所有平台的路由与面板）
            self.api = HubAPIServer(self.config)
            for svc in self.services.values():
                self.api.add_service(svc)
            if self.sdhub:
                self.sdhub.services = self.services
                self.api._sd_engine = self.engine
                self.api.add_registrar(self.sdhub.register)
            from monitor.console import Console
            self.console = Console(self.config, self.engine, self.registry)
            self.console.services = self.services
            self.api.add_registrar(self.console.register)
            await self.api.start()
            # 平台清理任务登记（实现留在插件，调度统一在 monitor/cleanup.py）
            for svc in self.services.values():
                self.cleanup.register_service(svc)
            self.console.open_browser()      # 启动后自动打开控制台

            # 5. 平台"登录"阶段（此时控制台已上线，可网页扫码/重试）
            #    并行登录：两个平台的二维码同时出现，互不等待
            async def _start_one(name, svc):
                if not self.is_running:      # 已按 Ctrl+C，不再逐个登录
                    return False
                try:
                    ok = await svc.start()
                except Exception as e:
                    logger.error(f"平台 {name} 启动异常: {e}")
                    ok = False
                if ok:
                    logger.info(f"✅ 平台 {name} 就绪")
                else:
                    logger.warning(f"⚠️ 平台 {name} 未就绪（未登录），"
                                   f"控制台 /ui/login/ 可扫码重试")
                return ok

            if self.services:
                await asyncio.gather(*[_start_one(n, s)
                                       for n, s in list(self.services.items())])
            self.ready = {n: s for n, s in self.services.items()
                          if (s.login_state or {}).get('state') == 'logged_in'}
            if not self.ready:
                logger.warning("⚠️ 暂无平台登录成功，进程保持运行以便网页扫码登录")

            # 5.5 历史播种（仅学习；幂等；后台跑以免阻塞首批监控）
            if self.sdhub and self.sdhub.seeder:
                self._seed_task = asyncio.create_task(self._run_seed())

            # 6. 维护调度（uptime 判定 + 避开整/半点 + 全平台投票）
            backends = {name: svc.bm for name, svc in self.services.items()
                        if svc.bm is not None}
            self.scheduler = MaintenanceScheduler(self.config, backends, self.hub_browser)
            if self.scheduler._enabled:
                logger.info(f"🗓 每日维护重启已启用 "
                            f"(uptime≥{self.scheduler._min_uptime_hours:g}h, "
                            f"避开整/半点±{self.scheduler._guard_minutes}min, "
                            f"关停后随机 {self.scheduler._delay_min:g}~{self.scheduler._delay_max:g}min 重启)")

            # 7. 主循环：1 秒粒度（Ctrl+C 后 1s 内进入收尾，不再等 20s）；
            #    维持 20s 一次维护 tick，并周期落盘账本 / 冲未关联批量日志
            logger.info("系统运行中... 按 Ctrl+C 停止")
            last_maint = 0.0
            while self.is_running:
                try:
                    now = time.monotonic()
                    if now - last_maint >= 20:
                        last_maint = now
                        if self.scheduler:
                            await self.scheduler.tick()
                    if self.cleanup:
                        await self.cleanup.tick()
                    if self.ledger:
                        self.ledger.flush()
                    if self.engine:
                        self.engine.flush_unclaimed_if_stale()
                except Exception as e:
                    logger.error(f"主循环维护任务异常: {e}")
                await asyncio.sleep(1)
        except Exception as e:
            logger.exception(f"运行异常: {e}")
        finally:
            # 总闸：端口在 stop() 的第一秒就释放了，剩下的清理即使卡住，
            # 也不该拖住「关掉再重开」——超时就硬退，新实例进去照常 bind。
            try:
                await asyncio.wait_for(self.stop(), timeout=STOP_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning(f"收尾超过 {STOP_TIMEOUT}s，强制退出（端口已释放，可直接重启）")
                os._exit(0)
            except Exception as e:
                logger.warning(f"收尾异常（不影响重启）: {e}")

    def _platform_ready(self, name: str):
        """平台在控制台扫码登录成功后回调：登记到维护调度并刷新状态"""
        svc = self.services.get(name)
        if svc is None:
            return
        self.ready[name] = svc
        if self.scheduler and svc.bm is not None:
            self.scheduler.backends[name] = svc.bm
        logger.info(f"✅ 平台 {name} 已就绪（控制台扫码登录）")

    async def _run_seed(self):
        """后台播种（spec §3）：仅学习旧缓存，幂等"""
        try:
            await self.sdhub.seeder.run()
        except Exception as e:
            logger.exception(f"[播种] 异常(不影响主流程): {e}")

    async def stop(self):
        """停止监控系统：**先把端口交出去**，再慢慢收尾（每段限时）"""
        logger.info("正在停止... (再按一次 Ctrl+C 可强制退出)")

        # 0. 第一件事：关监听。后面无论多慢，新实例都能立刻 bind
        if self.api:
            try:
                await asyncio.wait_for(self.api.stop_listener(), timeout=3)
            except Exception as e:
                logger.debug(f"释放监听端口失败: {e}")

        # 1. 账本先落盘（后面就算被强杀也不丢账）
        if self.ledger:
            try:
                self.ledger.flush(force=True)   # 节流写盘的兜底：退出前强制落账
            except Exception as e:
                logger.warning(f"账本落盘失败: {e}")

        if self._seed_task:
            self._seed_task.cancel()

        # 2. 各平台并行收尾（原来串行，两个平台最坏要 26s）
        async def _stop_one(name, svc):
            try:
                await asyncio.wait_for(svc.stop(), timeout=8)
            except Exception as e:
                logger.warning(f"平台 {name} 收尾超时/异常: {e}")

        if self.services:
            await asyncio.gather(*[_stop_one(n, s) for n, s in list(self.services.items())])

        # 3. HTTP 收尾（监听已关，这里只清残留连接）
        if self.api:
            try:
                await asyncio.wait_for(self.api.stop(), timeout=6)
            except Exception as e:
                logger.warning(f"API 收尾超时/异常: {e}")
        if self.hub_browser:
            try:
                await asyncio.wait_for(self.hub_browser.stop(), timeout=15)
            except Exception as e:
                logger.warning(f"浏览器收尾超时/异常: {e}")
        logger.info("SwiftDedup 已停止")


async def main():
    # 所有相对路径（./data/...、config/...）统一锚定到项目根：
    # 无论从哪个目录启动，都落到同一套数据目录
    os.chdir(Path(__file__).resolve().parent)
    app = SwiftDedupApp()
    # 崩溃钩子要在一切业务之前装好：晚了就抓不到启动阶段的死亡
    install_crash_hooks(app.config.data_root)
    await app.start()


if __name__ == "__main__":
    asyncio.run(main())
