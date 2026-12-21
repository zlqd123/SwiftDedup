# -*- coding: utf-8 -*-

"""网页控制台 — 门户 / 登录扫码 / 配置子页（Phase 2 收尾）

启动后自动打开浏览器到控制台；控制台是"一切操作的入口"：

    /ui/            门户（子页面超链接：登录 / 平台 / 信源 / 配置）
    /ui/login/      登录页：显示两平台二维码（网页直接扫码）+ 重新获取 + 状态
    /ui/config/     配置页：config/config.yaml 全部配置项（可编辑保存，重启生效）
    /ui/sd/         信源面板（判重/信源/抓取名单，见 sd_api.py）

登录流程要点（Phase 2 网页化）：
- 平台服务在登录失败时**保留路由**，控制台始终可用；
- 登录流程把二维码落到 data/<平台>/qrcode.png，控制台按需读取并轮询刷新；
- "重新获取二维码" = 关掉旧页面重跑登录流程（平台服务 retry_login）。
"""

import asyncio
import json
import shutil
import time
import webbrowser
from pathlib import Path
from typing import Dict

import yaml
from aiohttp import web
from loguru import logger

from . import templating as _tpl
from .core.platform import (names as _plat_names, has as _plat_has,
                            attr as _plat_attr, display_name as _plat_display)


