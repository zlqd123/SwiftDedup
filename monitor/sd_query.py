# -*- coding: utf-8 -*-

"""SD 聚合查询 / 订阅流（SDHub 的查询侧 mixin）。"""

import asyncio
import html as _html
import re
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from aiohttp import web
from loguru import logger

from .core.platform import attr as _plat_attr, display_name as _plat_display
from .dedup.engine import pad_sid
from .plugin_sdk.storage import FeedBuilder

def _img_urls(platform, post, base) -> List[str]:
    """管理页图片地址：构造在平台插件的 image_urls hook"""
    fn = _plat_attr(platform, 'image_urls')
    if fn is None:
        return [str(x) for x in (post or {}).get('images') or []]
    try:
        return list(fn(post or {}, base))
    except Exception as e:
        logger.warning(f'[sd] 图片地址构造失败 {platform}: {e!r}')
        return []


def _avatar_url(platform, post, base) -> str:
    """作者头像地址：构造在平台插件的 avatar_url hook。

    聚合条目本身是扁平结构（没有整份 user 对象），头像只能在这里由平台插件
    决定怎么给：微博给的是本地端点 /data/weibo/avatar/{uid}，抓取阶段已落盘。
    """
    fn = _plat_attr(platform, 'avatar_url')
    if fn is None:
        return ((post or {}).get('user') or {}).get('avatar') or ''
    try:
        return fn(post or {}, base) or ''
    except Exception as e:
        logger.warning(f'[sd] 头像地址构造失败 {platform}: {e!r}')
        return ''


def _forward_note(platform, post) -> str:
    """转发帖补引摘（无则空串）"""
    fn = _plat_attr(platform, 'forward_note')
    if fn is None:
        return ''
    try:
        return fn(post or {}) or ''
    except Exception as e:
        logger.warning(f'[sd] 转发补引失败 {platform}: {e!r}')
        return ''


def _post_link(platform, post, pid: str):
    """发帖外链与作者名：构造在平台插件的 post_link hook"""
    post = post or {}
    fn = _plat_attr(platform, 'post_link')
    if fn is not None:
        # uid 从帖子自身取（user.id / user.idstr / author_id），
        # 早期固定传空串会让微博链接退化成 https://weibo.com//{mblogid}（缺 uid）
        user = post.get('user') or {}
        uid = (str(user.get('idstr') or user.get('id') or '')
               or str(post.get('author_id') or post.get('uid') or ''))
        try:
            link, author = fn(uid, post)
            return link or '', author or ''
        except Exception as e:
            logger.warning(f'[sd] 外链构造失败 {platform}: {e!r}')
    return post.get('url') or '', post.get('author') or ''


def _escape_html_text(text: str, images: List[str]) -> str:
    esc = _html.escape
    body = esc(text).replace(chr(10), '<br/>')
    for img in images or []:
        body += f'<img src="{esc(img)}" loading="lazy"/>'
    return body


def _first_sentence(text: str) -> str:
    """日志卡片只展示正文首句：按中文/英文句末标点切分。"""
    t = (text or '').replace('\u200b', '').strip()
    if not t:
        return ''
    m = re.search(r'[。！？!?]', t)
    if m:
        return t[:m.end()].strip()
    return t.splitlines()[0].strip()


