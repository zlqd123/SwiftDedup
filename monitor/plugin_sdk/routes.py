# -*- coding: utf-8 -*-

"""公共路由骨架：平台只提供自己的 handler，路径形态由框架统一。"""

from aiohttp import web


def register_feed_routes(app: web.Application, prefix: str,
                         rss_handler, atom_handler) -> None:
    """注册 /rss{prefix}/{id} 与 /atom{prefix}/{id}。"""
    app.router.add_get(f'/rss{prefix}/{{id}}', rss_handler)
    app.router.add_get(f'/atom{prefix}/{{id}}', atom_handler)
