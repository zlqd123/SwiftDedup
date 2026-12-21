# -*- coding: utf-8 -*-

"""插件公共 SDK：与平台无关的基础设施。

只放：面板基类、关注名单/昵称存储、RSS/Atom 序列化、浏览器通用动作。
平台字段、缓存布局、登录/抓取流程仍由各平台插件实现。
"""

SDK_VERSION = 1
MIN_FRAMEWORK_VERSION = "1.0.0"

from .storage import FeedBuilder, WatchlistStore  # noqa: E402,F401
from .browser import BrowserUtilityMixin, save_qr_image  # noqa: E402,F401
from .dashboard import DashboardBase  # noqa: E402,F401
from .routes import register_feed_routes  # noqa: E402,F401

__all__ = [
    "SDK_VERSION",
    "MIN_FRAMEWORK_VERSION",
    "DashboardBase",
    "WatchlistStore",
    "FeedBuilder",
    "BrowserUtilityMixin",
    "save_qr_image",
    "register_feed_routes",
]
