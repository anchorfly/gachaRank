# -*- coding: utf-8 -*-
"""七麦整榜接口（/rank/index）的轻量榜单读取与增量更新。

每个地区只需要总榜和游戏总榜各最多 4 页（每页 50 条，覆盖前 200 名），
即可拿到所有在榜游戏的总榜/游戏榜排名。用于替代逐个游戏请求 /app/rank
的探测与实时榜单更新；详情趋势仍由每日一次的全量构建刷新。
"""
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from rank_io import has_ranks, is_timestamp

GENRES = (('36', 'total'), ('6014', 'game'))
MAX_PAGES = 4
RANK_DATE_FORMAT = '%Y-%m-%d'


def _rank_value(v):
    if isinstance(v, dict):
        v = v.get('ranking')
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not v.is_integer():
            return None
        iv = int(v)
        return iv if iv > 0 else None
    if isinstance(v, str):
        s = v.strip().lstrip('#')
        if s.isascii() and s.isdigit():
            iv = int(s)
            return iv if iv > 0 else None
    return None


def _page_params(country, genre, page, date_s):
    return {
        'brand': 'grossing',
        'device': 'iphone',
        'country': country,
        'genre': genre,
        'date': date_s,
        'page': str(page),
    }


def _fetch_pages(country_genre_pages, date_s, workers, limit_pages=MAX_PAGES):
    """抓取给定 (country, genre, page) 列表，返回 ({key: response}, err)。"""
    import serve
    items = [{'path': '/rank/index', 'params': _page_params(c, g, p, date_s)}
             for c, g, p in country_genre_pages]
    try:
        urls = serve.sign(items)
    except Exception as exc:
        return {}, 'sign fail: ' + str(exc)[:160]
    results = {}
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            fmap = {ex.submit(serve.http_get_json, u, (4, 12)): key
                    for u, key in zip(urls, country_genre_pages)}
            for fut in as_completed(fmap):
                results[fmap[fut]] = fut.result()
    except Exception as exc:
        return {}, 'fetch error: ' + str(exc)[:160]
    return results, ''


def fetch_rank_maps(date_s=None, countries=None, workers=8):
    """读取所有地区整榜，返回 ({country: {'total': {appid: rank}, 'game': {...}}}, err)。"""
    import serve
    countries = tuple(countries or serve.COUNTRIES)
    date_s = date_s or serve.now_bj().strftime(RANK_DATE_FORMAT)
    workers = max(1, min(int(workers or 8), 12))

    first_keys = [(c, g, 1) for c in countries for g, _ in GENRES]
    first, err = _fetch_pages(first_keys, date_s, workers)
    if err:
        return None, err

    pages_to_fetch = []
    max_pages_by_cg = {}
    for key in first_keys:
        c, genre, _ = key
        resp = first.get(key)
        if not isinstance(resp, dict):
            return None, 'invalid list response %s/%s' % (c, genre)
        if resp.get('code') != 10000:
            msg = str(resp.get('msg') or ('code=%s' % resp.get('code')))[:120]
            return None, msg
        items = resp.get('rankInfo')
        if not isinstance(items, list) or not items:
            return None, 'empty list response %s/%s' % (c, genre)
        try:
            max_page = max(1, min(int(resp.get('maxPage') or 1), MAX_PAGES))
        except (TypeError, ValueError):
            max_page = 1
        max_pages_by_cg[(c, genre)] = max_page
        for page in range(2, max_page + 1):
            pages_to_fetch.append((c, genre, page))

    all_pages = dict(first)
    if pages_to_fetch:
        rest, err = _fetch_pages(pages_to_fetch, date_s, workers)
        if err:
            return None, err
        for key in pages_to_fetch:
            resp = rest.get(key)
            if not isinstance(resp, dict) or resp.get('code') != 10000:
                msg = str((resp or {}).get('msg') if isinstance(resp, dict) else '')
                if not msg:
                    msg = 'invalid list response %s/%s p%s' % key
                return None, msg[:160]
            items = resp.get('rankInfo')
            if not isinstance(items, list):
                return None, 'invalid list items %s/%s p%s' % key
            all_pages[key] = resp

    maps = {c: {'total': {}, 'game': {}} for c in countries}
    for c in countries:
        total = maps[c]['total']
        game = maps[c]['game']
        for genre, _label in GENRES:
            for page in range(1, max_pages_by_cg[(c, genre)] + 1):
                for item in (all_pages.get((c, genre, page)) or {}).get('rankInfo') or []:
                    if not isinstance(item, dict):
                        continue
                    aid = str(item.get('app_id') or '').strip()
                    if not aid:
                        continue
                    ra = _rank_value(item.get('rank_a'))
                    rb = _rank_value(item.get('rank_b'))
                    if ra is not None:
                        total[aid] = ra
                    if rb is not None:
                        game[aid] = rb
    return maps, ''


def pairs_from_maps(maps):
    """把整榜映射整理为与 data.json 一致的 (country, appid) -> (总榜, 游戏) 对照。"""
    import serve
    pairs = {}
    for country in serve.COUNTRIES:
        cm = maps.get(country) or {}
        total = cm.get('total') or {}
        game = cm.get('game') or {}
        for g in serve.GAMES:
            rid = serve.appid_for(g['id'], country)
            if not rid:
                continue
            pairs[(country, str(rid))] = (total.get(str(rid)), game.get(str(rid)))
    return pairs


