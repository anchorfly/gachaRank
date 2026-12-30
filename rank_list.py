# -*- coding: utf-8 -*-
"""七麦整榜接口（/rank/index）的轻量榜单读取与增量更新。

每个地区只需要总榜和游戏总榜各最多 4 页（每页 50 条，覆盖前 200 名），
即可拿到所有在榜游戏的总榜/游戏榜排名。用于替代逐个游戏请求 /app/rank
的探测与实时榜单更新；详情趋势仍由每日一次的全量构建刷新。
"""
import hashlib
import crawl_health as health
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from rank_io import expected_trends, has_ranks, is_timestamp

GENRES = (('36', 'total'), ('6014', 'game'))
MAX_PAGES = 4
PAGE_SIZE = 50
RANK_DATE_FORMAT = '%Y-%m-%d'


class StaleProbe(RuntimeError):
    """探测期间已有更新，下一轮重新对比，无需全量重建。"""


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
        if len(s) <= 10 and s.isascii() and s.isdigit():
            iv = int(s)
            return iv if iv > 0 else None
    return None


def _app_genre_id(value):
    sid = _rank_value(value)
    return str(sid) if sid and 6000 <= sid < 7000 and sid != 6014 else None


def _page_params(country, genre, page, date_s):
    return {
        'brand': 'grossing',
        'device': 'iphone',
        'country': country,
        'genre': genre,
        'date': date_s,
        'page': str(page),
    }


def _fetch_pages(country_genre_pages, date_s, workers, confirming=()):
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
            fmap = {ex.submit(health.call, 'confirm' if key[0] in confirming else 'probe',
                              key[0], serve.http_get_json, u, (4, 12)): key
                    for u, key in zip(urls, country_genre_pages)}
            for fut in as_completed(fmap):
                results[fmap[fut]] = fut.result()
    except Exception as exc:
        return {}, 'fetch error: ' + str(exc)[:160]
    return results, ''


def fetch_rank_maps(date_s=None, countries=None, workers=8, confirming=()):
    """读取总榜、游戏榜，并复用总榜中明确标为应用的分类排名。"""
    import serve
    countries = tuple(countries or serve.COUNTRIES)
    date_s = date_s or serve.now_bj().strftime(RANK_DATE_FORMAT)
    workers = max(1, min(int(workers or 8), 12))

    from crawl_health import limited
    maps = {c: {'total': {}, 'game': {}, 'app': {}, 'app_genre': {}} for c in countries}
    errors = []
    for pages in ((1,), range(2, MAX_PAGES + 1)):
        keys = [(c, g, p) for c in maps for g, _ in GENRES for p in pages]
        if not keys:
            break
        results, err = _fetch_pages(keys, date_s, workers, confirming)
        if err:
            return None, err
        if any(limited(resp) for resp in results.values()):
            return None, 'rate limited'
        for country in list(maps):
            err = _parse_region(maps[country], [k for k in keys if k[0] == country], results)
            if err:
                errors.append(err)
                del maps[country]
    return maps or None, '; '.join(errors)


def _parse_region(group, keys, results):
    import serve
    for key in keys:
        country, genre, page = key
        resp = results.get(key)
        if not isinstance(resp, dict) or resp.get('code') != 10000:
            return 'invalid list response %s/%s p%s' % key
        items = resp.get('rankInfo')
        if (str(resp.get('maxPage')) != str(MAX_PAGES)
                or not isinstance(items, list) or len(items) != PAGE_SIZE):
            return 'incomplete list %s/%s p%s' % key
        # 游戏排名只取游戏榜。应用排名随总榜返回，无需再请求一套分页。
        target, field = ('total', 'rank_a') if genre == '36' else ('game', 'rank_b')
        ranks = group[target]
        excluded = group.setdefault('game_excluded', {}) if target == 'game' else {}
        for expected, item in enumerate(items, (page - 1) * PAGE_SIZE + 1):
            aid = str(item.get('app_id') or '').strip() if isinstance(item, dict) else ''
            if (not aid.isascii() or not aid.isdigit() or len(aid) > 12 or aid.startswith('0')
                    or aid in ranks or aid in excluded):
                return 'invalid list entry %s/%s p%s' % key
            secondary = item.get('rank_b')
            # 七麦偶尔将非游戏混入游戏榜，rank_b 此时是应用榜的名次。
            # 仅将可核实的未收录应用计入页码完整性检查，绝不作为游戏排名。
            if target == 'game' and isinstance(secondary, dict) and secondary.get('genre') == '应用':
                value = _rank_value(secondary)
                if (_rank_value(item.get('index')) != expected or not _app_genre_id(item.get('genre_sub_id'))
                        or not value or value > PAGE_SIZE * MAX_PAGES
                        or any(serve.appid_for(g['id'], country) == aid for g in serve.GAMES)):
                    return 'invalid list entry %s/%s p%s' % key
                excluded[aid] = expected
                continue
            if _rank_value(item.get(field)) != expected:
                return 'invalid list entry %s/%s p%s' % key
            ranks[aid] = expected
            if genre == '36' and isinstance(secondary, dict) and secondary.get('genre') == '应用':
                value = _rank_value(secondary)
                if value and value <= expected:
                    group['app'][aid] = value
                    detail = item.get('rank_c')
                    sid = _app_genre_id(item.get('genre_sub_id'))
                    label = detail.get('genre') if isinstance(detail, dict) else None
                    rank = _rank_value(detail)
                    if sid and isinstance(label, str) and label and rank and rank <= value:
                        group['app_genre'][aid] = (sid, label, rank)
    return ''