class Console:
    """控制台（注册到统一 app）"""

    def __init__(self, config, engine=None, registry=None):
        self.config = config
        self.engine = engine
        self.registry = registry
        self.services: Dict[str, object] = {}   # platform -> Service（main 注入）
        self._hub_started = time.time()

    # ---------- 注册 ----------

    def _render(self, template: str, **extra) -> str:
        """页面渲染注入：顶栏平台项/门户卡片/登录页平台表/配置页平台标签"""
        nav = _tpl.nav_html()
        cards = ''.join(f' ["{_plat_display(n)}面板","/ui/{n}/","{_plat_display(n)}侧实时监控"],'
                        for n in _plat_names())
        ps = '[' + ','.join(f'["{n}","{_plat_display(n)}"]' for n in _plat_names()) + ']'
        labels = json.dumps({n: _plat_display(n) for n in _plat_names()},
                            ensure_ascii=False)
        return _tpl.render(template, nav=nav, plat_cards=cards, ps=ps,
                           plat_labels=labels, **extra)


    def register(self, app: web.Application):
        r = app.router
        r.add_get('/ui/', self.portal_page)
        r.add_get('/ui/login/', self.login_page)
        r.add_get('/ui/config/', self.config_page)
        r.add_get('/api/login/status', self.api_login_status)
        r.add_post('/api/login/{platform}', self.api_login_trigger)
        r.add_get('/data/login/qrcode/{platform}', self.qrcode_image)
        r.add_get('/ui/opener/', self.opener_page)
        r.add_get('/ui/opener/{platform}', self.manual_browser)
        r.add_get('/api/config', self.api_config_get)
        r.add_post('/api/config', self.api_config_save)
        logger.debug("[控制台] 门户/登录/配置端点已注册")

    # ---------- 门户 ----------

    async def portal_page(self, request):
        return web.Response(text=self._render('console_portal.html'),
                            content_type='text/html', charset='utf-8')

    # ---------- 登录 ----------

    async def login_page(self, request):
        return web.Response(text=self._render('console_login.html'),
                            content_type='text/html', charset='utf-8')

    def _platform_state(self, platform: str) -> dict:
        svc = self.services.get(platform)
        if svc is None:
            return {'platform': platform, 'state': 'disabled', 'message': '平台未启用',
                    'qr': False, 'qr_v': '', 'at': 0}
        try:
            st = svc.login_status()
        except Exception as e:
            st = {'platform': platform, 'state': 'error', 'message': str(e), 'qr': False}
        st.setdefault('platform', platform)
        st.setdefault('state', 'idle')
        st.setdefault('qr', False)
        st['qr_v'] = self._qr_version(platform)
        return st

    def _qr_version(self, platform: str) -> str:
        """二维码文件版本号（mtime）—— 前端据此判断是否需要换图，避免闪烁"""
        try:
            p = self.config.data_root / platform / 'qrcode.png'
            if p.exists():
                return str(int(p.stat().st_mtime))
        except Exception:
            pass
        return ''

    async def api_login_status(self, request):
        data = {p: self._platform_state(p) for p in _plat_names()}
        data['hub'] = {'started_at': self._hub_started}
        return web.json_response(data)

    async def api_login_trigger(self, request):
        platform = request.match_info['platform']
        if not _plat_has(platform):
            return web.json_response({'error': 'unknown platform'}, status=400)
        svc = self.services.get(platform)
        if svc is None:
            return web.json_response({'error': '平台未启用'}, status=400)
        try:
            started = await svc.retry_login()
        except Exception as e:
            return web.json_response({'error': str(e)}, status=500)
        return web.json_response({'started': bool(started),
                                  'state': self._platform_state(platform)})

    async def qrcode_image(self, request):
        """二维码图片（网页直接扫码）；{platform}_debug 取调试截图"""
        platform = request.match_info['platform']
        debug = platform.endswith('_debug')
        if debug:
            platform = platform[:-5]
        if not _plat_has(platform):
            return web.json_response({'error': 'unknown platform'}, status=404)
        name = 'qrcode_debug.png' if debug else 'qrcode.png'
        path = self.config.data_root / platform / name
        if not path.exists():
            return web.Response(status=404, text='not found')
        return web.Response(body=path.read_bytes(), content_type='image/png',
                            headers={'Cache-Control': 'no-store'})

    # ---------- 操作账号（复用 Cookie 的有头浏览器） ----------

    @staticmethod
    def _manual_url(platform: str) -> str:
        return _plat_attr(platform, 'manual_url') or ''

    def _manual_page(self, title: str, body: str):
        html = self._render('console_opener.html', title=title, body=body)
        return web.Response(text=html, content_type='text/html', charset='utf-8')

    async def opener_page(self, request):
        body = ''.join(
            '<a class="navbtn" href="/ui/opener/' + n + '">打开'
            + _plat_display(n) + '账号操作</a>' for n in _plat_names())
        return self._manual_page('选择平台', body)

    async def manual_browser(self, request):
        platform = str(request.match_info['platform']).lower()
        open_url = self._manual_url(platform)
        if open_url is None:
            return web.Response(status=404, text='unknown platform')
        svc = self.services.get(platform)
        hub = getattr(getattr(svc, 'bm', None), 'hub', None)
        if hub is None or getattr(hub, 'context', None) is None:
            return self._manual_page('暂无法打开',
                '主浏览器尚未就绪，同域 Cookie 不可读取——等登录流程完成后再来。')
        try:
            cookies = await hub.context.cookies([open_url])
        except Exception as e:
            return self._manual_page('读取 Cookie 失败', str(e))
        if not cookies:
            return self._manual_page('没有可复用的登录 Cookie',
                '请先在「登录扫码」完成该平台登录，再来操作账号。')
        asyncio.create_task(self._launch_manual(platform, open_url, cookies))
        return self._manual_page('浏览器启动中…',
            f'正在有头模式打开 {open_url}（复用 {len(cookies)} 个 Cookie）。'
            '窗口未弹出时查看主控制台日志。')

    async def _launch_manual(self, platform: str, open_url: str, cookies: list):
        pw = None
        browser = None
        try:
            prev = getattr(self, '_manual_refs', {}).pop(platform, None)
            if prev:
                try:
                    await prev[1].close(); await prev[0].stop()
                except Exception:
                    pass
            from playwright.async_api import async_playwright
            pw = await async_playwright().start()
            ch = self.config.browser.get('channel', 'chromium')
            if ch == 'chromium-headless-shell':
                ch = 'chromium'          # 有头必须完整内核
            browser = await pw.chromium.launch(channel=ch, headless=False)
            ctx = await browser.new_context(viewport={"width": 1280, "height": 900})
            await ctx.add_cookies(cookies)
            page = await ctx.new_page()
            if not hasattr(self, '_manual_refs'):
                self._manual_refs = {}
            # 先登记再导航：中途异常也能被下一次打开/停机清理（曾因 NameError 每次点击泄漏一套进程）
            self._manual_refs[platform] = (pw, browser)

            def _gone(*_):
                try:
                    self._manual_refs.pop(platform, None)
                except Exception:
                    pass
                # 用户关窗后驱动进程不会自退，必须显式 stop，否则泄漏 node driver
                try:
                    asyncio.get_event_loop().create_task(self._stop_pw(pw))
                except Exception:
                    pass
            browser.on('disconnected', _gone)
            await page.goto(open_url, wait_until='domcontentloaded')
            logger.info(f"[操作账号] 已打开 {platform} 有头浏览器: {open_url}")
        except Exception as e:
            logger.error(f"[操作账号] {platform} 启动失败: {e}")
            # 失败兜底收尾：不留孤儿 chromium/driver
            try:
                if browser is not None:
                    await browser.close()
            except Exception:
                pass
            try:
                if pw is not None:
                    await pw.stop()
            except Exception:
                pass
            getattr(self, '_manual_refs', {}).pop(platform, None)

    @staticmethod
    async def _stop_pw(pw):
        try:
            await pw.stop()
        except Exception:
            pass


    # ---------- 配置页 ----------

    async def config_page(self, request):
        return web.Response(text=self._render('console_config.html'),
                            content_type='text/html', charset='utf-8')

    def _config_path(self) -> Path:
        return Path(getattr(self.config, 'config_path', 'config/config.yaml'))

    async def api_config_get(self, request):
        path = self._config_path()
        try:
            data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
        except Exception as e:
            return web.json_response({'error': f'读取配置失败: {e}'}, status=500)
        return web.json_response({'config': data, 'path': str(path),
                                  'hint': '多数项需重启进程生效；另有少数项可热改'})

    async def api_config_save(self, request):
        """保存配置：整体树按 JSON 覆盖写入（先备份 .bak）"""
        body = await request.json()
        new_cfg = body.get('config')
        if not isinstance(new_cfg, dict):
            return web.json_response({'error': 'config must be an object'}, status=400)
        path = self._config_path()
        try:
            current = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
        except Exception as e:
            return web.json_response({'error': f'读取现有配置失败: {e}'}, status=500)
        merged = _deep_merge(current, new_cfg)
        try:
            if path.exists():
                shutil.copy2(path, path.with_suffix(path.suffix + '.bak'))
            path.write_text(yaml.safe_dump(merged, allow_unicode=True, sort_keys=False),
                            encoding='utf-8')
        except Exception as e:
            return web.json_response({'error': f'写入失败: {e}'}, status=500)
        logger.info(f"[控制台] 配置已保存: {path}（备份 {path.name}.bak）")
        return web.json_response({'saved': True, 'path': str(path),
                                  'backup': str(path.with_suffix(path.suffix + '.bak'))})

    # ---------- 启动后提示访问地址 ----------

    def open_browser(self):
        """启动后**不自动开浏览器**，只把控制台地址打出来（避免抢焦点/被浏览器拦）"""
        if not bool(self.config.api.get('open_browser', False)):
            host = self.config.api.get('host', '127.0.0.1')
            port = self.config.api.get('port', 28801)
            if host in ('0.0.0.0', '::'):
                host = '127.0.0.1'
            url = f"http://{host}:{port}/ui/"
            logger.info("=" * 56)
            logger.info(f"  控制台已就绪，请在浏览器打开： {url}")
            logger.info(f"  登录扫码： {url}login/    配置： {url}config/")
            logger.info("=" * 56)
            return
        host = self.config.api.get('host', '127.0.0.1')
        port = self.config.api.get('port', 28801)
        if host in ('0.0.0.0', '::'):
            host = '127.0.0.1'
        url = f"http://{host}:{port}/ui/"
        try:
            webbrowser.open(url)
            logger.info(f"[控制台] 已打开浏览器: {url}")
        except Exception as e:
            logger.warning(f"[控制台] 自动打开浏览器失败（请手动访问 {url}）: {e}")


def _deep_merge(base: dict, patch: dict) -> dict:
    """字典深合并（列表整体替换）"""
    out = dict(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


