# -*- coding: utf-8 -*-

"""sd 端点 + 尾注 + 面板（端点总表见 README）

对外职责：
- /data/sd/...      聚合查询（先到为主）：sources / source/{sid} / posts / post / alias 反查
- /rss/sd/{sid} 等  信源订阅（canonical 单流），正文尾部拼接"来自{平台}"（D10）
- /api/sd/...       管理（mode / seed / release / source CRUD / 判重日志）
- /ui/sd/...        信源面板（管理聚合 id / 判重日志 / 手动放行 / 状态）

尾注规则（D10）：仅 sd 系下发端点拼接；磁盘缓存永远不改写；
手动放行的内容走同一下发路径，天然不叠加。
"""

import asyncio
import html as _html
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from aiohttp import web
from loguru import logger

from . import templating as _tpl
from .core.platform import (names as _plat_names, has as _plat_has,
                            attr as _plat_attr, display_name as _plat_display)
from .dedup import fingerprint as FP
from .dedup.engine import pad_sid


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


class SDHub:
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

    # ---------- 注册 ----------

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
        logger.info("[sd] 聚合端点已注册（23 条）")

    # ---------- 帖子取数与渲染 ----------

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

    # ---------- data：聚合查询 ----------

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

    # ---------- 订阅 feed（canonical 单流，尾注 D10） ----------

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
        esc = _html.escape
        channel_link = f'{base}/data/sd/source/{src["sid"]}'
        title = f'{src["name"]}（SwiftDedup 信源{pad_sid(src["sid"])}）'
        head = ('<?xml version="1.0" encoding="utf-8"?>\n'
                + ('<feed xmlns="http://www.w3.org/2005/Atom">\n' if kind == 'atom'
                   else '<rss version="2.0">\n<channel>\n'))
        if kind == 'atom':
            head += (f'  <title>{esc(title)}</title>\n'
                     f'  <id>{esc(channel_link)}</id>\n'
                     f'  <link href="{esc(channel_link)}"/>\n'
                     '  <updated>' + (items[0]['published'] if items else
                                      datetime.now(timezone.utc).isoformat()) + '</updated>\n')
        else:
            head += (f'  <title>{esc(title)}</title>\n'
                     f'  <link>{esc(channel_link)}</link>\n'
                     '  <description>SwiftDedup 信源聚合推流；先到为主，重复静默</description>\n')
        parts = [head]
        for it in items:
            guid = it['aid'] or f"{it['platform']}:{it['pid']}"
            html_body = _escape_html_text(it['text'], it['images'])
            link = esc(it['link'])
            if kind == 'atom':
                parts.append(
                    '  <entry>\n'
                    f'    <title>{esc(it["text"].split(chr(10))[0][:40])}</title>\n'
                    f'    <id>urn:swift:post:{esc(guid)}</id>\n'
                    f'    <link href="{link}"/>\n'
                    f'    <updated>{it["published"]}</updated>\n'
                    f'    <published>{it["published"]}</published>\n'
                    f'    <content type="html">{html_body.replace("]]>", "]]&gt;")}</content>\n'
                    '  </entry>\n')
            else:
                parts.append(
                    '    <item>\n'
                    f'      <title>{esc(it["text"].split(chr(10))[0][:40])}</title>\n'
                    f'      <link>{link}</link>\n'
                    f'      <guid isPermaLink="false">{esc(guid)}</guid>\n'
                    f'      <pubDate>{it["pubDate"]}</pubDate>\n'
                    f'      <description><![CDATA[{html_body}]]></description>\n'
                    '    </item>\n')
        tail = ('</feed>' if kind == 'atom' else '</channel>\n</rss>')
        parts.append(tail)
        return ''.join(parts)

    # ---------- api：管理 ----------

    async def api_status(self, request):
        try:
            self.registry.check_reload()
        except Exception:
            pass
        state = self.ledger.seed_state()
        return web.json_response({
            'engine': self.engine.status(),
            'seed': {'done': bool(state.get('done')), 'counts': state.get('counts') or {}},
            'unclaimed': self.registry.unclaimed(),
            'sources': len(self.registry.all_sources()),
        })

    async def api_seed(self, request):
        body = await request.json() if request.can_read_body else {}
        force = bool(body.get('force'))
        seeder = self.seeder
        if not seeder:
            return web.json_response({'error': 'seeder not mounted'}, status=500)
        state = await seeder.run(force=force)
        return web.json_response({'seed': {'done': bool(state.get('done')),
                                           'counts': state.get('counts') or {}}})

    async def api_log(self, request):
        limit = self._int(request, 'limit', 200, 1, 2000)
        return web.json_response({'events': self.ledger.read_log(limit)})

    async def api_release(self, request):
        body = await request.json()
        platform = str(body.get('platform') or '')
        pid = str(body.get('post_id') or body.get('pid') or '')
        if not _plat_has(platform) or not pid:
            return web.json_response({'error': 'platform/post_id required'}, status=400)
        rec = self.engine.release(platform, pid)
        if not rec:
            return web.json_response({'error': 'alias not found'}, status=404)
        # 重复帖放行时补图片下载（如平台实现了 ensure_images）
        try:
            svc = self.services.get(platform)
            if svc and hasattr(svc, 'ensure_images'):
                await svc.ensure_images(rec.get('uid'), pid)
        except Exception as e:
            logger.warning(f"[sd] 放行补图失败 {pid}: {e}")
        return web.json_response({'released': True, 'alias': rec})

    async def api_source_create(self, request):
        body = await request.json()
        try:
            sid = self.registry.create_source(
                sid=body.get('id') or None, name=str(body.get('name') or ''))
        except ValueError as e:
            return web.json_response({'error': str(e)}, status=409)
        return web.json_response({'sid': sid,
                                  'sid3': pad_sid(sid),
                                  'source': self.registry.source(sid)})

    async def api_source_patch(self, request):
        sid = request.match_info['sid']
        body = await request.json()
        rec = self.registry.source(int(sid))
        if not rec:
            return web.json_response({'error': 'source not found'}, status=404)
        if 'name' in body:
            self.registry.rename_source(int(sid), str(body.get('name') or rec['name']))
        if 'dedup' in body:
            self.registry.set_dedup(int(sid), bool(body.get('dedup')))
        accounts = body.get('accounts') or {}
        reissued = {}
        for p, uids in accounts.items():
            if not _plat_has(p) or not isinstance(uids, list):
                continue
            for act in uids:
                act = str(act).strip()
                if not act:
                    continue
                old_sid = self.registry.sid_of(p, str(act))
                self.registry.upsert_link(p, act, int(sid))
                # 重新关联到不同信源 → 该账号动态按新信源重发聚合id（D19）
                if old_sid is not None and int(old_sid) != int(sid) and self.engine:
                    reissued[f'{p}:{act}'] = self.engine.reissue_for_account(
                        p, str(act), int(sid))
        return web.json_response({'source': self.registry.source(int(sid)),
                                  'reissued': reissued})

    async def api_link(self, request):
        """抓取名单账号 ↔ 信源号绑定/解绑（信源管理页 watchlist 卡）"""
        body = await request.json()
        platform = str(body.get('platform') or '')
        uid = str(body.get('uid') or '').strip()
        try:
            sid = int(body.get('sid') or 0)
        except (TypeError, ValueError):
            sid = 0
        if not _plat_has(platform) or not uid:
            return web.json_response({'error': 'platform/uid required'}, status=400)
        old_sid = self.registry.sid_of(platform, uid)
        reissued = {}
        if sid > 0 and self.registry.source(sid) is None:
            return web.json_response({'error': 'source not found'}, status=404)
        if sid > 0:
            self.registry.upsert_link(platform, uid, sid)
            # 重新关联到不同信源 → 该账号动态按新信源重发聚合id（D19）
            if old_sid is not None and int(old_sid) != sid and self.engine:
                reissued[f'{platform}:{uid}'] = self.engine.reissue_for_account(
                    platform, uid, sid)
        elif old_sid is not None:
            self.registry.unlink(platform, uid, int(old_sid))
        return web.json_response({'ok': True, 'sid': sid or None,
                                  'reissued': reissued,
                                  'unclaimed': self.registry.unclaimed()})

    async def api_source_delete(self, request):
        """删除信源：其下已关联账号回到待认领；号不自动回收"""
        try:
            sid = int(request.match_info['sid'])
        except ValueError:
            return web.json_response({'error': 'bad sid'}, status=400)
        if not self.registry.delete_source(sid):
            return web.json_response({'error': 'source not found'}, status=404)
        return web.json_response({'deleted': sid,
                                  'unclaimed': self.registry.unclaimed()})

    async def api_source_unlink(self, request):
        sid = request.match_info['sid']
        platform = request.match_info['platform']
        uid = request.match_info['uid']
        if not self.registry.unlink(platform, uid, int(sid)):
            return web.json_response({'error': 'link not found'}, status=404)
        return web.json_response({'unlinked': True, 'unclaimed': self.registry.unclaimed()})

    # ---------- 抓取名单（平台 watchlist） ----------

    async def _watchlist_of(self, platform: str) -> List[dict]:
        """某平台的本地关注名单（uid + 昵称）"""
        svc = self.services.get(platform)
        storage = getattr(svc, 'storage', None) if svc else None
        if storage is None:
            return []
        try:
            users = await storage.get_watchlist()
        except Exception:
            return []
        out = []
        for uid in sorted(users, key=lambda x: str(x)):
            try:
                name = storage.get_nickname(str(uid)) or ''
            except Exception:
                name = ''
            sid = self.registry.sid_of(platform, str(uid))
            out.append({'uid': str(uid), 'name': name,
                        'sid': int(sid) if sid else 0,
                        'sid3': pad_sid(sid) if sid else ''})
        return out

    # ---------- 昵称管理（跨平台全集 + 重名对照） ----------

    def _nick_file(self, platform: str) -> Path:
        cfg = getattr(self.services.get(platform), 'config', None)
        path = str(self.config.data_root / platform / 'watchlist.json')
        try:
            path = str(cfg.watchlist.get('file', path))
        except Exception:
            pass
        return Path(path)

    def _read_watch_json(self, platform: str) -> dict:
        f = self._nick_file(platform)
        try:
            raw = f.read_text(encoding='utf-8')
            return json.loads(raw)
        except Exception as e:
            # 注意：这里绝不能再读一次文件（文件不存在时会在 except 里二次抛错，
            # 曾把整个 /api/sd/nicknames 打成 500）
            logger.warning(f'[昵称读取失败] {platform}: {e!r} path={f}')
            return {'users': [], 'nicknames': {}}

    async def api_nicknames(self, request):
        """昵称全集（含未订阅账号的缓存） + 跨平台同名对照"""
        plats = _plat_names()
        data = {}
        try:
            for plat2 in plats:
                nf = self._nick_file(plat2)
                logger.debug(f'[昵称] {plat2} path={nf.absolute()} exists={nf.exists()}')
        except Exception as e:
            logger.debug(f'[昵称] 解析失败: {e}')
        for plat in plats:
            w = self._read_watch_json(plat)
            data[plat] = {str(k): str(v) for k, v in (w.get('nicknames') or {}).items()}
        # 跨平台同名对照：按昵称聚合各平台的 uid
        cross = {}
        by_name: dict = {}
        for plat in plats:
            for uid, name in data[plat].items():
                by_name.setdefault(name, {}).setdefault(plat, []).append(uid)
        for name, plats_map in by_name.items():
            if len(plats_map) > 1:
                cross[name] = {'name': name, 'plats': plats_map}
        payload = {p: data[p] for p in plats}
        payload['cross'] = cross
        return web.json_response(payload)

    async def api_nickname_save(self, request):
        body = await request.json()
        platform = str(body.get('platform') or '')
        uid = str(body.get('uid') or '').strip()
        name = str(body.get('name') or '').strip()
        if not _plat_has(platform) or not uid:
            return web.json_response({'error': 'platform/uid required'}, status=400)
        svc = self.services.get(platform)
        storage = getattr(svc, 'storage', None)
        if storage is None:
            f = self._nick_file(platform)
            w = self._read_watch_json(platform)
            if name:
                (w.setdefault('nicknames', {}))[uid] = name
            else:
                (w.get('nicknames') or {}).pop(uid, None)
            f.write_text(json.dumps(w, ensure_ascii=False, indent=2), encoding='utf-8')
        else:
            try:
                await storage.set_nickname(uid, name)
            except Exception:
                pass
        return web.json_response({'saved': True, 'platform': platform, 'uid': uid})

    async def api_watchlist(self, request):
        payload = {}
        for p in _plat_names():
            payload[f'{p}'] = await self._watchlist_of(p)
        return web.json_response(payload)

    async def api_watchlist_add(self, request):
        body = await request.json()
        platform = str(body.get('platform') or '')
        uid = str(body.get('user_id') or body.get('uid') or '').strip()
        if not _plat_has(platform) or not uid:
            return web.json_response({'error': 'platform/user_id required'}, status=400)
        svc = self.services.get(platform)
        storage = getattr(svc, 'storage', None) if svc else None
        if storage is None:
            return web.json_response({'error': f'{platform} 平台未启用'}, status=400)
        try:
            added = await storage.add_to_watchlist(uid)
            if body.get('name'):
                await storage.set_nickname(uid, str(body['name']))
            # 平台浏览器侧也持有一份名单（长文补全等用），同步刷新
            bm = getattr(svc, 'bm', None)
            if bm is not None and hasattr(bm, 'watchlist'):
                bm.watchlist = await storage.get_watchlist()
            return web.json_response({'added': bool(added), 'uid': uid,
                                      'platform': platform})
        except Exception as e:
            return web.json_response({'error': str(e)}, status=500)

    async def api_watchlist_del(self, request):
        platform = request.match_info['platform']
        uid = request.match_info['uid']
        svc = self.services.get(platform)
        storage = getattr(svc, 'storage', None) if svc else None
        if storage is None:
            return web.json_response({'error': f'{platform} 平台未启用'}, status=400)
        try:
            ok = await storage.remove_from_watchlist(uid)
            bm = getattr(svc, 'bm', None)
            if bm is not None and hasattr(bm, 'watchlist'):
                bm.watchlist = await storage.get_watchlist()
            return web.json_response({'removed': bool(ok), 'uid': uid,
                                      'platform': platform})
        except Exception as e:
            return web.json_response({'error': str(e)}, status=500)

    # ---------- ui：面板 ----------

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

    # ---------- utils ----------

    @staticmethod
    def _int(request, key, default, lo, hi):
        try:
            v = int(request.query.get(key, default))
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    @staticmethod
    def _float(request, key, default):
        try:
            v = float(request.query.get(key))
        except (TypeError, ValueError):
            return default
        return v


# ---------- 杂项 ----------

def _escape_html_text(text: str, images: List[str]) -> str:
    esc = _html.escape
    body = esc(text).replace(chr(10), '<br/>')
    for img in images or []:
        body += f'<img src="{esc(img)}" loading="lazy"/>'
    return body


def _dump_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


async def _sleep(sec: float):
    await asyncio.sleep(sec)
