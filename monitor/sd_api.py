# -*- coding: utf-8 -*-

"""sd 端点 + 尾注 + 面板（端点总表见 README）

对外职责：
- /data/sd/...      聚合查询（先到为主）：sources / source/{sid} / posts / post / alias 反查
- /rss/sd/{sid} 等  信源订阅（canonical 单流），正文尾部拼接"来自{平台}"（D10）
- /api/sd/...       管理（mode / seed / release / source CRUD / 判重日志）
- /ui/sd/...        信源面板（管理聚合 id / 判重日志 / 手动放行 / 状态）

查询/订阅实现见 sd_query.py，管理 API 见 sd_admin.py。
"""

import asyncio
import json
from typing import Dict, List

from aiohttp import web
from loguru import logger

from . import templating as _tpl
from .core.platform import (names as _plat_names, has as _plat_has,
                            attr as _plat_attr, display_name as _plat_display)
from .dedup.engine import pad_sid
from .sd_admin import SDAdminMixin
from .sd_query import SDQueryMixin


class SDHub(SDQueryMixin, SDAdminMixin):
    """聚合层 HTTP 门面（注册到统一 app）"""

    def __init__(self, config, engine, registry):
        self.config = config
        self.engine = engine
        self.registry = registry
        self.ledger = engine.ledger
        self.services: Dict[str, object] = {}   # platform -> Service，main 注入
        self.seeder = None                      # Seeder，main 注入
        self.external_base_url = getattr(
            config, 'external_base_url',
            f"http://{config.api.get('host','127.0.0.1')}:{config.api.get('port','28801')}")
        self._sse_clients: List = []
        self.tail_note_on = bool((config.dedup or {}).get('tail_note', True))


    def register(self, app: web.Application):
        r = app.router
        # data —— 聚合查询（先到为主）
        r.add_get('/data/sd/sources', self.list_sources)
        r.add_get('/data/sd/source/{sid}', self.source_info)
        r.add_get('/data/sd/source/{sid}/posts', self.source_posts)
        r.add_get('/data/sd/post/{aid}', self.post_detail)
        r.add_get('/data/sd/alias/{platform}/{pid}', self.alias_lookup)
        r.add_get('/data/sd/alias/user/{platform}/{uid}', self.alias_user)
        # 订阅
        r.add_get('/rss/sd/{sid}', self.feed)
        r.add_get('/atom/sd/{sid}', self.feed)
        # api —— 管理
        r.add_get('/api/sd/status', self.api_status)
        r.add_post('/api/sd/seed', self.api_seed)
        r.add_get('/api/sd/log/dedup', self.api_log)
        r.add_post('/api/sd/release', self.api_release)
        r.add_post('/api/sd/source', self.api_source_create)
        r.add_patch('/api/sd/source/{sid}', self.api_source_patch)
        r.add_delete('/api/sd/source/{sid}/account/{platform}/{uid}', self.api_source_unlink)
        # 抓取名单（平台 watchlist）：面板增删账号
        r.add_get('/api/sd/watchlist', self.api_watchlist)
        r.add_post('/api/sd/watchlist', self.api_watchlist_add)
        r.add_delete('/api/sd/watchlist/{platform}/{uid}', self.api_watchlist_del)
        r.add_post('/api/sd/link', self.api_link)
        r.add_delete('/api/sd/source/{sid}', self.api_source_delete)
        # ui —— 面板
        r.add_get('/api/sd/nicknames', self.api_nicknames)
        r.add_post('/api/sd/nickname', self.api_nickname_save)
        r.add_get('/ui/sd/', self.dashboard_page)
        r.add_get('/ui/events/', self.events_page)
        r.add_get('/ui/sd/stats', self.dashboard_stats)
        r.add_get('/ui/sd/events', self.dashboard_events)
        # 按需二维码卡片：读登录流程落盘的 data/{platform}/qrcode.png（不常驻）
        r.add_get('/data/sd/qrcode/{platform}', self.qrcode_image)
        logger.debug("[sd] 聚合端点已注册（23 条）")


    def _render(self, template: str) -> str:
        """页面渲染时注入：平台引导(PLATFORMS)、共用导航、平台标签配色"""
        boot = json.dumps(
            [[n, _plat_display(n)] for n in _plat_names()], ensure_ascii=False)
        css = '\n'.join(_plat_attr(n, 'tag_css') or '' for n in _plat_names())
        return _tpl.render(template, plat_boot=boot, nav=_tpl.nav_html(), plat_css=css)


    async def dashboard_page(self, request):
        return web.Response(text=self._render('sd_dashboard.html'),
                            content_type='text/html', charset='utf-8')


    async def api_stats_body(self):
        state = self.ledger.seed_state()
        return {
            'engine': self.engine.status(),
            'seed': {'done': bool(state.get('done')), 'counts': state.get('counts') or {}},
            'unclaimed': self.registry.unclaimed(),
            'sources': [{'sid': s['sid'], 'sid3': pad_sid(s['sid']), 'name': s['name'],
                         'accounts': s['accounts'], 'dedup': s.get('dedup', True),
                         'counters': self.ledger.counter_status(s['sid'])}
                        for s in self.registry.all_sources()],
            'recent_log': self.ledger.read_log(30),
        }


    async def events_page(self, request):
        return web.Response(text=self._render('sd_events.html'),
                            content_type='text/html', charset='utf-8')


    async def dashboard_stats(self, request):
        try:
            self.registry.check_reload()
        except Exception:
            pass
        return web.json_response(await self.api_stats_body())


    async def dashboard_events(self, request):
        """SSE：增量推送判重日志行"""
        resp = web.StreamResponse(headers={'Content-Type': 'text/event-stream',
                                           'Cache-Control': 'no-cache'})
        await resp.prepare(request)
        self._sse_clients.append(resp)
        try:
            while not request.transport.is_closing():
                events = self.ledger.read_log(20)
                await resp.write(f"data: {_dump_json({'events': events})}\n\n".encode('utf-8'))
                await _sleep(3)
        except Exception:
            pass
        finally:
            if resp in self._sse_clients:
                self._sse_clients.remove(resp)
        return resp


    async def qrcode_image(self, request):
        """登录流程运行的实时落盘文件；只在面板点开时被拉取（spec §9.4）"""
        platform = request.match_info['platform']
        if not _plat_has(platform):
            return web.json_response({'error': 'unknown platform'}, status=404)
        path = self.config.data_root / platform / 'qrcode.png'
        if not path.exists():
            return web.Response(status=404, text='no pending qrcode (未在扫码流程中)')
        return web.Response(body=path.read_bytes(), content_type='image/png',
                            headers={'Cache-Control': 'no-store'})



# ---------- 杂项 ----------

def _dump_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


async def _sleep(sec: float):
    await asyncio.sleep(sec)