class SDQueryMixin:
    """聚合查询/订阅侧方法（依赖 SDHub 注入的 registry/ledger/services）。"""

    async def _load_post(self, platform: str, uid: str, pid: str) -> Optional[dict]:
        svc = self.services.get(platform)
        if not svc or not getattr(svc, 'storage', None):
            return None
        try:
            return await svc.storage.load_post(uid, pid)
        except Exception:
            return None


    @staticmethod
    def _platform_text(platform: str, post: Optional[dict], fallback: str) -> str:
        if post:
            fn = _plat_attr(platform, 'display_text')
            t = fn(post) if fn is not None else (post.get('content') or post.get('title') or '')
            if t.strip():
                return t
        return fallback or ''


    def _tail_note(self, platform: str, text: str) -> str:
        if not self.tail_note_on:
            return text
        note = f'来自{_plat_display(platform)}'
        if (text or '').rstrip().endswith(note):
            return text                                    # 幂等：不叠加（D10）
        # 空行隔开：尾注紧贴正文末行时，下游主题会把两者渲染成同一段
        return f"{(text or '').rstrip()}\n\n{note}"


    async def _render_item(self, rec: dict, *, with_tail: bool = True) -> Optional[dict]:
        platform, pid, uid = rec['platform'], str(rec['pid']), rec.get('uid')
        svc = self.services.get(platform)
        # canonical：等先到的平台补完图片再让下游可见（D4）
        if rec.get('role') == 'canonical' and svc is not None and \
                pid in set(getattr(svc, 'pending_images', None) or ()):
            return None
        post = await self._load_post(platform, uid, pid)
        text = self._platform_text(platform, post,
                                   '（原始帖已过平台缓存保留期，仅存链接）')
        # 图片地址与转发补引：由平台插件构造
        imgs = _img_urls(platform, post, self.external_base_url)
        fnote = _forward_note(platform, post)
        if fnote:
            text = f'{text}\n{fnote}'
        if with_tail:
            # 尾注按"本内容选取的信源=帖所在平台"标注；canonical 与
            # 手动放行的 alias 同路径，天然不叠加（D10 幂等判断在 _tail_note 内）
            text = self._tail_note(platform, text)
        # 链接（canonical 首发平台链接；released 别名则自身链接）
        link, author = _post_link(platform, post, pid)
        dt = datetime.fromtimestamp(rec.get('t') or time.time(), tz=timezone(timedelta(hours=8)))
        return {
            'aid': rec.get('aid') or '',
            'sid': rec.get('sid') or '',
            'platform': platform,
            'platform_name': _plat_display(platform),
            'pid': pid, 'uid': uid,
            'author': author,
            'avatar': _avatar_url(platform, post, self.external_base_url),
            'text': text,
            # 文章/图文：title 是标题（卡片只发它），kind 告诉下游这是长文
            'title': (post or {}).get('title') or '',
            'kind': (post or {}).get('kind') or 'normal',
            'images': imgs,
            'link': link,
            'ts': rec.get('t'),
            'pubDate': dt.strftime('%a, %d %b %Y %H:%M:%S +0800'),
            'published': dt.isoformat(),
            'role': rec.get('role'),
            'released': bool(rec.get('released')),
        }


    # ---------- 判重日志时间轴（关联推文对照） ----------

    def _card_nickname(self, platform: str, uid: str) -> str:
        svc = (getattr(self, 'services', None) or {}).get(platform)
        storage = getattr(svc, 'storage', None) if svc else None
        fn = getattr(storage, 'get_nickname', None) if storage else None
        if fn is not None:
            try:
                name = fn(str(uid))
                if name:
                    return str(name)
            except Exception:
                pass
        return str(uid)

    def _card_user_url(self, platform: str, uid: str) -> str:
        fn = _plat_attr(platform, 'user_url')
        if fn is None:
            return ''
        try:
            return fn(str(uid)) or ''
        except Exception as e:
            logger.debug(f'[sd] 用户主页链接构造失败 {platform}/{uid}: {e!r}')
            return ''

    def _card_post_url(self, platform: str, post, pid: str, uid: str) -> str:
        if post:
            try:
                link, _ = _post_link(platform, post, pid)
                if link:
                    return link
            except Exception:
                pass
        fn = _plat_attr(platform, 'post_link')
        if fn is not None:
            try:
                # 缓存已过期时，插件仍可按平台/帖子id给出可访问的兜底链接
                link, _ = fn(str(uid), {'id': pid, 'idstr': pid, 'pid': pid})
                if link:
                    return link
            except Exception as e:
                logger.debug(f'[sd] 推文链接构造失败 {platform}/{pid}: {e!r}')
        return ''

    async def _build_log_card(self, rec: dict, event_text: str = '') -> dict:
        platform = str(rec.get('platform') or '')
        pid = str(rec.get('pid') or '')
        uid = str(rec.get('uid') or '')
        post = await self._load_post(platform, uid, pid)
        text = self._platform_text(platform, post, '') if post else ''
        if not text:
            # 平台缓存超过保留期时，使用判重日志中原样保存的摘要快照
            text = event_text or ''
        return {
            'platform': platform,
            'pid': pid,
            'uid': uid,
            'nickname': self._card_nickname(platform, uid),
            't': rec.get('t') or 0,
            'sentence': _first_sentence(text),
            'user_link': self._card_user_url(platform, uid),
            'post_link': self._card_post_url(platform, post, pid, uid),
            'released': bool(rec.get('released')) if rec.get('role') == 'alias' else False,
        }

    async def log_timeline(self, limit: int = 24) -> dict:
        """把判重日志整理成时间轴分组：左=去重后结果，右=被去重结果（全部别名）。"""
        events = self.ledger.read_log(2000)
        event_text = {}
        group_event_ts = {}
        other = []
        for ev in events:
            kind = ev.get('kind')
            if kind not in ('canonical', 'duplicate', 'released'):
                other.append(ev)
                continue
            platform = str(ev.get('platform') or '')
            pid = str(ev.get('pid') or '')
            if kind == 'canonical':
                target = (platform, pid)
            else:
                dup_of = ev.get('dup_of') or {}
                target = (str(dup_of.get('platform') or ''),
                          str(dup_of.get('pid') or ''))
            if kind in ('canonical', 'duplicate') and ev.get('text'):
                event_text.setdefault((platform, pid), ev['text'])
            ts = float(ev.get('time') or ev.get('t') or 0)
            if target[0] and target[1]:
                group_event_ts[target] = max(group_event_ts.get(target, 0.0), ts)

        canonical = {}
        aliases = {}
        for rec in self.ledger.alias.values():
            role = rec.get('role')
            if role == 'canonical':
                canonical[(str(rec.get('platform') or ''),
                           str(rec.get('pid') or ''))] = rec
            elif role == 'alias':
                dup_of = rec.get('dup_of') or {}
                key = (str(dup_of.get('platform') or ''),
                       str(dup_of.get('pid') or ''))
                if key[0] and key[1]:
                    aliases.setdefault(key, []).append(rec)

        groups_meta = []
        for key, rec in canonical.items():
            if not key[0] or not key[1]:
                continue
            dups = aliases.get(key, [])
            ts = group_event_ts.get(key)
            if not ts:
                ts = max([float(rec.get('t') or 0)]
                         + [float(d.get('t') or 0) for d in dups])
            groups_meta.append((ts, key, rec, dups))
        groups_meta.sort(key=lambda item: (-item[0], item[1][0], item[1][1]))
        has_more = len(groups_meta) > limit
        selected = list(reversed(groups_meta[:limit]))

        async def _build_group(item):
            ts, key, rec, dups = item
            dups = sorted(dups, key=lambda d: (float(d.get('t') or 0),
                                               str(d.get('pid') or '')))
            tasks = [self._build_log_card(rec, event_text.get(key, ''))]
            tasks += [
                self._build_log_card(
                    d, event_text.get((str(d.get('platform') or ''),
                                       str(d.get('pid') or '')), ''))
                for d in dups
            ]
            cards = await asyncio.gather(*tasks)
            return {
                'key': f'{key[0]}:{key[1]}',
                'time': ts,
                'canonical': cards[0],
                'duplicates': list(cards[1:]),
            }

        groups = await asyncio.gather(*(_build_group(item) for item in selected))
        return {'groups': list(groups), 'has_more': has_more,
                'other_events': other[:80]}

    async def list_sources(self, request):
        out = []
        for s in self.registry.all_sources():
            counts = self.ledger.counter_status(s['sid'])
            recs = self.ledger.sid_index.get(str(s['sid'])) or []
            canon = sum(1 for rec in recs
                        if rec.get('role') == 'canonical'
                        and str(rec.get('sid')) == str(s['sid']))
            out.append({**s, 'post_count': canon, 'counters': counts})
        return web.json_response({'sources': out, 'unclaimed': self.registry.unclaimed()})


    async def source_info(self, request):
        sid = request.match_info['sid']
        rec = self.registry.source(int(sid))
        if not rec:
            return web.json_response({'error': 'source not found'}, status=404)
        recs = self.ledger.sid_index.get(str(sid)) or []
        canon = [r for r in recs
                 if r.get('role') == 'canonical' and str(r.get('sid')) == str(sid)]
        aliases = [r for r in recs
                   if r.get('role') == 'alias' and str(r.get('sid')) == str(sid)]
        return web.json_response({'source': rec,
                                  'post_count': len(canon), 'alias_count': len(aliases),
                                  'counters': self.ledger.counter_status(sid)})


    async def source_posts(self, request):
        try:
            sid = int(request.match_info['sid'])
        except ValueError:
            return web.json_response({'error': 'bad sid'}, status=400)
        if not self.registry.has_sid(sid):
            return web.json_response({'error': 'source not found'}, status=404)
        limit = self._int(request, 'limit', 20, 1, 100)
        before = self._float(request, 'before', None)
        before_pid = request.query.get('before_pid')
        before_platform = request.query.get('before_platform')
        recs = self.ledger.timeline_for_sid(sid, limit=limit + 1, before_ts=before,
                                            before_pid=before_pid,
                                            before_platform=before_platform)
        items = []
        for rec in recs[:limit]:
            item = await self._render_item(rec)
            if item:
                items.append(item)
        last = recs[limit - 1] if len(recs) > limit else None
        return web.json_response({'sid': sid, 'items': items,
                                  'next_before': last.get('t') if last else None,
                                  'next_before_pid': str(last.get('pid')) if last else None,
                                  'next_before_platform': str(last.get('platform') or '') if last else None,
                                  'has_more': len(recs) > limit})


    async def post_detail(self, request):
        aid = request.match_info['aid']
        rec = self.engine.lookup_by_aid(aid)     # D19：一帖多聚合id均可反查
        if not rec:
            return web.json_response({'error': 'post not found'}, status=404)
        item = await self._render_item(rec, with_tail=False)
        aliases = []
        for a in self.ledger.alias.values():
            if (a.get('dup_of') or {}).get('aid') == aid:
                aliases.append({'platform': a['platform'], 'pid': a['pid'],
                                'uid': a.get('uid'), 'ts': a.get('t'),
                                'released': bool(a.get('released')),
                                'reason': a.get('reason'),
                                'score': a.get('score')})
        if item:
            item['aliases'] = aliases
        return web.json_response({'item': item, 'aliases': aliases})


    async def alias_lookup(self, request):
        platform, pid = request.match_info['platform'], request.match_info['pid']
        rec = self.ledger.get_alias(platform, pid)
        if not rec:
            return web.json_response({'error': 'not in ledger'}, status=404)
        return web.json_response({'alias': rec})


    async def alias_user(self, request):
        platform, uid = request.match_info['platform'], request.match_info['uid']
        sid = self.registry.sid_of(platform, uid)
        if not sid:
            return web.json_response({'error': 'account not linked'}, status=404)
        rec = self.registry.source(sid)
        return web.json_response({'sid': rec['sid'], 'name': rec['name'],
                                  'accounts': rec['accounts']})


    async def feed(self, request):
        kind = 'atom' if request.path.startswith('/atom/') else 'rss'
        try:
            sid = int(request.match_info['sid'])
        except ValueError:
            return web.Response(status=400, text='bad sid')
        rec = self.registry.source(sid)
        if not rec:
            return web.Response(status=404, text='source not subscribed')
        limit = self._int(request, 'limit', 20, 1, 100)
        recs = self.ledger.timeline_for_sid(sid, limit=limit)
        items = [it for it in
                 [await self._render_item(r) for r in recs] if it]
        body = self._build_feed(kind, rec, items)
        ctype = 'application/atom+xml' if kind == 'atom' else 'application/rss+xml'
        return web.Response(text=body, content_type=ctype, charset='utf-8')


    def _build_feed(self, kind: str, src: dict, items: List[dict]) -> str:
        base = self.external_base_url
        channel_link = f'{base}/data/sd/source/{src["sid"]}'
        title = f'{src["name"]}（SwiftDedup 信源{pad_sid(src["sid"])}）'
        builder = FeedBuilder(
            title=title, link=channel_link,
            description='SwiftDedup 信源聚合推流；先到为主，重复静默',
            escape_fn=_html.escape,
        )
        if kind == 'rss':
            out = []
            for it in items:
                guid = it['aid'] or f"{it['platform']}:{it['pid']}"
                out.append({
                    'title': it["text"].split(chr(10))[0][:40],
                    'link': it['link'], 'guid': guid,
                    'pub_date': it['pubDate'],
                    'html': _escape_html_text(it['text'], it['images']),
                })
            return builder.render_rss(out, guid_is_permalink=False)
        out = []
        for it in items:
            guid = it['aid'] or f"{it['platform']}:{it['pid']}"
            out.append({
                'title': it["text"].split(chr(10))[0][:40],
                'link': it['link'], 'guid': guid,
                'atom_id': f'urn:swift:post:{guid}',
                'published': it['published'], 'updated': it['published'],
                'html': _escape_html_text(it['text'], it['images']),
            })
        feed_updated = items[0]['published'] if items else datetime.now(timezone.utc).isoformat()
        return builder.render_atom(
            out, feed_id=channel_link, updated=feed_updated,
            self_link=channel_link, self_rel='', title_type='',
            item_id='atom_id', entry_link_rel='', include_author=False,
            published_first=False, escape_html=False, link_before_updated=True,
        )
