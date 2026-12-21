# -*- coding: utf-8 -*-

"""SD 管理 API（SDHub 的管理侧 mixin）。"""

import json
from pathlib import Path
from typing import List

from aiohttp import web
from loguru import logger

from .core.platform import names as _plat_names, has as _plat_has
from .dedup.engine import pad_sid

class SDAdminMixin:
    """管理端点：信源/账号绑定/名单/昵称/放行。"""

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
        if request.query.get('timeline', '').lower() in ('1', 'true', 'yes'):
            limit = self._int(request, 'limit', 24, 1, 500)
            return web.json_response(await self.log_timeline(limit))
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
                if name:
                    await storage.set_nickname(uid, name)
                else:
                    deleter = getattr(storage, 'delete_nickname', None)
                    if deleter is not None:
                        await deleter(uid)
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
