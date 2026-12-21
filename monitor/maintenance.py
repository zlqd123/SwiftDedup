# -*- coding: utf-8 -*-

"""每日维护 — 随机时刻整浏览器重启（只重启浏览器进程，爬虫进程不动）

触发规则（2026-10-29 起，替代旧的固定窗口摇号）：
- 距离上次浏览器启动 ≥ min_uptime_hours（默认 4 小时）；
- 当前时间不在整点或半点前后 guard_minutes（默认 10 分钟）内；
- 全平台投票通过（各平台 prepare_restart() 均 True，无待处理新动态信号）；
- 满足后关闭浏览器，随机等 restart_delay_min~restart_delay_max 分钟再拉起
  （默认 2~5 分钟）；
- 各平台页随后由 ack_restart 重新登录恢复监控页。

config/config.yaml 的 maintenance.browser_restart 节（三项均可在网页 /ui/ 配置页热改）：
    enabled: true
    min_uptime_hours: 4      # 距上次启动的最短间隔（小时）
    guard_minutes: 10        # 整点/半点的保护半径（分钟）
    restart_delay_min: 2     # 关闭后随机等待下限（分钟）
    restart_delay_max: 5     # 关闭后随机等待上限（分钟）

旧的「固定窗口摇号 + restart_schedule.json」机制已移除。
"""

import asyncio
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Dict

from loguru import logger