def region_signatures(data):
    pairs = pairs_from_data(data)
    result = {}
    for c, group in data.get('countries', {}).items():
        partial = any(g.get('rank_status') for g in group['games'] if g.get('appid'))
        result[c] = ('partial-' if partial else '') + pairs_signature(
            {k:v for k,v in pairs.items() if k[0] == c})
    return result


def pairs_from_maps(maps):
    """按条目类型生成 (country, appid) -> (总榜, 游戏榜或应用榜)。"""
    import serve
    pairs = {}
    for country, cm in maps.items():
        total = cm.get('total') or {}
        for g in serve.GAMES:
            rid = serve.appid_for(g['id'], country)
            if not rid:
                continue
            category = cm.get(g.get('kind', 'game')) or {}
            pairs[(country, str(rid))] = (total.get(str(rid)), category.get(str(rid)))
    return pairs


def trend_ranks(g):
    """只返回本次观测到的榜单。应用未进入总榜时无法推断其应用榜排名。"""
    is_app = g.get('kind') == 'app'
    ranks = {'36': None} if is_app else {'36': None, '6014': None}
    genre = g.get('app_genre') if is_app else None
    sid = _app_genre_id(genre.get('id')) if isinstance(genre, dict) else None
    for col, val in zip(g.get('cols') or [], g.get('rank') or []):
        if isinstance(col, str) and col.startswith('总榜'):
            ranks['36'] = val
        elif col == '游戏' and not is_app:
            ranks['6014'] = val
        elif col == '应用' and is_app and val is not None:
            ranks['5000'] = val
        elif sid and col == genre.get('name') and val is not None:
            ranks[sid] = val
    return ranks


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
            ranks = trend_ranks(g)
            category = '5000' if g.get('kind') == 'app' else '6014'
            pairs[(str(country), rid)] = (ranks['36'], ranks.get(category))
    return pairs


def pairs_signature(pairs):
    rows = [[country, appid, vals[0], vals[1]]
            for (country, appid), vals in sorted(pairs.items())]
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()


def data_rank_sig(data):
    if not has_ranks(data):
        return ''
    sig = pairs_signature(pairs_from_data(data))
    # 数字相同的旧缓存也需要刷新，才能解除“未更新”标记。
    partial = any(g.get('rank_status') for group in data.get('countries', {}).values()
                  for g in group['games'] if g.get('appid'))
    return 'partial-' + sig if partial else sig


