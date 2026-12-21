# -*- coding: utf-8 -*-

"""关注名单/昵称存储 + RSS/Atom 序列化。

WatchlistStore 是混合类：由 StorageManager 继承并调用 __init__(watchlist_file)，
保持原 storage.get_watchlist()/add_to_watchlist()/set_nickname() 等接口不变。
"""

import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Dict, Set
from xml.sax.saxutils import escape

logger = logging.getLogger(__name__)


class WatchlistStore:
    """watchlist.json 的加载/重载/保存与昵称读写（原两平台重复实现）。"""

    def __init__(self, watchlist_file):
        self.watchlist_file = Path(watchlist_file)
        self.watchlist_file.parent.mkdir(parents=True, exist_ok=True)
        self._watchlist_cache: Set[str] = set()
        self._nicknames: Dict[str, str] = {}
        self._watchlist_lock = asyncio.Lock()
        self._watchlist_mtime: float = 0
        self._watchlist_loaded_once = False

    async def _load_watchlist(self):
        if self.watchlist_file.exists():
            try:
                self._watchlist_mtime = self.watchlist_file.stat().st_mtime
                content = self.watchlist_file.read_text(encoding="utf-8").strip()
                if not content:
                    if self._watchlist_loaded_once:
                        logger.warning("关注列表文件为空，保留内存中的缓存不覆盖")
                        return
                    self._watchlist_cache = set()
                    self._nicknames = {}
                    return
                data = json.loads(content)
                users = data.get("users", [])
                self._watchlist_cache = set(users)
                self._nicknames = data.get("nicknames", {})
                self._watchlist_loaded_once = True
                logger.info("加载关注列表: %s 个用户", len(self._watchlist_cache))
            except json.JSONDecodeError as e:
                logger.warning("关注列表文件格式错误，保留内存缓存: %s", e)
                if not self._watchlist_loaded_once:
                    self._watchlist_cache = set()
                    self._nicknames = {}
        else:
            if not self._watchlist_loaded_once:
                self._watchlist_cache = set()
                self._nicknames = {}
                await self._save_watchlist()

    async def check_watchlist_reload(self):
        if not self.watchlist_file.exists():
            return
        try:
            current_mtime = self.watchlist_file.stat().st_mtime
            if current_mtime > self._watchlist_mtime:
                logger.info("检测到关注列表文件变更，重新加载...")
                await self._load_watchlist()
        except Exception as e:
            logger.warning("检查关注列表变更失败: %s", e)

    async def _save_watchlist(self):
        # 内存缓存为空时不覆盖文件（防止异常清空）
        if not self._watchlist_cache and self._watchlist_loaded_once:
            logger.warning("关注列表内存缓存为空，跳过写入以保护文件")
            return
        try:
            data = {
                "users": list(self._watchlist_cache),
                "nicknames": self._nicknames,
                "updated_at": datetime.now().isoformat(),
            }
            self.watchlist_file.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            self._watchlist_mtime = self.watchlist_file.stat().st_mtime
        except Exception as e:
            logger.error("保存关注列表失败: %s", e)

    def get_nickname(self, user_id: str) -> str:
        return self._nicknames.get(user_id, "")

    async def set_nickname(self, user_id: str, name: str):
        """持久化昵称（即使不在 watchlist 也缓存）；空名保持 no-op。"""
        if not name:
            return
        async with self._watchlist_lock:
            self._nicknames[user_id] = name
            await self._save_watchlist()
            await asyncio.sleep(0)

    async def save_nickname(self, user_id: str, name: str):
        await self.set_nickname(user_id, name)

    async def delete_nickname(self, user_id: str):
        async with self._watchlist_lock:
            if self._nicknames.pop(user_id, None) is not None:
                await self._save_watchlist()

    async def get_watchlist(self) -> Set[str]:
        async with self._watchlist_lock:
            return self._watchlist_cache.copy()

    async def add_to_watchlist(self, user_id: str) -> bool:
        async with self._watchlist_lock:
            if user_id in self._watchlist_cache:
                return False
            self._watchlist_cache.add(user_id)
            await self._save_watchlist()
            logger.info("添加到关注列表: %s", user_id)
            return True

    async def remove_from_watchlist(self, user_id: str) -> bool:
        async with self._watchlist_lock:
            if user_id not in self._watchlist_cache:
                return False
            self._watchlist_cache.remove(user_id)
            await self._save_watchlist()
            logger.info("从关注列表移除: %s", user_id)
            return True