class MaintenanceScheduler:
    """uptime 判定 + 避开整/半点 + 全平台投票 → 关浏览器 → 随机延迟后拉起

    三个关键参数（重启间隔小时数 / 整半点护栏分钟 / 关停后重启等待区间）
    都支持**网页热改**：每轮 tick 前重读 config/config.yaml，保存即生效，无需重启进程。
    """

    def __init__(self, config, backends: Dict[str, object], hub_browser):
        self.config = config
        self.backends = backends            # platform -> BrowserManager（各平台已适配版）
        self.hub = hub_browser              # HubBrowser：唯一持有 playwright/context
        self._load_params()
        # 维护进行中标志：关闭→等待→拉起期间 tick 不重复进入
        self._in_progress = False
        # 展示字段回写（面板照常可读）
        for b in self.backends.values():
            b._restart_enabled = self._enabled
            b._restart_today = None

    def _load_params(self):
        """从 config/config.yaml 读三个可热改参数（带默认值）"""
        br = (self.config.maintenance or {}).get('browser_restart', {}) or {}
        self._enabled = bool(br.get('enabled', False))
        self._min_uptime_hours = float(br.get('min_uptime_hours', 4))
        self._guard_minutes = int(br.get('guard_minutes', 10))
        self._delay_min = float(br.get('restart_delay_min', 2))
        self._delay_max = float(br.get('restart_delay_max', 5))
        # 区间反向时纠正，避免 uniform 抛错
        if self._delay_min > self._delay_max:
            self._delay_min, self._delay_max = self._delay_max, self._delay_min

    def _refresh(self):
        """热重载：网页保存配置后下一轮 tick 立即生效。

        只在「没有维护在执行」时重读，避免关停等待期间参数被改导致
        _do_start 用错值；同时避免每 20s 都真读盘的浪费——用文件 mtime 判断。
        """
        try:
            p = getattr(self.config, 'config_path', None)
            if p is None:
                return
            st = Path(p).stat()
            mtime = st.st_mtime
            if getattr(self, '_cfg_mtime', None) == mtime:
                return
            self._cfg_mtime = mtime
            self.config.reload()
            old = (self._min_uptime_hours, self._guard_minutes,
                   self._delay_min, self._delay_max, self._enabled)
            self._load_params()
            new = (self._min_uptime_hours, self._guard_minutes,
                   self._delay_min, self._delay_max, self._enabled)
            if old != new:
                logger.info(f"🗓 维护参数已热更新: uptime≥{self._min_uptime_hours:g}h, "
                            f"护栏±{self._guard_minutes}min, "
                            f"关停 {self._delay_min:g}~{self._delay_max:g}min")
                for b in self.backends.values():
                    b._restart_enabled = self._enabled
        except Exception as e:
            logger.debug(f"[维护] 参数热重载失败（沿用上次值）: {e}")

    # ---------- 到点判定 ----------

    def _near_round_time(self, now: datetime) -> bool:
        """当前是否落在整点/半点前后 guard 分钟内（秒级精度）"""
        m = now.minute + now.second / 60.0
        g = self._guard_minutes
        # 整点：23:55~00:05 视作贴近 00:00，所以 minute < g 或 minute >= 60-g
        if now.minute < g or now.minute >= 60 - g:
            return True
        # 半点：|minute - 30| <= g
        if abs(m - 30) <= g:
            return True
        return False

    def _uptime_ok(self) -> bool:
        """距浏览器上次启动是否已满 min_uptime_hours"""
        started = getattr(self.hub, "started_at", None)
        if not started:
            return True   # 拿不到启动时间不拦（保守放行；正常路径 hub.start 一定有）
        return (time.time() - started) / 3600 >= self._min_uptime_hours

    # ---------- 对外入口 ----------

    async def tick(self) -> bool:
        """主循环每 20s 调一次；满足条件且全平台安全时执行一次重启。

        返回 True 表示发生了重启。
        """
        # 网页改了配置 → 这里即时感知（维护执行中不重载，避免用到半途参数）
        if not self._in_progress:
            self._refresh()
        if not self._enabled or self._in_progress:
            return False
        if not self._uptime_ok():
            return False
        if self._near_round_time(datetime.now()):
            return False

        # 全平台投票：任一平台有未处理信号 → 顺延到下一轮 tick
        ready = {}
        for name, backend in self.backends.items():
            try:
                ok = await backend.prepare_restart()
            except Exception as e:
                logger.debug(f"[维护] {name} prepare_restart 异常: {e}")
                ok = False
            ready[name] = ok
        if not all(ready.values()):
            logger.debug("[维护] 平台未就绪，顺延: "
                         + ", ".join(f"{n}={'✓' if ok else '✗'}" for n, ok in ready.items()))
            return False

        self._in_progress = True
        delay_min = random.uniform(self._delay_min, self._delay_max)
        started = getattr(self.hub, "started_at", 0)
        uptime_h = (time.time() - started) / 3600 if started else -1
        logger.info(f"🔄 每日维护：浏览器已运行 {uptime_h:.1f}h 且避开整/半点，"
                    f"现在关闭，{delay_min:.1f} 分钟后重启")
        try:
            await self._do_stop()
            await asyncio.sleep(delay_min * 60)
            await self._do_start()
        except Exception as e:
            logger.error(f"🔄 维护重启执行失败: {e}")
        finally:
            self._in_progress = False
        return True

    async def _do_stop(self):
        if self.hub is None:
            logger.error("[维护] 找不到 HubBrowser，跳过关闭")
            return
        # 停机前逐平台 ack（复位页面级状态；恢复在 _do_start 的 ack_restart）
        for name, backend in self.backends.items():
            try:
                await backend.ack_restart()
            except Exception as e:
                logger.error(f"[维护] {name} 停机 ack 失败: {e}")
        await self.hub.stop()
        logger.info("🔄 浏览器已关闭（维护）")

    async def _do_start(self):
        if self.hub is None:
            return
        await self.hub.start()
        await self.hub._close_blank_pages()
        # 恢复各平台监控页（含重新登录；无人值守扫码失败由看门狗/扫描兜底）
        for name, backend in self.backends.items():
            try:
                await backend.ack_restart()
            except Exception as e:
                logger.error(f"[维护] {name} 重启后重登录失败: {e}")
        logger.info("🔄 浏览器重启完成（维护）")