def apply_rank_maps(data, maps, now_ts=None, now_str=None):
    """用整榜映射更新总榜和对应分类榜排名，保留其余字段。"""
    import serve
    new = json.loads(json.dumps(data, ensure_ascii=False))
    new['countries'] = new.get('countries') or {}

    def update_game(g, country):
        rid = str(g.get('appid') or '')
        if not rid:
            return
        cm = maps.get(country) or {}
        total_map = cm.get('total') or {}
        kind = g.get('kind', 'game')
        category = '应用' if kind == 'app' else '游戏'
        total = total_map.get(rid)
        secondary = (cm.get(kind) or {}).get(rid)
        cols = list(g.get('cols') or [])
        vals = list(g.get('rank') or [])
        if len(vals) < len(cols):
            vals.extend([None] * (len(cols) - len(vals)))
        elif len(vals) > len(cols):
            vals = vals[:len(cols)]
        has_category_col = False
        has_total_col = False
        # 仅用当轮整榜明确返回且与快照列匹配的细分类补点，避免沿用旧名次。
        g.pop('app_genre', None)
        genre = (cm.get('app_genre') or {}).get(rid) if kind == 'app' else None
        for i, col in enumerate(cols):
            if col == category:
                vals[i] = secondary
                has_category_col = True
            elif isinstance(col, str) and col.startswith('总榜'):
                vals[i] = total
                has_total_col = True
            elif genre and col == genre[1]:
                vals[i] = genre[2]
                g['app_genre'] = {'id': genre[0], 'name': col}
            elif kind == 'app':
                vals[i] = None
        if not has_category_col and secondary is not None:
            cols.append(category)
            vals.append(secondary)
        if not has_total_col and total is not None:
            cols.append('总榜(iOS10)')
            vals.append(total)
        g['cols'] = cols
        g['rank'] = vals
        g.pop('rank_status', None)

    if not maps or set(maps) - set(serve.COUNTRIES):
        raise ValueError('无有效地区')
    new['region_ts'] = {c:(new.get('region_ts') or {}).get(c, data['fetched_ts']) for c in new['countries']}
    for country in maps:
        cobj = new['countries'].get(country)
        if not isinstance(cobj, dict):
            raise ValueError('缺少地区快照 ' + country)
        for field in ('total', 'game'):
            ranks = maps.get(country, {}).get(field)
            excluded = maps.get(country, {}).get('game_excluded', {}) if field == 'game' else {}
            if (not isinstance(ranks, dict) or not ranks or not isinstance(excluded, dict)
                    or ranks.keys() & excluded.keys()
                    or len(ranks) + len(excluded) != MAX_PAGES * PAGE_SIZE
                    or set(ranks.values()).union(excluded.values()) != set(range(1, MAX_PAGES * PAGE_SIZE + 1))):
                raise ValueError('地区榜单不完整 ' + country + '/' + field)
        for g in cobj['games']:
            update_game(g, country)
    if 'cn' in new['countries']:
        new['devices'] = {'iphone': {'games': new['countries']['cn'].get('games') or []}}

    now_ts = float(now_ts if now_ts is not None else time.time())
    new['region_ts'].update(dict.fromkeys(maps, now_ts))
    new.pop('published_ts', None)
    new['fetched_ts'] = now_ts
    new['fetched_at'] = now_str or datetime.fromtimestamp(now_ts, serve.TZ8).strftime('%Y-%m-%d %H:%M:%S')
    new['duration_ms'] = 0
    entries = [g for group in new['countries'].values() for g in group['games'] if g.get('appid')]
    new['need_rank'] = len(entries)
    new['ok_rank'] = sum(not g.get('rank_status') for g in entries)
    for key in ('stale', 'error', 'refreshing', 'offline'):
        new.pop(key, None)
    return new


def refresh_render_data(maps, base_url=None, timeout=(5, 30), *, observed_at=None):
    """用整榜映射生成新的 data.json 并上传到 Render 的增量接口。"""
    import requests
    import serve
    base = (base_url or os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
    observed_at = time.time() if observed_at is None else observed_at
    try:
        r = requests.get(base + '/live/data.json?ts=%d' % int(time.time()), timeout=(5, 20))
        r.raise_for_status()
        current = r.json()
    except Exception as exc:
        raise RuntimeError('读取线上榜单失败: %s' % str(exc)[:160])
    if not has_ranks(current) or not is_timestamp(current.get('fetched_ts')):
        raise RuntimeError('线上榜单数据无效')
    if current['fetched_ts'] >= observed_at:
        raise StaleProbe('线上快照已更新')
    expected = pairs_from_maps(maps)
    previous = pairs_from_data(current)
    configured = {(c, str(rid)) for c in serve.COUNTRIES for g in serve.GAMES
                  if (rid := serve.appid_for(g['id'], c))}
    if previous.keys() != configured:
        raise RuntimeError('线上游戏配置不一致，需要全量构建')
    new = apply_rank_maps(current, maps, now_ts=observed_at)
    expected = {**previous, **expected}
    if not has_ranks(new) or not any(a or b for a, b in expected.values()) or pairs_from_data(new) != expected:
        raise RuntimeError('整榜结果与快照不匹配')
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
    if result.get('complete') is False or result.get('files') != 1 + len(expected_trends(new)):
        raise RuntimeError('增量上传后趋势不完整，需要全量恢复')
    return new, result