class FeedBuilder:
    """RSS 2.0 / Atom 通用输出。

    调用方只负责把平台帖子转换为 item 字典：
      RSS:  title/link/guid/pub_date/html
      Atom: title/link/guid/published/updated/html/author
    时间字符串由调用方按原口径格式化，确保迁移前后逐字节一致。
    """

    def __init__(self, *, title: str, link: str, description: str = "",
                 generator: str = "", escape_fn=escape):
        self.title = title
        self.link = link
        self.description = description
        self.generator = generator
        self._esc = escape_fn

    def render_rss(self, items, *, guid_is_permalink: bool = True) -> str:
        esc = self._esc
        parts = []
        for it in items:
            title = esc(str(it.get("title") or ""))
            link = esc(str(it.get("link") or ""))
            guid = esc(str(it.get("guid") if it.get("guid") is not None else it.get("link") or ""))
            pub = str(it.get("pub_date") or "")
            html = str(it.get("html") or "").replace("]]>", "]]&gt;")
            perm = "true" if guid_is_permalink else "false"
            parts.append(
                "    <item>\n"
                f"      <title>{title}</title>\n"
                f"      <link>{link}</link>\n"
                f'      <guid isPermaLink="{perm}">{guid}</guid>\n'
                f"      <pubDate>{pub}</pubDate>\n"
                f"      <description><![CDATA[{html}]]></description>\n"
                "    </item>")
        generator = f"  <generator>{esc(self.generator)}</generator>\n" if self.generator else ""
        return ("<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
                "<rss version=\"2.0\">\n"
                "<channel>\n"
                f"  <title>{esc(self.title)}</title>\n"
                f"  <link>{esc(self.link)}</link>\n"
                f"  <description>{esc(self.description)}</description>\n"
                f"{generator}"
                f"{chr(10).join(parts)}\n"
                "</channel>\n"
                "</rss>")

    def render_atom(self, items, *, feed_id: str, updated: str,
                    self_link: str = "", alternate_link: str = "",
                    self_rel: str = "self", title_type: str = "text",
                    item_id: str = "link", entry_link_rel: str = "alternate",
                    include_author: bool = True, published_first: bool = True,
                    escape_html: bool = True, link_before_updated: bool = False) -> str:
        entries = []
        esc = self._esc
        for it in items:
            title = esc(str(it.get("title") or ""))
            link_raw = str(it.get("link") or "")
            link = esc(link_raw)
            published = str(it.get("published") or "")
            upd = str(it.get("updated") or published)
            html = str(it.get("html") or "")
            if escape_html:
                html = esc(html)
            if item_id == "link":
                ident = link_raw
            else:
                ident = str(it.get(item_id) or "")
            ident = esc(ident)
            link_attr = f'rel="{entry_link_rel}" ' if entry_link_rel else ""
            author = (f"    <author><name>{esc(str(it.get('author') or ''))}</name></author>\n"
                      if include_author else "")
            date_lines = (f"    <published>{published}</published>\n"
                          f"    <updated>{upd}</updated>\n"
                          if published_first else
                          f"    <updated>{upd}</updated>\n"
                          f"    <published>{published}</published>\n")
            entries.append(
                "  <entry>\n"
                f"    <title>{title}</title>\n"
                f"    <id>{ident}</id>\n"
                f'    <link {link_attr}href="{link}"/>\n'
                f"{date_lines}"
                f"{author}"
                f'    <content type="html">{html}</content>\n'
                "  </entry>")
        title_tag = (f'<title type="{title_type}">{esc(self.title)}</title>'
                     if title_type else f"<title>{esc(self.title)}</title>")
        head = ["<?xml version=\"1.0\" encoding=\"utf-8\"?>",
                "<feed xmlns=\"http://www.w3.org/2005/Atom\">",
                f"  {title_tag}",
                f"  <id>{esc(str(feed_id))}</id>"]
        updated_line = f"  <updated>{updated}</updated>"
        link_lines = []
        if self_link:
            rel = f' rel="{self_rel}"' if self_rel else ""
            link_lines.append(f'  <link{rel} href="{esc(str(self_link))}"/>')
        if alternate_link:
            link_lines.append(f'  <link rel="alternate" href="{esc(str(alternate_link))}"/>')
        if link_before_updated:
            head.extend(link_lines)
            head.append(updated_line)
        else:
            head.append(updated_line)
            head.extend(link_lines)
        if self.generator:
            head.append(f"  <generator>{esc(self.generator)}</generator>")
        return ("\n".join(head) + "\n"
                f"{chr(10).join(entries)}\n"
                "</feed>")
