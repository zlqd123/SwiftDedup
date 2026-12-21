# -*- coding: utf-8 -*-

"""平台网页监控面板基类：日志环/请求统计/内存统计/SSE/路由与页面骨架。"""

import asyncio
import json
import os
import re
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from aiohttp import web
from loguru import logger

from .. import templating as _tpl


def _norm_route(path: str) -> str:
    """把具体 id 的路径折叠成 route 模板（表格汇总用）。"""
    p = re.sub(r"/(\d{6,})", "/{id}", path or "")
    return p or "/"


class DashboardBase:
    """平台面板的公共骨架；子类实现日志分类/账号采集/平台统计字段。"""

    name = ""

    def __init__(self, config, storage, browser):
        self.config = config
        self.storage = storage
        self.browser = browser
        self.data_root = Path(config.data_root)
        self.prefix = f"/{getattr(config, 'name', self.name)}"
        self.started = time.time()
        self.logbuf: deque = deque(maxlen=800)
        self.events: deque = deque(maxlen=100)
        self.subs: list = []
        self.api_stats: Dict[str, Dict[str, Any]] = {}
        self.api_hist: deque = deque(maxlen=8000)
        self._mem_cache: tuple = (0.0, None)
        self._daily_date = datetime.now().strftime("%Y-%m-%d")
        self.today_new: Dict[str, int] = {}
        self.uid_total: Dict[str, int] = {}
        self.other_new: Dict[str, Dict] = {}
        self._wl_names_cache: tuple = (0.0, frozenset())
        self._attached = False
        self.default_level = "DEBUG"
        try:
            lc = self.config.logging
            self.default_level = str(
                lc.get("dashboard_level") or lc.get("console_level", "INFO")).upper()
        except Exception:
            pass

    # ---------- loguru sink ----------

    def attach_logger(self):
        if self._attached:
            return
        logger.add(self._log_sink, level="DEBUG")
        self._attached = True

    def _log_sink(self, message):
        try:
            rec = message.record
            t = rec["time"].strftime("%H:%M:%S")
            lv = rec["level"].name
            msg = rec["message"]
            mod = (rec.get("name") or "").split(".")
            name0 = mod[0] if mod else ""
            platform_key = getattr(self.config, "name", None) if name0 else None
            if not ((name0 in ("sdplat", "platform") and len(mod) > 1
                     and mod[1] == platform_key)
                    or (name0 == "monitor" and len(mod) > 1
                        and mod[1] in ("hub_browser", "maintenance"))):
                return
            if "/api/stats" in msg and msg.startswith("[API] "):
                return
            item = {"t": t, "lv": lv, "msg": msg}
            self.logbuf.append(item)
            self._classify(t, lv, msg)
            for q in tuple(self.subs):
                try:
                    q.put_nowait(item)
                except Exception:
                    pass
        except Exception:
            pass

    def _classify(self, t: str, lv: str, msg: str):
        """平台日志分类钩子（子类实现）。"""
        raise NotImplementedError

    def _daily_tick(self):
        today = datetime.now().strftime("%Y-%m-%d")
        if today != self._daily_date:
            self._daily_date = today
            self._reset_daily()
        return True

    def _reset_daily(self):
        self.today_new = {}

    # ---------- /api/ 请求计数（中间件回调） ----------

    def note_request(self, method: str, raw_path: str, fail: bool = False):
        try:
            self.api_hist.append((time.time(), raw_path, bool(fail)))
            key = f"{method} {_norm_route(raw_path)}"
            st = self.api_stats.setdefault(
                key, {"count": 0, "fail": 0, "last": None})
            st["count"] += 1
            st["last"] = time.time()
            mm = (re.match(rf"^/data{re.escape(self.prefix)}/user/(\d+)", raw_path or "")
                  or re.match(rf"^/(?:rss|atom){re.escape(self.prefix)}/(\d+)", raw_path or ""))
            if mm:
                self.uid_total[mm.group(1)] = self.uid_total.get(mm.group(1), 0) + 1
        except Exception:
            pass

    def note_fail(self, method: str, raw_path: str):
        try:
            key = f"{method} {_norm_route(raw_path)}"
            st = self.api_stats.setdefault(
                key, {"count": 0, "fail": 0, "last": None})
            st["fail"] += 1
        except Exception:
            pass

    # ---------- 数据面 ----------

    def _is_worker_process(self, name: str) -> bool:
        return name.startswith(("chrome", "chromium")) or name in ("node.exe", "msedge.exe")

    def _tree_memory(self):
        now = time.time()
        ts, cached = self._mem_cache
        if now - ts < 5 and cached:
            return cached
        info = None
        try:
            import psutil
            me = os.getpid()
            children = {}
            for p in psutil.process_iter(["pid", "ppid", "name"]):
                try:
                    children.setdefault(p.info["ppid"], []).append(p.info["pid"])
                except Exception:
                    pass
            stack = [me]
            seen = set()
            while stack:
                pid = stack.pop()
                if pid in seen:
                    continue
                seen.add(pid)
                stack.extend(children.get(pid, ()))
            procs = []
            for pid in sorted(seen):
                try:
                    pr = psutil.Process(pid)
                    nm = (pr.name() or "").lower()
                    if pid == me or self._is_worker_process(nm):
                        procs.append(pr)
                except Exception:
                    continue
            rss = sum(p.memory_info().rss for p in procs)
            priv = 0
            for p in procs:
                try:
                    priv += p.memory_full_info().uss
                except Exception:
                    priv += p.memory_info().rss
            info = {"ws": round(rss / 1048576), "priv": round(priv / 1048576),
                    "procs": len(procs)}
        except Exception:
            info = None
        self._mem_cache = (now, info)
        return info

    def _watchlist_map(self) -> Dict[str, str]:
        try:
            data = json.loads(
                (self.data_root / "watchlist.json").read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {}
            users = data.get("users") or []
            nick = data.get("nicknames") or {}
            return {str(u): str(nick.get(u, u)) for u in users}
        except Exception:
            pass
        return {}

    def _watch_names(self) -> frozenset:
        ts, names = self._wl_names_cache
        if time.time() - ts > 300 or not names:
            names = frozenset(self._watchlist_map().values())
            self._wl_names_cache = (time.time(), names)
        return names

    def _api_table(self) -> list:
        hour_ago = time.time() - 3600
        out = []
        for key, st in sorted(self.api_stats.items(),
                              key=lambda kv: -kv[1]["count"]):
            r1h = sum(1 for ts, path, _ in self.api_hist
                      if ts >= hour_ago and _norm_route(path) in key)
            out.append({
                "route": key, "count": st["count"], "fail": st["fail"],
                "last": st["last"], "req_1h": r1h,
            })
        return out[:12]

    # ---------- 子类钩子 ----------

    def _accounts(self) -> list:
        raise NotImplementedError

    def _system_stats(self) -> Dict[str, Any]:
        return {}

    def _extra_stats(self) -> Dict[str, Any]:
        return {}

    def _page_context(self) -> Dict[str, str]:
        raise NotImplementedError

    # ---------- 汇总 / 路由 ----------

    def stats(self) -> Dict[str, Any]:
        self._daily_tick()
        out = {
            "ts": time.time(),
            "uptime": round(time.time() - self.started),
            "date": self._daily_date,
            "page_level": self.default_level,
            "system": self._system_stats(),
            "accounts": self._accounts(),
            "api": self._api_table(),
            "events": list(self.events),
        }
        out.update(self._extra_stats())
        return out

    def register(self, app: web.Application, prefix: str = ""):
        app.router.add_get(prefix + "/", self.page)
        app.router.add_get(prefix + "/api/stats", self.stats_handler)
        app.router.add_get(prefix + "/stats", self.stats_handler)
        app.router.add_get(prefix + "/api/events/stream", self.events_stream)

    def page(self, request):
        html = _tpl.render("platform_dashboard.html", nav=_tpl.nav_html(),
                           **self._page_context())
        return web.Response(text=html, content_type="text/html", charset="utf-8")

    async def stats_handler(self, request):
        return web.json_response(self.stats(), dumps=lambda x: json.dumps(
            x, ensure_ascii=False, default=str))

    def shutdown(self):
        for q in list(self.subs):
            try:
                q.put_nowait(None)
            except Exception:
                pass
        self.subs.clear()

    async def events_stream(self, request):
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "Access-Control-Allow-Origin": "*"})
        try:
            await resp.prepare(request)
        except Exception:
            return resp
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.subs.append(q)
        try:
            backlog = list(self.logbuf)[-200:]
            chunk = "".join(
                f"data: {json.dumps(r, ensure_ascii=False)}\n\n" for r in backlog)
            if chunk:
                await resp.write(chunk.encode("utf-8", "replace"))
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
                    continue
                if item is None:
                    await resp.write_eof()
                    return resp
                await resp.write(f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                                 .encode("utf-8", "replace"))
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        except Exception:
            pass
        finally:
            try:
                self.subs.remove(q)
            except ValueError:
                pass
            try:
                await resp.write_eof()
            except Exception:
                pass
        return resp
