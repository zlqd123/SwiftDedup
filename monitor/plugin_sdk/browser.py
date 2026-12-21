# -*- coding: utf-8 -*-

"""浏览器层公共基础设施：媒体阻断 + 登录页导航退避重试。"""

import asyncio
from pathlib import Path

from loguru import logger


class BrowserUtilityMixin:
    MEDIA_BLOCK_EXTS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif',
                        '.mp4', '.webm', '.m3u8', '.mov', '.woff', '.woff2',
                        '.ttf', '.otf', '.eot')

    NAV_TRIES = 8
    NAV_DELAY = 30
    NAV_DELAY_MAX = 120

    async def _media_route(self, route):
        """按登录期开关阻断图片/视频/字体请求。"""
        try:
            if not self._block_media:
                await route.continue_()
                return
            req = route.request
            rtype = req.resource_type or ""
            if rtype in ("image", "media", "font"):
                await route.abort()
                return
            path = req.url.lower().split('?')[0].split('#')[0]
            if any(path.endswith(ext) for ext in self.MEDIA_BLOCK_EXTS):
                await route.abort()
                return
            await route.continue_()
        except Exception:
            # 路由对象失效（页面刷新等）时忽略即可，playwright 会自动清理
            pass

    async def _goto_with_retry(self, page, url: str, **kwargs):
        """page.goto 的退避重试：只重试导航本身，不碰扫码流程。"""
        for attempt in range(1, self.NAV_TRIES + 1):
            try:
                return await page.goto(url, **kwargs)
            except Exception as e:
                if attempt >= self.NAV_TRIES:
                    raise
                delay = min(self.NAV_DELAY * 2 ** (attempt - 1), self.NAV_DELAY_MAX)
                msg = str(e)
                reason = msg.splitlines()[0] if msg else type(e).__name__
                logger.warning(f"登录页导航失败 [{attempt}/{self.NAV_TRIES}]，"
                               f"{delay}s 后重试: {reason}")
                await asyncio.sleep(delay)


async def save_qr_image(qr_element, host_page, path: Path) -> Path:
    """把登录二维码保存到磁盘：优先 data:URI，其次元素截图，最后整页截图。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    src = await qr_element.get_attribute("src") or ""
    if src.startswith("data:image"):
        import base64
        try:
            path.write_bytes(base64.b64decode(src.split(",", 1)[1]))
            return path
        except Exception:
            pass
    try:
        await qr_element.screenshot(path=str(path))
    except Exception:
        await host_page.screenshot(path=str(path))
    return path