def pairs_from_data(data):
    pairs = {}
    cs = (data or {}).get('countries')
    if not isinstance(cs, dict):
        return pairs
    for country, cobj in cs.items():
        for g in (cobj or {}).get('games') or []:
            if not isinstance(g, dict):
                continue
            rid = str(g.get('appid') or '')
            if not rid:
                continue
            cols = g.get('cols') or []
            vals = g.get('rank') or []
            total, game = None, None
            for i, col in enumerate(cols):
                val = vals[i] if i < len(vals) else None
                if col == '游戏':
                    game = val
                elif isinstance(col, str) and col.startswith('总榜'):
                    total = val
            pairs[(str(country), rid)] = (total, game)
    return pairs


def pairs_signature(pairs):
    rows = [[country, appid, vals[0], vals[1]]
            for (country, appid), vals in sorted(pairs.items())]
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()


def data_rank_sig(data):
    if not has_ranks(data):
        return ''
    return pairs_signature(pairs_from_data(data))


def apply_rank_maps(data, maps, now_ts=None, now_str=None):
    """用整榜映射更新 data.json 的总榜/游戏榜排名（保留其他字段与分类列）。"""
    import serve
    new = json.loads(json.dumps(data, ensure_ascii=False))
    new['countries'] = new.get('countries') or {}
    checked = 0

    def update_game(g, country):
        nonlocal checked
        rid = str(g.get('appid') or '')
        if not rid:
            rid = str(g.get('id') or '')
            rid = str(serve.appid_for(rid, country) or '') if rid else ''
        if not rid:
            return
        cm = maps.get(country) or {}
        total_map = cm.get('total') or {}
        game_map = cm.get('game') or {}
        total = total_map.get(rid)
        game = game_map.get(rid)
        cols = list(g.get('cols') or [])
        vals = list(g.get('rank') or [])
        if len(vals) < len(cols):
            vals.extend([None] * (len(cols) - len(vals)))
        elif len(vals) > len(cols):
            vals = vals[:len(cols)]
        has_game_col = False
        has_total_col = False
        for i, col in enumerate(cols):
            if col == '游戏':
                vals[i] = game
                has_game_col = True
            elif isinstance(col, str) and col.startswith('总榜'):
                vals[i] = total
                has_total_col = True
        if not has_game_col and game is not None:
            cols.append('游戏')
            vals.append(game)
        if not has_total_col and total is not None:
            cols.append('总榜(iOS10)')
            vals.append(total)
        g['cols'] = cols
        g['rank'] = vals
        g.pop('rank_status', None)
        if game is not None or total is not None:
            checked += 1

    for country in serve.COUNTRIES:
        cobj = new['countries'].get(country)
        if isinstance(cobj, dict):
            for g in cobj.get('games') or []:
                if isinstance(g, dict):
                    update_game(g, country)
    if 'cn' in new['countries']:
        new['devices'] = {'iphone': {'games': new['countries']['cn'].get('games') or []}}
    elif isinstance(new.get('devices'), dict):
        # 极端情况下保留原结构
        pass

    now_ts = float(now_ts if now_ts is not None else time.time())
    new['fetched_ts'] = now_ts
    new['fetched_at'] = now_str or datetime.fromtimestamp(now_ts, serve.TZ8).strftime('%Y-%m-%d %H:%M:%S')
    new['duration_ms'] = 0
    need_rank = sum(1 for country, cobj in new.get('countries', {}).items()
                    for g in (cobj or {}).get('games') or []
                    if isinstance(g, dict) and (g.get('appid') or serve.appid_for(g.get('id'), country)))
    new['ok_rank'] = need_rank
    new['need_rank'] = need_rank
    return new


def refresh_render_data(maps, base_url=None, timeout=(5, 30)):
    """用整榜映射生成新的 data.json 并上传到 Render 的增量接口。"""
    import requests
    import serve
    base = (base_url or 'https://gacharank.onrender.com').rstrip('/')
    try:
        r = requests.get(base + '/live/data.json?ts=%d' % int(time.time()), timeout=(5, 20))
        r.raise_for_status()
        current = r.json()
    except Exception as exc:
        raise RuntimeError('读取线上榜单失败: %s' % str(exc)[:160])
    if not has_ranks(current) or not is_timestamp(current.get('fetched_ts')):
        raise RuntimeError('线上榜单数据无效')
    old_ok = int(current.get('ok_rank') or 0)
    new = apply_rank_maps(current, maps, now_ts=time.time())
    if not has_ranks(new):
        raise RuntimeError('更新后的榜单数据无效')
    new_ok = int(new.get('ok_rank') or 0)
    if old_ok and new_ok < max(1, int(old_ok * 0.8)):
        raise RuntimeError('整榜结果可能不完整 ok=%s old=%s' % (new_ok, old_ok))
    cookie = serve.COOKIE or ''
    if not cookie:
        raise RuntimeError('缺少七麦凭据，无法上传')
    key = hashlib.sha256(cookie.encode('utf-8')).hexdigest()
    body = json.dumps(new, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    try:
        resp = requests.post(
            base + '/api/ingest-data',
            data=body,
            headers={'Content-Type': 'application/json', 'X-Ingest-Key': key},
            timeout=timeout, allow_redirects=False,
        )
    except Exception as exc:
        raise RuntimeError('上传增量榜单失败: %s' % str(exc)[:160])
    if resp.status_code != 200:
        raise RuntimeError('上传增量榜单 HTTP %s' % resp.status_code)
    try:
        result = resp.json()
    except ValueError:
        raise RuntimeError('上传增量榜单响应无效')
    if not isinstance(result, dict) or result.get('ok') is not True:
        raise RuntimeError('服务器未确认增量榜单')
    return new, result