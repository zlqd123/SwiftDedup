# -*- coding: utf-8 -*-

"""HTML 模板加载 — 框架内嵌页面统一放在 monitor/templates/。

页面是静态 HTML（占位符 __KEY__ 由各模块渲染时替换），首次读取后缓存；
模板目录只作为包数据分发，不参与导入。
"""

from pathlib import Path
from html import escape

TEMPLATES_DIR = Path(__file__).resolve().parent / 'templates'

_CACHE = {}


def load(name: str) -> str:
    """读取模板原文（带缓存）；name 形如 'console_portal.html'。"""
    if name not in _CACHE:
        _CACHE[name] = (TEMPLATES_DIR / name).read_text(encoding='utf-8')
    return _CACHE[name]


def nav_html() -> str:
    """所有页面共用的主导航 HTML（顺序固定，保证右侧按钮位置一致）。"""
    from .core.platform import names as _plat_names, display_name as _display_name
    links = [('门户', '/ui/'), ('登录扫码', '/ui/login/'), ('信源管理', '/ui/sd/'),
             ('信源面板', '/ui/events/')]
    links += [(f'{_display_name(n)}面板', f'/ui/{n}/') for n in _plat_names()]
    links += [('操作账号', '/ui/opener/'), ('配置', '/ui/config/')]
    items = ''.join(f'<a href="{href}">{escape(label)}</a>' for label, href in links)
    return f'<nav class="mainnav" aria-label="主导航">{items}</nav>'


def render(name: str, **values: str) -> str:
    """读取模板并替换 __KEY__ 占位符（参数 key 不区分大小写）。"""
    text = load(name)
    for key, value in values.items():
        text = text.replace(f'__{key.upper()}__', str(value))
    return text
