# -*- coding: utf-8 -*-
"""二游畅销榜。普通请求优先读快照，过期时后台刷新。可用 --offline 仅查看本地数据。"""
import gzip
import http.client
import hashlib
import hmac
import io
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import webbrowser
import zlib
from functools import lru_cache, wraps
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone, date

import requests
from requests.adapters import HTTPAdapter
import base64
import pickups
import updates_source as UPDATES
import owner_stats
import crawl_health as health
from rank_list import data_rank_sig, trend_ranks, region_signatures
from rank_io import (expected_trends, ARCHIVE_NAME, MAX_UPLOAD, RETIRED_IDS, STATIC_DIR, TREND_NAME, atomic_write_bytes, atomic_write_json, has_ranks,
                     is_timestamp, json_bytes, load_cookie, pickup_view, render_index)

TZ8 = timezone(timedelta(hours=8))
LOG = logging.getLogger(__name__)
OFFLINE = '--offline' in sys.argv or os.environ.get('GACHARANK_OFFLINE') == '1'


def now_bj():
    return datetime.now(TZ8)


BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, 'games.json'), encoding='utf-8') as _f:
    GAMES = json.load(_f)
PRIMARY_COUNTRY = {str(g['id']): (g.get('primary') or 'cn') for g in GAMES}
OWNER = owner_stats.Auth(os.environ.pop('OWNER_AUTH', ''))
STATS = owner_stats.Traffic(GAMES)
STATS_KEY = os.environ.pop('STATS_DEPLOY_KEY', '')
COUNTRIES = ('cn', 'jp', 'kr', 'tw', 'us')
try:
    with open(os.path.join(BASE, 'country_appids.json'), encoding='utf-8') as _f:
        COUNTRY_APPIDS = json.load(_f)
except Exception:
    COUNTRY_APPIDS = {}


def appid_for(game_id, country):
    """返回某款游戏在指定地区的 App Store 编号；没有对应地区版本时返回 None。"""
    gid = str(game_id)
    m = COUNTRY_APPIDS.get(gid) or {}
    val = m.get(country)
    if val:
        return str(val)
    if country == PRIMARY_COUNTRY.get(gid, 'cn'):
        return gid
    return None


COOKIE = '' if OFFLINE else load_cookie()
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36'
HEADERS = {
    'Accept': 'application/json, text/plain, */*',
    'Origin': 'https://www.qimai.cn',
    'Referer': 'https://www.qimai.cn/',
    'User-Agent': UA,
    'Cookie': COOKIE,
}
DEVICES = ('iphone',)
META_TTL = 6 * 3600     # appinfo（更新时间等）6 小时内复用并持久缓存到磁盘
META_CACHE_FILE = os.path.join(BASE, 'meta_cache.json')
DATA_CACHE_FILE = os.path.join(BASE, 'live_cache.json')
CACHE_TTL = 20          # 后台预热刷新间隔（秒）；普通请求永远直接返回内存快照
MIN_FORCE_INTERVAL = 2  # 强制刷新最小间隔
WARM_CHECK_INTERVAL = 3 # 后台预热线程检查间隔
WORKERS = 40            # 并发数（配合长连接复用，164 个请求约 0.5~1 秒）
REQ_TIMEOUT = (2.2, 2.2)   # 连接/读取超时，避免单条慢请求拖垮整页首屏
PORT_START = 8788

# 全局长连接会话：复用 TLS 连接，避免每次请求重新握手（这是此前 2~3 秒耗时的主因）
SESSION = requests.Session()
_adapter = HTTPAdapter(pool_connections=WORKERS + 8, pool_maxsize=WORKERS + 8, max_retries=0)
SESSION.mount('https://', _adapter)
SESSION.mount('http://', _adapter)
SESSION.headers.update(HEADERS)

# 公共静态源会话（GitHub Pages 等）：复用连接且绝不携带七麦 Cookie / Origin / Referer
PUBLIC_SESSION = requests.Session()
_pub_adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
PUBLIC_SESSION.mount('https://', _pub_adapter)
PUBLIC_SESSION.mount('http://', _pub_adapter)


def sign(items):
    """调 Node 签名器生成带 analysis 的完整七麦 API URL 列表"""
    if not COOKIE:
        raise RuntimeError('未配置数据源凭据')
    inp = json.dumps(items, ensure_ascii=False)
    p = subprocess.run(
        ['node', os.path.join(BASE, 'qimai_sign.js'), BASE],
        input=inp, capture_output=True, text=True, encoding='utf-8', timeout=60,
        creationflags=(getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0),
    )
    if p.returncode != 0:
        raise RuntimeError('数据源请求准备失败，请检查 Node.js 和本地配置')
    urls = json.loads(p.stdout)['urls']
    if not isinstance(urls, list) or len(urls) != len(items):
        raise RuntimeError('数据源请求数量不符')
    return urls


def http_get_json(url, timeout=None):
    if not health.gate.reserve(url):
        return health.LIMITED.copy()
    try:
        r = SESSION.get(url, timeout=timeout or REQ_TIMEOUT, allow_redirects=False)
        if r.status_code == 429:
            health.gate.trip()
            return health.LIMITED.copy()
        if r.status_code != 200:
            return {'code': -1, 'msg': 'HTTP %s' % r.status_code}
        data = r.json()
        if isinstance(data, dict):
            if health.limited(data):
                health.gate.trip()
                return health.LIMITED.copy()
            return data
    except (requests.RequestException, ValueError):
        pass
    return {'code': -1, 'msg': '数据源无响应或返回格式错误'}


def parse_rank(resp):
    """从 /app/rank 响应里解析【畅销】这一行，返回 (cols, values)"""
    if not isinstance(resp, dict) or resp.get('code') != 10000:
        return None, None
    rt = resp.get('realTimeRank') or []
    if not isinstance(rt, list) or len(rt) < 2 or not isinstance(rt[0], list) or len(rt[0]) < 2:
        return None, None
    cols = rt[0][1:]
    if not all(isinstance(col, str) for col in cols):
        return None, None
    row = None
    for r in rt[1:]:
        if isinstance(r, list) and r and r[0] == '畅销':
            row = r
            break
    if row is None:
        return cols, [None] * len(cols)
    vals = [_rank_val(x.get('ranking')) if isinstance(x, dict) else None for x in row[1:1 + len(cols)]]
    while len(vals) < len(cols):
        vals.append(None)
    return cols, vals


def parse_appinfo(resp):
    if not isinstance(resp, dict) or resp.get('code') != 10000:
        return None
    ai = resp.get('appInfo') or {}
    if not isinstance(ai, dict) or not ai:
        return None
    snap = ''
    art = ai.get('appRealTimeRanks') or {}
    if isinstance(art, dict):
        rk = art.get('rank')
        if isinstance(rk, dict):
            snap = rk.get('time') or ''
    return {
        'appname': ai.get('appname') or '',
        'publisher': ai.get('publisher') or '',
        'subtitle': ai.get('subtitle') or '',
        'genre': (ai['genre'].get('name') or '') if isinstance(ai.get('genre'), dict) else '',
        'version': ai.get('version') or '',
        'release': ai.get('releaseTime') or '',
        'url': ai.get('appstore_url') or '',
        'icon': ai.get('icon') or '',
        'snap': str(snap),
    }


def _has_retired_games(data):
    groups = [data['devices']['iphone'], *data.get('countries', {}).values()]
    return any(str(g['id']) in RETIRED_IDS for group in groups for g in group['games'])


def _active_snapshot(data):
    """从旧快照中过滤已移出的条目，同时保留原始文件及历史趋势。"""
    if not _has_retired_games(data):
        return data

    def filtered(group):
        return dict(group, games=[g for g in group['games'] if str(g['id']) not in RETIRED_IDS])

    countries = {code: filtered(group) for code, group in data.get('countries', {}).items()}
    iphone = filtered(data['devices']['iphone'])
    out = dict(data, countries=countries, devices=dict(data['devices'], iphone=iphone))
    out['total'] = len(iphone['games'])
    if countries:
        tracked = [g for group in countries.values() for g in group['games'] if g.get('appid')]
        out['need_rank'] = len(tracked)
        out['ok_rank'] = sum(not g.get('rank_status') for g in tracked)
    return out


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = None          # 最近一次完整结果
        self.meta = {}            # appid -> appinfo 精简字段
        self.meta_ts = 0
        self.snapshot = ''
        self.refreshing = False
        self.retry_after = 0
        self.failures = 0
        self.error = ''
        self._done = threading.Event()
        self._done.set()
        valid_ids = set(PRIMARY_COUNTRY)
        try:
            with open(META_CACHE_FILE, encoding='utf-8') as f:
                raw = json.load(f)
            cache_meta = raw.get('meta') if isinstance(raw, dict) else None
            if isinstance(cache_meta, dict):
                self.meta = {k: v for k, v in cache_meta.items() if k in valid_ids and isinstance(v, dict)}
                self.meta_ts = raw['ts'] if is_timestamp(raw.get('ts')) else 0
        except Exception:
            pass
        # 无本地缓存时仍能从静态发布目录启动。保留原抓取时间。
        for path in (Path(DATA_CACHE_FILE), STATIC_DIR / 'data.json'):
            try:
                raw = json.loads(path.read_bytes())
                if (has_ranks(raw) and is_timestamp(raw.get('fetched_ts'))
                        and (self.data is None or raw['fetched_ts'] > self.data['fetched_ts'])):
                    current = _active_snapshot(raw)
                    if not has_ranks(current):
                        continue
                    self.data = current
                    self.snapshot = raw.get('snapshot') or ''
            except (OSError, ValueError):
                continue

    def save_meta(self):
        try:
            atomic_write_json(META_CACHE_FILE, {'ts': self.meta_ts, 'meta': self.meta})
        except (OSError, ValueError) as exc:
            LOG.warning('无法保存应用信息 (%s)', type(exc).__name__)

    def save_data(self, data):
        try:
            atomic_write_json(DATA_CACHE_FILE, data)
        except (OSError, ValueError) as exc:
            LOG.warning('无法保存榜单缓存 (%s)', type(exc).__name__)

    # ---------- 实时抓取 ----------
    def refresh(self, *, update_dates=True, for_build=False):
        t0 = time.monotonic()
        now = time.time()
        with self.lock:
            cur_meta = dict(self.meta)
            cur_meta_ts = self.meta_ts
            prev_data = self.data
        full_meta = (not cur_meta) or (now - cur_meta_ts > META_TTL)
        need_meta_ids = {str(g['id']) for g in GAMES} if full_meta else {str(g['id']) for g in GAMES if str(g['id']) not in cur_meta}
        need_meta = bool(need_meta_ids)

        items, keys = [], []
        for g in GAMES:
            aid = g['id']
            if str(aid) in need_meta_ids:
                mcountry = PRIMARY_COUNTRY.get(str(aid), 'cn')
                items.append({'path': '/app/appinfo', 'params': {'appid': appid_for(aid, mcountry) or aid, 'country': mcountry}})
                keys.append(('info', aid))
            for country in COUNTRIES:
                rid = appid_for(aid, country)
                if not rid:
                    continue
                for dev in DEVICES:
                    items.append({'path': '/app/rank', 'params': {'appid': rid, 'country': country, 'device': dev}})
                    keys.append(('rank:' + country + ':' + dev, aid))

        results = {}
        url_list = sign(items)
        with ThreadPoolExecutor(max_workers=12 if for_build else WORKERS) as ex:
            fmap = {ex.submit(health.call, 'build' if for_build else 'other', item['params']['country'],
                              http_get_json, u): k for u, k, item in zip(url_list, keys, items)}
            for f in as_completed(fmap):
                results[fmap[f]] = f.result()

            # 静态构建允许慢请求结束后再补抓一批；交互刷新仍限制等待时间。
            bad = [k for k, v in results.items()
                   if not isinstance(v, dict) or v.get('code') != 10000
                   or (k[0].startswith('rank:') and parse_rank(v)[0] is None)]
            limited = any(health.limited(v) for v in results.values())
            can_retry = len(bad) <= WORKERS if for_build else time.monotonic() - t0 < 3.5
            if bad and not limited and can_retry:
                requests_by_key = dict(zip(keys, items))
                try:
                    retry_urls = sign([requests_by_key[k] for k in bad])
                except Exception as exc:
                    LOG.warning('无法准备补抓请求 (%s)', type(exc).__name__)
                    retry_urls = []
                timeout = (3.0, 4.0) if for_build else (1.2, 1.2)
                rfmap = {ex.submit(health.call, 'retry', requests_by_key[k]['params']['country'],
                                   http_get_json, u, timeout): k for u, k in zip(retry_urls, bad)}
                for f in as_completed(rfmap):
                    results[rfmap[f]] = f.result()

        new_meta = {}
        meta_ok = 0
        if need_meta:
            for g in GAMES:
                aid = g['id']
                if str(aid) not in need_meta_ids:
                    continue
                m = parse_appinfo(results.get(('info', aid)))
                if m:
                    new_meta[aid] = m
                    meta_ok += 1
            if new_meta:
                # 保留原有字段（个别失败时沿用旧值）；仅全量刷新时才重置 meta_ts，避免单个缺失拖延全量过期
                merged = dict(cur_meta)
                merged.update(new_meta)
                with self.lock:
                    self.meta = merged
                    if full_meta:
                        self.meta_ts = now
                self.save_meta()
                meta = merged
            else:
                meta = cur_meta
        else:
            meta = cur_meta
        if update_dates:
            UPDATES.ensure_updates(GAMES)

        snap = max((str(m.get('snap') or '') for m in meta.values()), default='')
        if snap:
            self.snapshot = snap

        prev_map = {}
        if prev_data:
            cs_prev = prev_data.get('countries') or {}
            for c_prev in COUNTRIES:
                for pg in (cs_prev.get(c_prev) or {}).get('games') or []:
                    prev_map[(c_prev, str(pg.get('id')))] = pg
            for dev_prev in DEVICES:
                for pg in ((prev_data.get('devices') or {}).get(dev_prev) or {}).get('games') or []:
                    prev_map.setdefault(('cn', str(pg.get('id'))), pg)

        countries = {}
        ok_count = 0
        need_rank = 0
        for country in COUNTRIES:
            arr = []
            for g in GAMES:
                aid = g['id']
                rid = appid_for(aid, country) or ''
                if g.get('kind') == 'app' and not rid:
                    continue
                m = meta.get(aid) or {}
                upd = UPDATES.get_update(aid, country) or {}
                cols, vals = None, None
                rank_status = ''
                for dev in DEVICES:
                    if not rid:
                        cols, vals = [], []
                        continue
                    need_rank += 1
                    cols, vals = parse_rank(results.get(('rank:' + country + ':' + dev, aid)))
                    if cols is not None:
                        ok_count += 1
                    else:
                        prev = prev_map.get((country, str(aid)))
                        if prev and prev.get('appid') == rid and prev.get('cols'):
                            cols = prev.get('cols')
                            vals = prev.get('rank')
                            rank_status = 'cached'
                        else:
                            cols, vals = [], []
                            rank_status = 'unavailable'
                arr.append({
                    'id': aid,
                    **({'kind': 'app'} if g.get('kind') == 'app' else {}),
                    'appid': rid,
                    'name': g['name'],
                    'appname': m.get('appname') or g['name'],
                    'publisher': m.get('publisher') or '',
                    'subtitle': m.get('subtitle') or '',
                    'genre': m.get('genre') or '',
                    'version': m.get('version') or '',
                    'update_date': upd.get('latest') or m.get('version') or '',
                    'release': m.get('release') or '',
                    'url': ('https://apps.apple.com/%s/app/id%s' % (country, rid)) if rid else '',
                    'icon': m.get('icon') or '',
                    'cols': cols,
                    'rank': vals,
                    **({'rank_status': rank_status} if rank_status else {}),
                })
            countries[country] = {'games': arr}
        devices = {'iphone': {'games': countries['cn']['games']}}

        finished = time.time()
        data = {
            'ok': True,
            'fetched_at': datetime.fromtimestamp(finished, TZ8).strftime('%Y-%m-%d %H:%M:%S'),
            'fetched_ts': finished,
            'duration_ms': int((time.monotonic() - t0) * 1000),
            'snapshot': self.snapshot,
            'total': len(GAMES),
            'ok_rank': ok_count,
            'need_rank': need_rank,
            'meta_fetched': bool(need_meta),
            'meta_ok': meta_ok,
            'devices': devices,
            'countries': countries,
        }
        return data

    # ---------- 快照读取与后台预热 ----------
    def _claim_refresh(self, previous):
        with self.lock:
            if self.refreshing or previous is not self.data or time.monotonic() < self.retry_after:
                return False
            self.refreshing = True
            # 每轮独立的事件，避免上一轮的通知唤醒下一轮的等待者。
            self._done = threading.Event()
            return True

    def _finish_refresh(self, error=''):
        with self.lock:
            self.refreshing = False
            self.error = error
            self.failures = min(self.failures + 1, 6) if error else 0
            self.retry_after = time.monotonic() + min(120, 3 * 2 ** (self.failures - 1)) if error else 0
            self._done.set()

    def _refresh_once(self):
        error = ''
        try:
            newdata = self.refresh()
            if not newdata.get('ok_rank') or not has_ranks(newdata):
                error = '本次没有取得有效排名'
                return False
            with self.lock:
                self.data = newdata
            self.save_data(newdata)
            return True
        except Exception as exc:
            LOG.warning('刷新榜单失败 (%s)', type(exc).__name__)
            error = '暂时无法刷新榜单'
            return False
        finally:
            self._finish_refresh(error)

    def kick_refresh(self):
        if not COOKIE or not self._claim_refresh(self.data):
            return False
        try:
            threading.Thread(target=self._refresh_once, daemon=True).start()
        except RuntimeError:
            self._finish_refresh('无法启动刷新任务')
            return False
        return True

    def _result(self, cached=True):
        with self.lock:
            data, refreshing, error = self.data, self.refreshing, self.error
        if not data:
            return {'ok': False, 'error': error or ('刷新超时，请稍后重试' if refreshing else '暂无可用快照')}
        age = max(0, int((time.time() - data['fetched_ts']) * 1000))
        out = dict(data, cached=cached, age_ms=age, refreshing=refreshing)
        if OFFLINE:
            out['offline'] = True
        if error or OFFLINE or not COOKIE:
            out.update(stale=True, error=error or '当前使用本地快照')
        return out

    def get(self, force=False):
        """有快照则立即返回，首启或手动刷新时共享同一轮抓取。"""
        with self.lock:
            data, refreshing, done = self.data, self.refreshing, self._done
        if not COOKIE:
            return self._result()
        if data is not None:
            age = time.time() - data['fetched_ts']
            if not force:
                if age >= CACHE_TTL and not refreshing:
                    self.kick_refresh()
                return self._result()
            if age < MIN_FORCE_INTERVAL:
                return self._result()
        if not refreshing:
            if self._claim_refresh(data):
                refreshed = self._refresh_once()
                return self._result(cached=not refreshed)
            with self.lock:
                done = self._done
        done.wait(timeout=10)
        return self._result()


def warm_loop(store):
    """后台预热：磁盘/内存里快照过期就立刻异步抓一次，页面打开无需等待"""
    while True:
        try:
            with store.lock:
                data = store.data
                refreshing = store.refreshing
            age = (time.time() - data['fetched_ts']) if data is not None else 1e9
            if age >= CACHE_TTL and not refreshing:
                store.kick_refresh()
        except Exception:
            pass
        time.sleep(WARM_CHECK_INTERVAL)


STORE = Store()

# Render 等云平台：前端静态数据直接取 GitHub Pages 定时构建产物，避免云主机回源七麦被拦截与冷启动等待
STATIC_DATA_BASE = (os.environ.get('STATIC_DATA_BASE') or 'https://anchorfly.github.io/gachaRank/').strip()
if not STATIC_DATA_BASE.endswith('/'):
    STATIC_DATA_BASE += '/'


_ASSET_VERSIONS = {}
_ASSET_VERSIONS_LOCK = threading.Lock()


def image_asset_versions():
    """up 文件与内嵌头像的内容哈希：既是图片地址的版本号，也决定页面缓存是否更新。"""
    versions = {}
    try:
        entries = list(os.scandir(os.path.join(BASE, 'up')))
    except OSError:
        entries = []
    seen = set()
    with _ASSET_VERSIONS_LOCK:
        for entry in entries:
            name = entry.name
            if not name.endswith('.png'):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            seen.add(name)
            old = _ASSET_VERSIONS.get(name)
            if old and old[0] == st.st_mtime_ns and old[1] == st.st_size:
                versions[name] = old[2]
                continue
            try:
                with open(entry.path, 'rb') as f:
                    digest = _digest(f.read())
            except OSError:
                continue
            _ASSET_VERSIONS[name] = (st.st_mtime_ns, st.st_size, digest)
            versions[name] = digest
        for name in list(_ASSET_VERSIONS):
            if name not in seen:
                del _ASSET_VERSIONS[name]
    for name, encoded in (pickups.CURRENT.get('images') or {}).items():
        versions[name] = _digest(base64.b64decode(encoded))
    return versions


@lru_cache(maxsize=4)
def _public_index_html(personal, assets):
    return render_index(personal=personal, versions=dict(assets)).encode('utf-8')


def public_index_html(*, personal=False):
    return _public_index_html(personal, tuple(sorted(image_asset_versions().items())))


@lru_cache(maxsize=1)
def pickup_packet():
    view = pickup_view()
    return view['version'], json_bytes(view)


def publish_pickups():
    UPDATES.reload_pickups()
    pickup_packet.cache_clear()
    _public_index_html.cache_clear()


# ---------------- 云端实时快照（由 GitHub Actions / 本地刷新进程上传） ----------------
TREND_DAYS_AGO = {'week': 6, 'month': 29, '3m': 91, 'year': 364}
TREND_RANGES = tuple(TREND_DAYS_AGO)
LIVE_FILES = {}
LIVE_META = {'ts': 0, 'data_fetched_at': '', 'count': 0}
LIVE_LOCK = threading.Lock()
HOURLY_WAKE = threading.Event()
_LIVE_API_CACHE = {}
_STATIC_API_CACHE = {}
_STATIC_LOCK = threading.Lock()
STATIC_DATA_FALLBACK_TTL = 15
INGEST_KEY = hashlib.sha256(COOKIE.encode('utf-8')).hexdigest() if COOKIE else ''
LIVE_SNAPSHOT_FILE = os.path.join(tempfile.gettempdir(), 'gacharank_live_snapshot.tar.gz')
LIVE_RANK_FILE = os.path.join(tempfile.gettempdir(), 'gacharank_live_rank.json')
LIVE_TREND_OVERRIDE_DIR = os.path.join(tempfile.gettempdir(), 'gacharank_live_trend_overrides')
MAX_UNPACKED = 48 * 1024 * 1024


def _valid_trend(data, name):
    match = TREND_NAME.fullmatch(name)
    if (not match or not isinstance(data, dict) or data.get('ok') is not True
            or not isinstance(data.get('series'), list)
            or (str(data.get('game_id')), data.get('country'), data.get('range')) != match.groups()):
        return False
    for series in data['series']:
        if not isinstance(series, dict) or not isinstance(series.get('points'), list):
            return False
        for point in series['points']:
            if (not isinstance(point, list) or len(point) != 2 or type(point[0]) is not int
                    or not 0 < point[0] < 253402214400000
                    or (point[1] is not None and (type(point[1]) is not int or point[1] < 1))):
                return False
    return True


def _extract_live_bundle(body):
    # 先限制整个解压流，连同跳过的成员和 tar 元数据一起计入限额。
    with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
        raw = stream.read(MAX_UNPACKED + 1)
    if len(raw) > MAX_UNPACKED:
        raise ValueError('snapshot too large')
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as tf:
        for i, member in enumerate(tf):
            if i >= 2000 or member.size > 8 * 1024 * 1024 or member.size < 0 or member.sparse is not None:
                raise ValueError('invalid snapshot size')
            if not member.isfile():
                continue
            name = member.name
            while name.startswith('./'):
                name = name[2:]
            if name != 'data.json' and not (name.startswith('trends/') and TREND_NAME.fullmatch(name[7:])):
                continue
            if name in files:
                raise ValueError('duplicate file')
            with tf.extractfile(member) as f:
                files[name] = f.read()
            if name != 'data.json' and not _valid_trend(json.loads(files[name]), name[7:]):
                raise ValueError('invalid trend')
    if 'data.json' not in files:
        raise ValueError('missing data.json')
    data = json.loads(files['data.json'])
    if not has_ranks(data) or not is_timestamp(data.get('fetched_ts')):
        raise ValueError('invalid data.json')
    return files, data


def _clear_live_rank_overrides():
    try:
        os.remove(LIVE_RANK_FILE)
    except OSError:
        pass
    try:
        shutil.rmtree(LIVE_TREND_OVERRIDE_DIR)
    except OSError:
        pass


def _rank_state_by_country_id(data):
    state = {}
    for country, cobj in ((data or {}).get('countries') or {}).items():
        for g in (cobj or {}).get('games') or []:
            if not isinstance(g, dict):
                continue
            gid = str(g.get('id') or '')
            if not gid:
                continue
            rid = str(g.get('appid') or '')
            if not rid:
                continue
            state[(str(country), gid)] = (rid, trend_ranks(g))
    return state


def _pack_snapshot(files):
    """把榜单和所有趋势一次性落盘，进程中断后不会混用两次上传的数据。"""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz', compresslevel=1) as archive:
        for name, raw in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(raw)
            if archive.offset + 512 + ((member.size + 511) // 512) * 512 + 10240 > MAX_UNPACKED:
                raise ValueError('快照解压后过大')
            archive.addfile(member, io.BytesIO(raw))
    if buffer.tell() > MAX_UPLOAD:
        raise ValueError('快照压缩后过大')
    return buffer.getvalue()


def _save_live_snapshot(files):
    atomic_write_bytes(LIVE_SNAPSHOT_FILE, _pack_snapshot(files))


def _patch_trend(obj, rng, values, dt):
    """按北京时间合并一条观测。同小时取最新，日榜保留当日最高名次。"""
    now_ms = int(dt.timestamp() * 1000)
    midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    today_ms = int(midnight.timestamp() * 1000)
    hourly = rng == 'hourly'
    floor = midnight - timedelta(days=91 if hourly else TREND_DAYS_AGO[rng])
    floor_ms = int(floor.timestamp() * 1000)
    series = {str(s.get('id')): s for s in obj['series']}
    touched = False
    for sid, val in values.items():
        if sid not in series:
            name = {'36': '总榜', '6014': '游戏(总榜)', '5000': '应用(总榜)'}.get(sid)
            if val is None or not name:
                continue
            series[sid] = {'id': sid, 'name': name, 'points': []}
            obj['series'].append(series[sid])
        pts = series[sid]['points']
        if hourly:
            if pts and pts[-1][0] > now_ms:
                continue
            while pts and pts[-1][0] // 3600000 == now_ms // 3600000:
                pts.pop()
            pts.append([now_ms, val])
        elif pts and pts[-1][0] >= today_ms:
            if pts[-1][0] >= today_ms + 86400000:
                continue
            old = pts[-1][1]
            if val is None or (old is not None and old <= val):
                continue
            pts[-1][1] = val
        else:
            pts.append([today_ms, val])
        touched = True
    if not touched:
        return False
    for item in obj['series']:
        item['points'] = [pt for pt in item['points'] if pt[0] >= floor_ms]
    if hourly:
        obj['end'] = dt.date().isoformat()
        obj['start'] = max(obj.get('start') or obj['end'], floor.date().isoformat())
    else:
        obj.update(sdate=floor.date().isoformat(), edate=dt.date().isoformat())
    obj.update(fetched_at=dt.strftime('%Y-%m-%d %H:%M:%S'), empty_reason='')
    return True


def _update_live_trends(dt, state, changed_keys):
    """只处理变化游戏已有的趋势文件，不额外请求数据源。"""
    if not changed_keys:
        return {}
    updates = {}
    for country, gid in changed_keys:
        pair = state.get((country, gid))
        if not pair:
            continue
        rid, values = pair
        for rng in (*TREND_RANGES, 'hourly'):
            name = '%s_%s_%s.json' % (gid, country, rng)
            key = 'trends/' + name
            buf = LIVE_FILES.get(key)
            if not buf:
                continue
            obj = json.loads(buf)
            if obj.get('appid') and str(obj['appid']) != rid:
                continue
            if _patch_trend(obj, rng, values, dt) and _valid_trend(obj, name):
                updates[key] = json_bytes(obj)
    return updates


def _apply_live_rank_data(data, persist=True):
    """接收整榜增量更新：替换 data.json 并给变化游戏的趋势补点，保留原趋势文件。"""
    if (not isinstance(data, dict) or not has_ranks(data)
            or not is_timestamp(data.get('fetched_ts'))):
        raise ValueError('invalid rank data')
    packed = dict(data, cached=True, source='live_snapshot')
    encoded = json_bytes(packed)
    with LIVE_LOCK:
        if data['fetched_ts'] <= LIVE_META.get('fetched_ts', 0):
            raise ValueError('拒绝覆盖较新的快照')
        old_data = json.loads(LIVE_FILES['data.json']) if 'data.json' in LIVE_FILES else None
        current = _rank_state_by_country_id(data)
        if not current:
            raise ValueError('缺少地区榜单')
        dt = datetime.fromtimestamp(data['fetched_ts'], TZ8)
        changed = set(current)
        if old_data:
            prev = _rank_state_by_country_id(old_data)
            if prev.keys() != current.keys() or any(prev[k][0] != current[k][0] for k in prev):
                raise ValueError('增量快照不能改变游戏或地区配置')
            if datetime.fromtimestamp(old_data['fetched_ts'], TZ8).date() == dt.date():
                changed = {k for k in current if current[k] != prev[k]}
        if old_data:
            hours = data['fetched_ts'] // 3600 - old_data['fetched_ts'] // 3600
            if hours > 0:
                changed = set(current)
            observed = max(old_data['fetched_ts'], LIVE_META.get('hourly_ok_ts', 0),
                           LIVE_META.get('hourly_verified_ts', 0))
            if data['fetched_ts'] // 3600 - observed // 3600 >= 2 or old_data.get('hourly_gap'):
                packed['hourly_gap'] = True
                encoded = json_bytes(packed)
        # 未成功确认的地区保留原榜单和时间轴，不能在新小时补入旧排名。
        observed = data.get('region_ts')
        if isinstance(observed, dict):
            changed = {k for k in changed if observed.get(k[0]) == data['fetched_ts']}
        trend_updates = _update_live_trends(dt, current, changed)
        if persist:
            _save_live_snapshot({**LIVE_FILES, **trend_updates, 'data.json': encoded})
        LIVE_FILES['data.json'] = encoded
        LIVE_FILES.update(trend_updates)
        LIVE_META.update(ts=time.time(), data_fetched_at=data.get('fetched_at', ''),
                         count=len(LIVE_FILES), fetched_ts=data['fetched_ts'])
        _LIVE_API_CACHE.update(data=packed, body=encoded)
        expected = expected_trends(data)
        return dict(LIVE_META, complete=LIVE_FILES.keys() == expected | {'data.json'})


def _load_live_rank_overrides():
    """兼容旧版本分开落盘的增量。新版本统一写入 LIVE_SNAPSHOT_FILE。"""
    try:
        with open(LIVE_RANK_FILE, 'rb') as f:
            buf = f.read(MAX_UPLOAD + 1)
        data = json.loads(buf)
        if (len(buf) > MAX_UPLOAD or not isinstance(data, dict)
                or not has_ranks(data) or not is_timestamp(data.get('fetched_ts'))):
            raise ValueError('invalid persisted rank')
    except Exception:
        return
    with LIVE_LOCK:
        if data['fetched_ts'] <= LIVE_META.get('fetched_ts', 0):
            return
        packed = dict(data, cached=True, source='live_snapshot')
        encoded = json_bytes(packed)
        LIVE_FILES['data.json'] = encoded
        LIVE_META.update(ts=time.time(), data_fetched_at=data.get('fetched_at', ''),
                         count=len(LIVE_FILES), fetched_ts=data['fetched_ts'])
        _LIVE_API_CACHE.update(data=packed, body=encoded)
        try:
            names = sorted(os.listdir(LIVE_TREND_OVERRIDE_DIR))
        except OSError:
            names = []
        for fn in names:
            if not TREND_NAME.fullmatch(fn):
                continue
            fp = os.path.join(LIVE_TREND_OVERRIDE_DIR, fn)
            try:
                with open(fp, 'rb') as f:
                    tbuf = f.read()
                tobj = json.loads(tbuf)
                if not _valid_trend(tobj, fn):
                    continue
                LIVE_FILES['trends/' + fn] = tbuf
            except (OSError, ValueError, TypeError):
                continue
        LIVE_META['count'] = len(LIVE_FILES)


def _apply_live_bundle(body, persist=True, *, require_complete=False, restore=False):
    if not body or len(body) > MAX_UPLOAD:
        raise ValueError('invalid upload size')
    files, data = _extract_live_bundle(body)
    if _has_retired_games(data):
        raise ValueError('快照仍含已移出的游戏，等待新目录全量构建')
    if restore:
        configured = {(country, str(g['id'])): str(appid_for(g['id'], country))
                      for country in COUNTRIES for g in GAMES if appid_for(g['id'], country)}
        actual = {key: entry[0] for key, entry in _rank_state_by_country_id(data).items()}
        stamp = data.get('published_ts', data['fetched_ts'])
        if (not is_timestamp(stamp) or not is_timestamp(data.get('full_ts'))
                or not data['full_ts'] <= data['fetched_ts'] <= stamp + 60
                or stamp - data['full_ts'] > 26*3600 or not -60 <= time.time() - stamp <= 900
                or actual != configured):
            raise ValueError('备用快照过旧或游戏配置不符')
    if require_complete or restore:
        required = expected_trends(data)
        if not required or files.keys() != required | {'data.json'}:
            raise ValueError('incomplete snapshot')
    packed = dict(data, cached=True, source='live_snapshot')
    encoded = json_bytes(packed)
    with LIVE_LOCK:
        if restore and LIVE_FILES:
            return dict(LIVE_META)
        if data['fetched_ts'] < LIVE_META.get('fetched_ts', 0):
            raise ValueError('拒绝覆盖较新的快照')
        if persist:
            # 文件和内存按相同顺序提交，防止并发上传导致重启后回退。
            atomic_write_bytes(LIVE_SNAPSHOT_FILE, body)
            _clear_live_rank_overrides()
        LIVE_FILES.clear()
        LIVE_FILES.update(files)
        LIVE_META.clear()
        _LIVE_API_CACHE.pop('observations', None)
        HOURLY_WAKE.set()
        LIVE_META.update(ts=time.time(), data_fetched_at=data.get('fetched_at', ''),
                         count=len(files), fetched_ts=data['fetched_ts'])
        if restore:
            LIVE_META['restored_from_pages'] = True
        _LIVE_API_CACHE.update(data=packed, body=encoded)
        return dict(LIVE_META)


if os.environ.get('PORT') and not OFFLINE and os.path.isfile(LIVE_SNAPSHOT_FILE):
    try:
        with open(LIVE_SNAPSHOT_FILE, 'rb') as _f:
            _apply_live_bundle(_f.read(MAX_UPLOAD + 1), persist=False)
    except Exception as exc:
        LOG.warning('无法加载已存快照 (%s)', type(exc).__name__)
if os.environ.get('PORT') and not OFFLINE:
    _load_live_rank_overrides()


# ---------------- 小时级历史归档（GitHub history 分支） ----------------
HISTORY_DATA_BASE = (os.environ.get('HISTORY_DATA_BASE') or
                     'https://raw.githubusercontent.com/anchorfly/gachaRank/history/history/hourly/').strip()
if not HISTORY_DATA_BASE.endswith('/'):
    HISTORY_DATA_BASE += '/'
HISTORY_LOCAL_DIR = Path(BASE) / 'history' / 'hourly'
HISTORY_MANIFEST_TTL = 300
HISTORY_MONTH_TTL = 600
HISTORY_MANIFEST_CACHE = {'ts': 0, 'data': None}
HISTORY_FILE_CACHE = {}
HISTORY_LOCK = threading.Lock()


def _valid_archive_manifest(data):
    if not isinstance(data, dict) or data.get('ok') is not True or not isinstance(data.get('keys'), dict):
        return False
    for key, info in data['keys'].items():
        if not isinstance(info, dict) or not isinstance(info.get('months'), list) or not isinstance(info.get('min'), str):
            return False
        if not all(isinstance(m, str) and re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', m) for m in info['months']):
            return False
    return True


def _month_ts_bounds(month):
    y, m = map(int, month.split('-'))
    start = datetime(y, m, 1, tzinfo=TZ8)
    end = datetime(y + 1, 1, 1, tzinfo=TZ8) if m == 12 else datetime(y, m + 1, 1, tzinfo=TZ8)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _valid_history_month(data, name):
    match = ARCHIVE_NAME.fullmatch(name)
    if not match or not isinstance(data, dict) or data.get('ok') is not True:
        return False
    gid, country, month = match.groups()
    if (str(data.get('game_id')), data.get('country'), data.get('month')) != (gid, country, month):
        return False
    series = data.get('series')
    if not isinstance(series, list):
        return False
    lo, hi = _month_ts_bounds(month)
    for s in series:
        if not isinstance(s, dict) or not isinstance(s.get('points'), list):
            return False
        for point in s['points']:
            if (not isinstance(point, list) or len(point) != 2 or type(point[0]) is not int
                    or not lo <= point[0] < hi
                    or (point[1] is not None and (type(point[1]) is not int or point[1] < 1))):
                return False
    return True


def fetch_history_manifest(force=False):
    now = time.time()
    with HISTORY_LOCK:
        c = HISTORY_MANIFEST_CACHE
        ttl = HISTORY_MANIFEST_TTL if c.get('data') is not None else 60
        if not force and now - c.get('ts', 0) < ttl:
            return c.get('data')
    data = None
    try:
        fp = Path(HISTORY_LOCAL_DIR) / 'index.json'
        if fp.is_file():
            data = json.loads(fp.read_bytes())
    except (OSError, ValueError):
        data = None
    if data is None and not OFFLINE:
        try:
            r = PUBLIC_SESSION.get(HISTORY_DATA_BASE + 'index.json', timeout=(2.5, 8),
                                   headers={'Cache-Control': 'no-cache'})
            if r.status_code == 200:
                data = r.json()
        except (requests.RequestException, ValueError):
            data = None
    if not _valid_archive_manifest(data):
        data = None
    with HISTORY_LOCK:
        HISTORY_MANIFEST_CACHE.update(ts=time.time(), data=data)
    return data


def history_public_manifest():
    manifest = fetch_history_manifest()
    if not manifest:
        return {'ok': True, 'min_date': '', 'updated_at': '', 'keys': {}, 'available': False}
    return {'ok': True, 'available': True, 'min_date': manifest.get('min_date') or '',
            'updated_at': manifest.get('updated_at') or '', 'keys': manifest.get('keys') or {}}


def fetch_history_month(name, force=False):
    match = ARCHIVE_NAME.fullmatch(name)
    if not match:
        return None
    now = time.time()
    if not force:
        with HISTORY_LOCK:
            c = HISTORY_FILE_CACHE.get(name)
            if c and now - c['ts'] < HISTORY_MONTH_TTL:
                return c['data']
    data = None
    try:
        fp = Path(HISTORY_LOCAL_DIR) / name
        if fp.is_file():
            data = json.loads(fp.read_bytes())
    except (OSError, ValueError):
        data = None
    if data is None and not OFFLINE:
        try:
            r = PUBLIC_SESSION.get(HISTORY_DATA_BASE + name, timeout=(2.5, 8),
                                   headers={'Cache-Control': 'no-cache'})
            if r.status_code == 200:
                data = r.json()
        except (requests.RequestException, ValueError):
            data = None
    if not _valid_history_month(data, name):
        return None
    with HISTORY_LOCK:
        HISTORY_FILE_CACHE[name] = {'ts': time.time(), 'data': data}
        if len(HISTORY_FILE_CACHE) > 256:
            keep = sorted(HISTORY_FILE_CACHE.items(), key=lambda kv: kv[1].get('ts', 0))[-192:]
            HISTORY_FILE_CACHE.clear()
            HISTORY_FILE_CACHE.update(keep)
    return data


def _iter_months(start_d, end_d):
    cur = date(start_d.year, start_d.month, 1)
    while cur <= end_d:
        yield cur.strftime('%Y-%m')
        cur = date(cur.year + 1, 1, 1) if cur.month == 12 else date(cur.year, cur.month + 1, 1)


def _archived_months(gid, country, manifest):
    info = ((manifest or {}).get('keys') or {}).get(gid + '_' + country)
    if isinstance(info, dict) and isinstance(info.get('months'), list):
        return set(info['months'])
    # 本地开发或测试未生成清单时直接扫描本地归档目录。
    try:
        months = set()
        for fp in Path(HISTORY_LOCAL_DIR).glob('%s_%s_*.json' % (gid, country)):
            match = ARCHIVE_NAME.fullmatch(fp.name)
            if match:
                months.add(match.group(3))
        return months
    except OSError:
        return set()


def _window_updates(dates, start, end):
    return sorted({ds for ds in dates or [] if isinstance(ds, str) and start <= ds <= end})


def merge_hourly_payloads(gid, country, recent, archives, start_d, end_d):
    names = {}
    maps = {}
    updates = list(UPDATES.get_update_dates(gid, country))
    sources = list(archives)
    if recent:
        sources.append(recent)
    for payload in sources:
        if not isinstance(payload, dict) or payload.get('ok') is not True or not isinstance(payload.get('series'), list):
            continue
        if isinstance(payload.get('update_dates'), list):
            updates.extend(payload['update_dates'])
        for s in payload['series']:
            if not isinstance(s, dict):
                continue
            sid = str(s.get('id') or '')
            if sid not in ('36', '6014'):
                continue
            names[sid] = str(s.get('name') or names.get(sid) or sid)
            target = maps.setdefault(sid, {})
            for point in s.get('points') or []:
                if (isinstance(point, list) and len(point) == 2 and type(point[0]) is int
                        and 0 < point[0] < 253402214400000
                        and (point[1] is None or (type(point[1]) is int and point[1] > 0))):
                    if point[1] is not None or point[0] not in target:
                        target[point[0]] = point[1]
    lo = int(datetime(start_d.year, start_d.month, start_d.day, tzinfo=TZ8).timestamp() * 1000)
    hi = int((datetime(end_d.year, end_d.month, end_d.day, tzinfo=TZ8) + timedelta(days=1)).timestamp() * 1000) - 1
    all_ts = sorted({ts for m in maps.values() for ts in m if lo <= ts <= hi})
    series = []
    for sid in ('36', '6014'):
        if sid not in maps:
            continue
        m = maps[sid]
        pts = [[ts, m.get(ts)] for ts in all_ts]
        if any(p[1] is not None for p in pts):
            series.append({'id': sid, 'name': names.get(sid) or sid, 'points': pts})
    fetched_at = ''
    if recent and recent.get('fetched_at'):
        fetched_at = recent.get('fetched_at')
    manifest = fetch_history_manifest()
    if not fetched_at and manifest:
        fetched_at = manifest.get('updated_at') or ''
    return {
        'ok': True, 'appid': appid_for(gid, country) or '', 'game_id': gid, 'country': country,
        'range': 'hourly', 'start': start_d.isoformat(), 'end': end_d.isoformat(),
        'update_dates': _window_updates(updates, start_d.isoformat(), end_d.isoformat()),
        'fetched_at': fetched_at, 'step': 3600, 'series': series, 'source': 'history',
        'empty_reason': '' if series else '所选时段暂无历史小时排名数据',
    }


def resolve_hourly_range(game_id, country, start_s, end_s, fresh=False):
    gid = str(game_id)
    if not re.fullmatch(r'[0-9]{1,12}', gid) or country not in COUNTRIES:
        raise ValueError('游戏编号或地区无效')
    try:
        start_d = date.fromisoformat(start_s)
        end_d = date.fromisoformat(end_s)
    except ValueError:
        raise ValueError('日期无效')
    today = now_bj().date()
    if start_d > end_d or end_d > today or start_d < date(2000, 1, 1) or (end_d - start_d).days > 3660:
        raise ValueError('日期范围无效或超出范围')
    if not appid_for(gid, country):
        return {
            'ok': True, 'appid': '', 'game_id': gid, 'country': country, 'range': 'hourly',
            'start': start_d.isoformat(), 'end': end_d.isoformat(), 'series': [],
            'empty_reason': '暂无排名趋势数据', 'source': 'history',
        }
    recent = None
    try:
        recent = fetch_precomputed_trend(gid, 'hourly', country, fresh=fresh)
    except Exception:
        recent = None
    if not isinstance(recent, dict) or recent.get('ok') is not True:
        recent = None
    manifest = fetch_history_manifest(force=fresh)
    available = _archived_months(gid, country, manifest)
    archives = []
    for month in _iter_months(start_d, end_d):
        if month not in available:
            continue
        payload = fetch_history_month('%s_%s_%s.json' % (gid, country, month), force=fresh)
        if payload:
            archives.append(payload)
    if recent is None and not archives and not OFFLINE and COOKIE:
        recent = fetch_hourly_window_payload(gid, country, days=91)
        if not isinstance(recent, dict) or recent.get('ok') is not True:
            recent = None
    out = merge_hourly_payloads(gid, country, recent, archives, start_d, end_d)
    if not out['series'] and OFFLINE:
        out['empty_reason'] = '本地快照未收录该时段的数据'
    return out


# ---------------- 收入预估（流水折线图） ----------------
REV_TTL = 300
REV_CACHE = {}
REV_LOCK = threading.Lock()


def fetch_revenue(appid, platform, days, fresh=False):
    """/pred/revenue 收入预估：返回最近 days 天（截止昨天）的每日预估收入（美元）"""
    edate = now_bj().date() - timedelta(days=1)
    sdate = edate - timedelta(days=days - 1)
    key = '%s|%s|%s|%s' % (appid, platform, days, edate)
    now = time.time()
    if not fresh:
        with REV_LOCK:
            c = REV_CACHE.get(key)
            if c and now - c['ts'] < REV_TTL:
                out = dict(c['data'])
                out['cached'] = True
                return out
    t0 = time.time()
    try:
        params = {
            'appid': appid, 'country': 'cn', 'platform': platform,
            'sdate': sdate.strftime('%Y-%m-%d'), 'edate': edate.strftime('%Y-%m-%d'),
        }
        url = sign([{'path': '/pred/revenue', 'params': params}])[0]
        j = http_get_json(url)
    except Exception:
        return {'ok': False, 'error': '暂时无法获取数据，请稍后重试'}
    if not isinstance(j, dict) or j.get('code') != 10000:
        msg = (j or {}).get('msg') if isinstance(j, dict) else ''
        return {'ok': False, 'error': msg or '七麦收入预估接口返回异常'}
    d = j.get('data') or {}
    raw = d.get('list') or []
    series = []
    for item in raw:
        if isinstance(item, list) and len(item) >= 2:
            v = item[1]
            series.append([item[0], v if isinstance(v, (int, float)) else None])
    series.reverse()  # 七麦返回倒序，翻成日期升序
    valid = [v for _, v in series if isinstance(v, (int, float))]
    if platform == 'ipad':
        yesterday = d.get('yesterdayRevenueIpad')
        week_avg = d.get('weekRevenueIpadAvg')
        month_avg = d.get('monthRevenueIpadAvg')
    else:
        yesterday = d.get('yesterdayRevenueIphone')
        week_avg = d.get('weekRevenueIphoneAvg')
        month_avg = d.get('monthRevenueIphoneAvg')
    out = {
        'ok': True,
        'appid': appid,
        'platform': platform,
        'days': days,
        'sdate': sdate.strftime('%Y-%m-%d'),
        'edate': edate.strftime('%Y-%m-%d'),
        'fetched_at': now_bj().strftime('%Y-%m-%d %H:%M:%S'),
        'duration_ms': int((time.time() - t0) * 1000),
        'sum': d.get('sum'),
        'avgValue': d.get('avgValue') if d.get('avgValue') is not None else (round(sum(valid) / len(valid)) if valid else 0),
        'valid_days': len(valid),
        'yesterday': yesterday,
        'week_avg': week_avg,
        'month_avg': month_avg,
        'series': series,
    }
    with REV_LOCK:
        now = time.time()
        REV_CACHE[key] = {'ts': now, 'data': out}
        # 清掉过期缓存
        for k in [k for k, v in REV_CACHE.items() if now - v['ts'] > 3600]:
            REV_CACHE.pop(k, None)
    res = dict(out)
    res['cached'] = False
    return res


# ---------------- 畅销榜排名趋势（详情折线图） ----------------
TREND_TTL = 60
TREND_CACHE = {}
TREND_LOCK = threading.Lock()
PRE_TREND_TTL = 60
PRE_TREND_CACHE = {}
PRE_TREND_LOCK = threading.Lock()
VERSION_TTL = 6 * 3600
VERSION_LOCK = threading.Lock()
_VERSION_SAVE_LOCK = threading.Lock()
VERSION_CACHE_FILE = os.path.join(BASE, 'versions_cache.json')
try:
    with open(VERSION_CACHE_FILE, encoding='utf-8') as _f:
        _vc = json.load(_f)
    VERSION_CACHE = _vc if isinstance(_vc, dict) else {}
except Exception:
    VERSION_CACHE = {}


def save_versions_cache():
    with _VERSION_SAVE_LOCK:
        with VERSION_LOCK:
            snap = dict(VERSION_CACHE)
        try:
            atomic_write_json(VERSION_CACHE_FILE, snap)
        except Exception:
            pass


def parse_cn_date(s):
    """把 2026年12月15日 解析为 2026-12-15"""
    s = str(s or '').strip()
    try:
        y, rest = s.split('年', 1)
        m, rest = rest.split('月', 1)
        d = rest.replace('日', '').strip()
        return date(int(y), int(m), int(d)).isoformat()
    except Exception:
        return ''


def version_is_current(entry, now):
    return (isinstance(entry, dict) and is_timestamp(entry.get('ts'))
            and 0 <= now - entry['ts'] < VERSION_TTL
            and isinstance(entry.get('data'), list))


def fetch_versions(appid, pre_url=None, save=True):
    """/app/version 历史版本记录，返回 [{date,version}]（按日期升序、同日去重）"""
    now = time.time()
    with VERSION_LOCK:
        c = VERSION_CACHE.get(appid)
        if version_is_current(c, now):
            return c['data']
    try:
        country = PRIMARY_COUNTRY.get(str(appid), 'cn')
        url = pre_url or sign([{'path': '/app/version', 'params': {'appid': appid_for(appid, country) or appid, 'country': country}}])[0]
        j = http_get_json(url)
        if not isinstance(j, dict) or j.get('code') != 10000:
            return []
        rows = []
        for it in (j.get('version') or []):
            if not isinstance(it, dict):
                continue
            ds = parse_cn_date(it.get('release_time') or '')
            if not ds:
                continue
            rows.append({'date': ds, 'version': str(it.get('version') or '')})
        rows.sort(key=lambda x: x['date'])
        out = []
        seen = set()
        for x in rows:
            if x['date'] in seen:
                continue
            seen.add(x['date'])
            out.append(x)
        with VERSION_LOCK:
            VERSION_CACHE[appid] = {'ts': time.time(), 'data': out}
        if save:
            save_versions_cache()
        return out
    except Exception:
        return []


def _rank_val(v):
    """把接口里的排名值标准化为 >0 的 int 或 None"""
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


TODAY_HIGH_CACHE = {}
TODAY_HIGH_LOCK = threading.Lock()
TODAY_HIGH_TTL = 600


def _save_today_high(key, data, ttl):
    with TODAY_HIGH_LOCK:
        TODAY_HIGH_CACHE[key] = {'ts': time.time(), 'data': data, 'ttl': ttl}
        if len(TODAY_HIGH_CACHE) > 512:
            for old_key in list(TODAY_HIGH_CACHE)[:-384]:
                TODAY_HIGH_CACHE.pop(old_key, None)


def today_high_request_params(game_id, country='cn'):
    """当日小时级排名请求参数：从 00:00 到当前时刻，用来计算真正的当日最高排名。"""
    if country not in COUNTRIES:
        country = 'cn'
    appid = appid_for(str(game_id), country)
    if not appid:
        return None
    today = now_bj().date()
    return {
        'appid': appid, 'country': country, 'export_type': 'app_rank', 'brand': 'grossing',
        'day': '0', 'appRankShow': '1', 'subclass': 'all', 'simple': '1',
        'sdate': today.strftime('%Y-%m-%d'), 'edate': today.strftime('%Y-%m-%d'),
    }


def _rank_rows(table):
    # 兼容空行，跳过异常毫秒时间戳。所有图表共用北京时间分桶。
    if not isinstance(table, list):
        return
    for row in table:
        ts = row.get('date') if isinstance(row, dict) else None
        if type(ts) in (int, float) and 0 < ts < 253402214400000:
            ms = int(ts)
            yield ms, datetime.fromtimestamp(ms / 1000, TZ8).date().isoformat(), row


def parse_today_high(j):
    """解析小时级响应，返回当天（北京时间）各条曲线的最小名次，即当日最高排名。"""
    if not isinstance(j, dict) or j.get('code') != 10000:
        return {}
    d = j.get('data') or {}
    if not isinstance(d, dict):
        return {}
    gids = [gid for gid, _ in _parse_rank_order(d)]
    today_s = now_bj().date().isoformat()
    out = {}
    for _, ds, row in _rank_rows(d.get('table')):
        if ds != today_s:
            continue
        for gid in gids:
            v = _rank_val(row.get(gid))
            if v is not None and (gid not in out or v < out[gid]):
                out[gid] = v
    return out


def hourly_window_request_params(game_id, country='cn', days=6):
    """最近若干天的小时级排名请求参数，用于预生成小时级静态文件。"""
    params = today_high_request_params(game_id, country)
    if not params:
        return None
    today = now_bj().date()
    params['sdate'] = (today - timedelta(days=days)).strftime('%Y-%m-%d')
    return params


def _build_hourly_payload_from_map(gid_en, appid, country, order, by_ts, step):
    ts_list = sorted(by_ts.keys())
    series = []
    for gid, name in order:
        pts = [[ts, by_ts[ts].get(gid)] for ts in ts_list]
        if any(p[1] is not None for p in pts):
            series.append({'id': gid, 'name': name, 'points': pts})
    out = {
        'ok': True, 'appid': appid or '', 'game_id': str(gid_en), 'country': country,
        'range': 'hourly', 'fetched_at': now_bj().strftime('%Y-%m-%d %H:%M:%S'),
        'step': step if type(step) is int and step > 0 else 3600, 'series': series,
        'empty_reason': '' if series else '暂无小时排名数据',
    }
    if ts_list:
        out['start'] = datetime.fromtimestamp(ts_list[0] / 1000.0, TZ8).strftime('%Y-%m-%d')
        out['end'] = datetime.fromtimestamp(ts_list[-1] / 1000.0, TZ8).strftime('%Y-%m-%d')
        out['update_dates'] = _window_updates(UPDATES.get_update_dates(gid_en, country), out['start'], out['end'])
    return out


def build_hourly_payload(gid_en, appid, country, order, table, step):
    """把 /app/rankMore 的 day=0 小时表整理成多日小时级静态数据。
    只保留至少有一条曲线有效的时刻，避免海外地区历史空行把文件撑大。"""
    by_ts = {}
    for ts, _, row in _rank_rows(table):
        vals = {}
        any_valid = False
        for gid, _ in order:
            v = _rank_val(row.get(gid))
            if v is not None:
                any_valid = True
            vals[gid] = v
        if any_valid:
            by_ts[ts] = vals
    return _build_hourly_payload_from_map(gid_en, appid, country, order, by_ts, step)


def fetch_hourly_window_payload(game_id, country='cn', days=6, pre_url=None):
    """拉取最近若干天小时级排名，返回可直接发布的静态小时数据，并预热当日最高排名缓存。"""
    if country not in COUNTRIES:
        country = 'cn'
    gid_en = str(game_id)
    appid = appid_for(gid_en, country)
    if not appid:
        return build_hourly_payload(gid_en, '', country, [], [], 3600)
    params = hourly_window_request_params(gid_en, country, days)
    if not params:
        return build_hourly_payload(gid_en, appid, country, [], [], 3600)
    try:
        url = pre_url or sign([{'path': '/app/rankMore', 'params': params}])[0]
        j = http_get_json(url, timeout=(4, 12))
    except Exception:
        return {'ok': False, 'error': '暂时无法获取数据，请稍后重试'}
    if not isinstance(j, dict):
        return {'ok': False, 'error': '七麦小时级接口无响应'}
    if j.get('code') != 10000:
        msg = j.get('msg') or ''
        if j.get('code') == 20000:
            today_s = now_bj().strftime('%Y-%m-%d')
            key = '%s|%s|%s' % (appid, country, today_s)
            _save_today_high(key, {}, 120)
            return build_hourly_payload(gid_en, appid, country, [], [], 3600)
        return {'ok': False, 'error': msg or '七麦小时级接口返回异常'}
    d = j.get('data') or {}
    if not isinstance(d, dict) or not isinstance(d.get('table', []), list):
        return {'ok': False, 'error': '排名数据格式无效'}
    order = _parse_rank_order(d)
    step = d.get('step') or 3600
    table = d.get('table') or []
    payload = build_hourly_payload(gid_en, appid, country, order, table, step)
    # 这份响应本身包含今天的小时数据，顺便写入当日最高排名缓存，趋势任务不用再额外请求
    today_s = now_bj().strftime('%Y-%m-%d')
    key = '%s|%s|%s' % (appid, country, today_s)
    th = parse_today_high(j)
    _save_today_high(key, th, 1800 if th else 120)
    return payload


def _missing_hours(obj, ranks, hour, only=None):
    # 只检查有在榜记录的区间。暂未上榜的游戏不要求每小时都有名次。
    missing = set()
    series = {str(s['id']): s['points'] for s in obj['series'] if s.get('id')}
    tracked = dict(ranks)
    # 对整榜未覆盖的分类，近期有排名时与主榜共用一次 rankMore 请求。
    for sid, points in series.items():
        if sid not in tracked:
            active = any(v is not None and hour - 3 <= t // 3600000 <= hour
                         for t, v in points[-8:])
            tracked[sid] = True if active else None
    for sid, rank in tracked.items():
        if only and sid not in only:
            continue
        hours = {t // 3600000 for t, v in series.get(sid, []) if v is not None
                 and hour - 23 <= t // 3600000 <= hour}
        if hours or rank is not None:
            end = hour if rank is not None else max(hours)
            missing.update(set(range(min(hours, default=hour), end + 1)) - hours)
    return missing


def _fill_hours(obj, fresh, hours):
    existing = {str(s.get('id')): s for s in obj['series']}
    changed = False
    for src in fresh['series']:
        sid = str(src.get('id'))
        dst = existing.get(sid)
        points = dst['points'] if dst else []
        seen = {t // 3600000 for t, v in points if v is not None}
        add = [[t, v] for t, v in src['points']
               if v is not None and t // 3600000 in hours and t // 3600000 not in seen]
        if not add:
            continue
        if dst is None:
            dst = dict(src)
            obj['series'].append(dst)
        times = {t for t, v in add}
        dst['points'] = sorted([pt for pt in points if pt[0] not in times] + add)
        changed = True
    if changed:
        obj.update(empty_reason='', fetched_at=max(obj.get('fetched_at', ''), fresh['fetched_at']),
                   end=max(obj.get('end', ''), fresh.get('end', '')))
    return changed


class _HourlyRetry:
    def __init__(self):
        self.confirmed = set()
        self.pending = set()
        self.attempt = 0
        self.after = 0
        self.failed = False

    def due(self, hours, ts):
        pending = hours - self.confirmed
        if pending != self.pending:
            self.attempt = self.after = 0
            self.pending = pending
            self.failed = False
        return bool(pending) and ts >= self.after

    def record(self, remaining, hour, ts, failed=False):
        self.failed = failed
        if not failed:
            self.confirmed = remaining - {hour}
        self.pending = remaining - self.confirmed
        if self.pending:
            minutes = (5, 10, 20, 30)[min(self.attempt, 3)]
            self.after = ts + minutes * 60
            self.attempt += 1
        else:
            self.attempt = self.after = 0


def _remember_probe(observation, now):
    if not isinstance(observation, dict):
        return
    ts, signatures = observation.get('ts'), observation.get('regions')
    if not is_timestamp(ts) or not 0 <= now-ts <= 1200 or not isinstance(signatures, dict):
        return
    with LIVE_LOCK:
        if not _LIVE_API_CACHE.get('body'):
            return
        seen = _LIVE_API_CACHE.setdefault('observations', {})
        for c, sig in signatures.items():
            if c in COUNTRIES and isinstance(sig, str) and len(sig) == 64 and ts > seen.get(c, (0,))[0]:
                seen[c] = (ts, sig)


def _verified_stamps(data, observations):
    # 仅完整、数值一致且不早于本区快照的观测可用于当小时。失败、待确认和过期值都跳过。
    signatures = region_signatures(data)
    return {c:ts for c,(ts,sig) in observations.items()
            if sig == signatures.get(c)
            and ts >= data.get('region_ts', {}).get(c, data['fetched_ts'])}


def _observed_regions(data, observations, hour):
    return {c:datetime.fromtimestamp(ts, TZ8) for c,ts in _verified_stamps(data, observations).items()
            if int(ts//3600) == hour}


@lru_cache(maxsize=4)
def _verified_header(body, observations):
    return json.dumps(_verified_stamps(json.loads(body), dict(observations)), separators=(',', ':'))


def _reuse_hour(obj, ranks, dt):
    # 指纹只覆盖总榜和游戏/应用榜。细分类和历史小时仍由七麦小时表补齐。
    hour = int(dt.timestamp()//3600)
    have = {str(s['id']) for s in obj['series'] if any(
        t//3600000 == hour and v is not None for t,v in s['points'][-8:])}
    values = {k:v for k,v in ranks.items() if k in ('36','6014','5000')
              and k not in have and v is not None}
    return bool(values) and _patch_trend(obj, 'hourly', values, dt)


def _repair_hourly(now, retries):
    with LIVE_LOCK:
        files = LIVE_FILES.copy()
        observations = dict(_LIVE_API_CACHE.get('observations', {}))
    if 'data.json' not in files:
        return
    hour = int((now.timestamp() - 300) // 3600)
    jobs = {}
    priority = {}
    deferred_low = 0
    data = json.loads(files['data.json'])
    state = _rank_state_by_country_id(data)
    observed = _observed_regions(data, observations, hour)
    updates = {}
    reused = set()
    delayed = 0
    for (country, gid), (appid, ranks) in state.items():
        key = 'trends/%s_%s_hourly.json' % (gid, country)
        if key not in files or str(appid_for(gid, country)) != appid:
            continue
        obj = json.loads(files[key])
        if country in observed and _reuse_hour(obj, ranks, observed[country]):
            if _valid_trend(obj, key[7:]):
                updates[key] = json_bytes(obj)
                reused.add(key)
        missing = _missing_hours(obj, ranks, hour)
        if not missing:
            continue
        main = _missing_hours(obj, ranks, hour, {'36'})
        category = _missing_hours(obj, ranks, hour, {'6014','5000'})
        tier = 0 if main else 1 if category else 2
        # 仅有细分类缺失时，按编号分散到每三小时一次。主榜补抓仍顺带合并所有分类。
        if tier == 2 and (hour + 8) % 3 != int(gid) % 3:
            deferred_low += 1
            continue
        # 海外总榜常比游戏榜晚一刻钟。仅推迟当小时，历史缺口立即修复。
        if (country != 'cn' and missing == {hour} and now.timestamp() < hour*3600 + 1200):
            delayed += 1
            continue
        priority[key] = tier
        jobs[key] = (gid, country, missing)
    # 仅记住七麦成功返回后仍无名次的历史小时。新时段照常检查，
    # 下次为新缺口请求两天数据时，也会顺便合并迟到的历史点。
    for key in list(retries):
        if key not in jobs:
            del retries[key]
    ts = now.timestamp()
    due = [key for key, (_, _, hours) in jobs.items()
           if retries.setdefault(key, _HourlyRetry()).due(hours, ts)]
    due.sort(key=priority.get)
    limited = health.gate.blocked()
    requested = 0
    if due and not limited:
        urls = sign([{'path': '/app/rankMore', 'params': hourly_window_request_params(
            jobs[key][0], jobs[key][1], 2)} for key in due])
        with ThreadPoolExecutor(max_workers=4) as pool:
            for start in range(0, len(due), 8):
                batch = {pool.submit(health.call, 'retry' if retries[key].attempt else 'hourly',
                                     jobs[key][1], fetch_hourly_window_payload, *jobs[key][:2], 2, urls[i]): key
                         for i, key in enumerate(due[start:start + 8], start)}
                requested += len(batch)
                for fut, key in batch.items():
                    gid, country, missing = jobs[key]
                    retry = retries[key]
                    fresh = fut.result()
                    if health.limited(fresh):
                        limited = True
                    if not _valid_trend(fresh, key[7:]):
                        retry.record(missing, hour, ts, failed=True)
                        continue
                    obj = json.loads(updates.get(key, files[key]))
                    if _fill_hours(obj, fresh, missing):
                        if not _valid_trend(obj, key[7:]):
                            retry.record(missing, hour, ts, failed=True)
                            continue
                        updates[key] = json_bytes(obj)
                    remaining = _missing_hours(obj, state[country, gid][1], hour)
                    if priority[key] == 2:
                        retry.confirmed.update(remaining)
                    retry.record(remaining, hour, ts)
                if limited:
                    break
    unattempted = set(due[requested:])
    unresolved = sum(bool(r.pending) or k in unattempted for k, r in retries.items())
    with LIVE_LOCK:
        # 榜单增量可能与补抓同时提交。仅丢弃被并发替换的文件。
        conflicts = {k for k in set(jobs) | reused if LIVE_FILES.get(k) is not files[k]}
        for key in conflicts:
            updates.pop(key, None)
            retries.pop(key, None)
        if updates:
            try:
                _save_live_snapshot({**LIVE_FILES, **updates})
            except Exception:
                retries.clear()
                raise
            LIVE_FILES.update(updates)
            LIVE_META['ts'] = time.time()
        # 七麦明确返回空排名时，重抓全站也无济于事。仅成功巡检推进时间。
        if (not limited and state and not conflicts and not any(r.failed for r in retries.values())
                and LIVE_FILES.get('data.json') is files['data.json']):
            LIVE_META['hourly_verified_ts'] = ts
            if not unresolved and not delayed:
                LIVE_META['hourly_ok_ts'] = ts
        LIVE_META.update(hourly_checked_at=now.isoformat(), hourly_candidates=len(jobs),
                         hourly_requested=requested, hourly_unresolved=unresolved,
                         hourly_low_priority=deferred_low, hourly_delayed=delayed,
                         hourly_reused=len(reused-conflicts),
                         hourly_deferred=sum(bool(r.pending) for k, r in retries.items() if k not in due),
                         hourly_conflicts=len(conflicts), hourly_rate_limited=limited,
                         hourly_repaired=len(updates))
    return limited


def _restore_from_pages():
    # 启动时上传请求可能仍由上一个实例接收。复用 Pages 发布包，避免重复全量抓取。
    with LIVE_LOCK:
        if LIVE_FILES:
            return
    with PUBLIC_SESSION.get(STATIC_DATA_BASE + 'snapshot.tar.gz', params={'ts': int(time.time())},
                            stream=True, timeout=(4, 12), allow_redirects=False) as response:
        if response.status_code != 200:
            return
        body = bytearray()
        for chunk in response.iter_content(65536):
            if len(body) + len(chunk) > MAX_UPLOAD:
                raise ValueError('备用快照过大')
            body.extend(chunk)
    _apply_live_bundle(bytes(body), restore=True)


def _hourly_worker():
    retries = {}
    attempts = 0
    while True:
        HOURLY_WAKE.clear()
        if attempts < 8:
            attempts += 1
            try:
                _restore_from_pages()
            except Exception as exc:
                LOG.warning('备用包暂不可用 (%s)', type(exc).__name__)
        try:
            limited = _repair_hourly(now_bj(), retries)
        except Exception as exc:
            LOG.warning('小时补抓失败 (%s)', type(exc).__name__)
            limited = 'rate limited' in str(exc)
        if limited:
            time.sleep(max(1, health.gate.state()['until'] - time.time()) if health.gate.blocked() else 1800)
            continue
        with LIVE_LOCK:
            ready = 'data.json' in LIVE_FILES
        HOURLY_WAKE.wait(300 if ready else 20)


def fetch_today_high(game_id, country='cn', pre_url=None, fresh=False):
    if country not in COUNTRIES:
        country = 'cn'
    appid = appid_for(str(game_id), country)
    if not appid:
        return {}
    today_s = now_bj().strftime('%Y-%m-%d')
    key = '%s|%s|%s' % (appid, country, today_s)
    now = time.time()
    if not fresh:
        with TODAY_HIGH_LOCK:
            c = TODAY_HIGH_CACHE.get(key)
            if c and now - c['ts'] < c.get('ttl', TODAY_HIGH_TTL):
                return dict(c['data'])
    params = today_high_request_params(game_id, country)
    if not params:
        return {}
    try:
        url = pre_url or sign([{'path': '/app/rankMore', 'params': params}])[0]
        j = http_get_json(url, timeout=(4, 12))
        data = parse_today_high(j)
    except Exception:
        data = {}
    _save_today_high(key, data, TODAY_HIGH_TTL if data else 60)
    return dict(data)


def trend_request_params(game_id, rng='week', country='cn'):
    if rng not in TREND_RANGES:
        rng = 'week'
    if country not in COUNTRIES:
        country = 'cn'
    appid = appid_for(str(game_id), country)
    if not appid:
        return None
    today = now_bj().date()
    day_flag = '0' if country == 'cn' else '1'
    days_ago = TREND_DAYS_AGO[rng]
    sdate = today - timedelta(days=days_ago)
    edate = today
    params = {
        'appid': appid, 'country': country, 'export_type': 'app_rank', 'brand': 'grossing',
        'day': day_flag, 'appRankShow': '1', 'subclass': 'all', 'simple': '1',
        'sdate': sdate.strftime('%Y-%m-%d'), 'edate': edate.strftime('%Y-%m-%d'),
    }
    if country != 'cn':
        params['rankEchartType'] = '1'
    return params


DAY_CACHE = {}
DAY_LOCK = threading.Lock()
DAY_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
DAY_MONTH_INFLIGHT = {}
HOURLY_CACHE_ENABLED = True


def _parse_rank_order(d):
    if not isinstance(d, dict):
        return []
    header = d.get('table_header') if isinstance(d.get('table_header'), dict) else {}
    order = []
    seen = set()
    for it in (d.get('list') or []):
        if not isinstance(it, dict):
            continue
        gid = str(it.get('genre_id') or '')
        if not gid or gid in seen:
            continue
        seen.add(gid)
        order.append((gid, header.get(gid) or it.get('name') or gid))
    for gid, name in header.items():
        if str(gid) not in seen:
            order.append((str(gid), name))
    return order


def _store_day_payload(appid, gid_en, country, date_s, order, rows_by_ts, step, ts_now=None):
    ts_list = sorted(rows_by_ts.keys())
    series = []
    for gid, name in order:
        pts = []
        any_valid = False
        for ts in ts_list:
            v = _rank_val(rows_by_ts[ts].get(gid))
            if v is not None:
                any_valid = True
            pts.append([ts, v])
        if any_valid:
            series.append({'id': gid, 'name': name, 'points': pts})
    out = {
        'ok': True, 'appid': appid, 'game_id': str(gid_en), 'country': country, 'range': 'day',
        'date': date_s, 'sdate': date_s, 'edate': date_s,
        'fetched_at': now_bj().strftime('%Y-%m-%d %H:%M:%S'), 'duration_ms': 0,
        'step': step or 3600, 'series': series,
        'empty_reason': '' if series else '所选日期暂无小时排名数据',
        '_partial': 1 if date_s == now_bj().strftime('%Y-%m-%d') else 0,
    }
    key = 'day|%s|%s|%s' % (appid, country, date_s)
    now = time.time()
    with DAY_LOCK:
        DAY_CACHE[key] = {'ts': ts_now or now, 'data': out}
        if len(DAY_CACHE) > 3500:
            ordered = sorted(DAY_CACHE, key=lambda k: DAY_CACHE[k]['ts'])
            for k in ordered[:-3000]:
                DAY_CACHE.pop(k, None)
    return out


def fetch_trend(game_id, rng='week', fresh=False, country='cn', pre_url=None, daily_pre_url=None, include_hourly=False):
    """/app/rankMore 排名趋势（iPhone 各地区畅销榜）。
    国服周/月/三个月用小时级数据按天取最小名次；一年区间小时历史只有最近约三个月，
    因此另取日级表补齐全年，最近有小时数据的日期仍优先用小时级的最小名次。
    海外地区保留官方日级数据，当天点位再用小时级数据的最小名次覆盖校正。
    所有日期都按北京时间（UTC+8）分桶，避免 Render 等 UTC 主机把日期算早一天。"""
    if rng not in TREND_RANGES:
        rng = 'week'
    if country not in COUNTRIES:
        country = 'cn'
    gid_cn = str(game_id)
    appid = appid_for(gid_cn, country)
    today = now_bj().date()
    day_flag = '0' if country == 'cn' else '1'
    days_ago = TREND_DAYS_AGO[rng]
    sdate = today - timedelta(days=days_ago)
    edate = today
    upd_info = UPDATES.get_update(gid_cn, country) or {}
    base_out = {
        'ok': True, 'appid': appid or '', 'game_id': gid_cn, 'country': country, 'range': rng,
        'sdate': sdate.strftime('%Y-%m-%d'), 'edate': edate.strftime('%Y-%m-%d'),
        'fetched_at': now_bj().strftime('%Y-%m-%d %H:%M:%S'),
        'duration_ms': 0,
        'update_date': upd_info.get('latest') or '',
        'update_dates': [x.get('date') for x in (upd_info.get('dates') or []) if x.get('date')],
    }
    if not appid:
        return dict(base_out, series=[], empty_reason='暂无排名趋势数据')
    key = '%s|%s|%s|%s|%s' % (gid_cn, appid, country, rng, edate)
    now = time.time()
    if not fresh and not include_hourly:
        with TREND_LOCK:
            c = TREND_CACHE.get(key)
            if c and now - c['ts'] < TREND_TTL:
                out = dict(c['data'])
                out['cached'] = True
                return out
    t0 = time.time()
    params = trend_request_params(game_id, rng, country)
    if not params:
        return dict(base_out, series=[], empty_reason='暂无排名趋势数据')
    try:
        url = pre_url or sign([{'path': '/app/rankMore', 'params': params}])[0]
        j = http_get_json(url, timeout=(4, 12))
    except Exception:
        return {'ok': False, 'error': '暂时无法获取数据，请稍后重试'}
    base_out['duration_ms'] = int((time.time() - t0) * 1000)
    if not isinstance(j, dict):
        return {'ok': False, 'error': '七麦排名趋势接口无响应'}
    if j.get('code') == 20000 and country == 'cn' and rng == 'year':
        # 小时历史可能已过期，仍需读取日表。
        j = {'code': 10000, 'data': {}}
    if j.get('code') != 10000:
        msg = j.get('msg') or ''
        if j.get('code') == 20000:
            # 未获取到排行数据：游戏没进畅销榜，按空数据正常返回
            out = dict(base_out, series=[], empty_reason=msg or '未获取到排行数据')
            with TREND_LOCK:
                TREND_CACHE[key] = {'ts': time.time(), 'data': out}
            res = dict(out)
            if include_hourly and day_flag == '0':
                res['hourly'] = build_hourly_payload(gid_cn, appid, country, [], [], 3600)
            res['cached'] = False
            return res
        return {'ok': False, 'error': msg or '七麦排名趋势接口返回异常'}
    d = j.get('data') or {}
    if not isinstance(d, dict) or not isinstance(d.get('table', []), list):
        return {'ok': False, 'error': '排名数据格式无效'}
    order = _parse_rank_order(d)
    table = d.get('table') or []
    if rng == 'year' and country != 'cn' and ('table' not in d or (table and not order)):
        return {'ok': False, 'error': '全年日表格式错误'}
    step = d.get('step') or 0
    # 单次遍历完成：按天取最小名次 + （按需）按天小时缓存 + （按需）静态小时数据
    need_hourly = bool(include_hourly and day_flag == '0')
    need_day_cache = bool(day_flag == '0' and HOURLY_CACHE_ENABLED and order)
    buckets = {}
    hourly_by_ts = {} if need_hourly else None
    by_date_rows = {} if need_day_cache else None
    valid_day_dates = set() if need_day_cache else None
    for ts_int, ds, row in _rank_rows(table):
        if not base_out['sdate'] <= ds <= base_out['edate']:
            continue
        b = buckets.setdefault(ds, {})
        row_vals = {} if need_hourly else None
        any_valid = False
        for gid, _ in order:
            if gid not in row:
                continue
            v = _rank_val(row.get(gid))
            if need_hourly:
                row_vals[gid] = v
            if v is not None:
                any_valid = True
                old = b.get(gid)
                if old is None or v < old:
                    b[gid] = v
        if need_hourly and any_valid:
            hourly_by_ts[ts_int] = row_vals
        if need_day_cache:
            by_date_rows.setdefault(ds, {})[ts_int] = row
            if any_valid:
                valid_day_dates.add(ds)
    if rng == 'year' and country != 'cn' and table and not buckets:
        return {'ok': False, 'error': '全年日表日期无效'}
    # 国服近一年：七麦小时级历史只保留约 3 个月，老日期整段为空；
    # 再取一份日级表补齐全年，最近有小时级数据的日期仍以小时级算出的当日最高为准。
    daily_vals = {}
    daily_dates = set()
    if country == 'cn' and rng == 'year':
        dparams = dict(params)
        dparams['day'] = '1'
        dparams['rankEchartType'] = '1'
        try:
            durl = daily_pre_url or sign([{'path': '/app/rankMore', 'params': dparams}])[0]
            dj = http_get_json(durl, timeout=(4, 12))
        except Exception:
            dj = None
        if health.limited(dj):
            return {'ok':False, 'error':'rate limited'}
        if not isinstance(dj, dict) or dj.get('code') not in (10000, 20000):
            return {'ok':False, 'error':'全年日表不可用'}
        if dj.get('code') == 10000:
            payload = dj.get('data')
            if not isinstance(payload, dict) or not isinstance(payload.get('table'), list):
                return {'ok':False, 'error':'全年日表格式错误'}
            dd = dj['data'] if isinstance(dj.get('data'), dict) else {}
            dgids = {g for g, _ in order}
            for gid, name in _parse_rank_order(dd):
                if gid not in dgids:
                    order.append((gid, name))
                    dgids.add(gid)
            for _, ds, row in _rank_rows(dd.get('table')):
                if not base_out['sdate'] <= ds <= base_out['edate']:
                    continue
                daily_dates.add(ds)
                for gid in dgids:
                    if gid not in row:
                        continue
                    v = _rank_val(row.get(gid))
                    if v is None:
                        continue
                    old = daily_vals.get((ds, gid))
                    if old is None or v < old:
                        daily_vals[(ds, gid)] = v
        if (buckets or (dj.get('code') == 10000 and dj['data']['table'])) and not daily_vals:
            return {'ok':False, 'error':'全年日表缺少有效排名'}
        base_out['duration_ms'] = int((time.time() - t0) * 1000)
    dates = sorted(set(buckets.keys()) | daily_dates)
    date_ts_ms = {}
    for ds in dates:
        y, m, dd_i = (int(x) for x in ds.split('-'))
        date_ts_ms[ds] = int(datetime(y, m, dd_i, tzinfo=TZ8).timestamp() * 1000)
    today_s = now_bj().strftime('%Y-%m-%d')
    # 国服小时级表已含今天全部小时行，今日最高直接由表内取最小，无需再单独查一次今日接口
    today_high = fetch_today_high(gid_cn, country) if country != 'cn' else {}
    if today_high and today_s not in date_ts_ms and today_s <= base_out['edate']:
        dates.append(today_s)
        date_ts_ms[today_s] = int(datetime.combine(today, datetime.min.time(), TZ8).timestamp() * 1000)
    if need_day_cache:
        ts_now = time.time()
        for ds in valid_day_dates:
            _store_day_payload(appid, gid_cn, country, ds, order, by_date_rows[ds], step, ts_now=ts_now)
    series = []
    for gid, name in order:
        pts = []
        any_valid = False
        for ds in dates:
            r = buckets.get(ds, {}).get(gid)
            if r is not None:
                any_valid = True
            elif daily_vals:
                r = daily_vals.get((ds, gid))
                if r is not None:
                    any_valid = True
            if ds == today_s and today_high:
                hv = today_high.get(gid)
                if hv is not None and (r is None or hv < r):
                    r = hv
                    any_valid = True
            pts.append([date_ts_ms[ds], r])
        if any_valid:
            series.append({'id': gid, 'name': name, 'points': pts})
    out = dict(base_out, step=step, series=series, empty_reason='' if series else '暂无排名趋势数据')
    hourly_payload = _build_hourly_payload_from_map(gid_cn, appid, country, order, hourly_by_ts, step) if need_hourly else None
    with TREND_LOCK:
        now = time.time()
        TREND_CACHE[key] = {'ts': now, 'data': out}
        for k in [k for k, v in TREND_CACHE.items() if now - v['ts'] > 3600]:
            TREND_CACHE.pop(k, None)
    res = dict(out)
    if hourly_payload is not None:
        res['hourly'] = hourly_payload
    res['cached'] = False
    return res


def _get_day_cache_locked(key, is_today, now):
    ttl = 60 if is_today else 86400
    c = DAY_CACHE.get(key)
    if not c or now - c.get('ts', 0) >= ttl:
        return None
    d = c.get('data') or {}
    # 当天抓取的小时表是不完整的，跨天后旧快照不能当作历史完整数据使用
    if d.get('_partial') and not is_today:
        return None
    out = dict(d)
    out.pop('_partial', None)
    return out


def _get_day_cache(key, is_today, now=None):
    with DAY_LOCK:
        return _get_day_cache_locked(key, is_today, now or time.time())


def _month_bounds_for(d_obj, today):
    start = date(d_obj.year, d_obj.month, 1)
    if d_obj.month == 12:
        next_first = date(d_obj.year + 1, 1, 1)
    else:
        next_first = date(d_obj.year, d_obj.month + 1, 1)
    end = next_first - timedelta(days=1)
    if end > today:
        end = today
    min_day = today - timedelta(days=364)
    if start < min_day:
        start = min_day
    if start > end:
        start = end
    return start, end


def fetch_day_trend(game_id, date_s, country='cn', fresh=False):
    """按某一天查询小时级排名（北京时间），返回每小时（含最新半点快照）的原始名次点。
    缓存未命中时一次拉取所选日期所在的整个自然月并写入缓存，同月其余日期直接命中。"""
    if country not in COUNTRIES:
        country = 'cn'
    gid_en = str(game_id)
    appid = appid_for(gid_en, country)
    today = now_bj().date()
    date_s = (date_s or '').strip()
    base_out = {
        'ok': True, 'appid': appid or '', 'game_id': gid_en, 'country': country, 'range': 'day',
        'date': date_s, 'sdate': date_s, 'edate': date_s,
        'fetched_at': now_bj().strftime('%Y-%m-%d %H:%M:%S'), 'duration_ms': 0,
    }
    if not appid:
        return dict(base_out, series=[], empty_reason='暂无排名趋势数据')
    if not DAY_DATE_RE.match(date_s):
        return {'ok': False, 'error': '日期格式错误'}
    try:
        d_obj = datetime.strptime(date_s, '%Y-%m-%d').date()
    except Exception:
        return {'ok': False, 'error': '日期格式错误'}
    if d_obj > today or (today - d_obj).days > 364:
        return {'ok': False, 'error': '日期超出范围'}
    today_s = today.strftime('%Y-%m-%d')
    is_today = date_s == today_s
    key = 'day|%s|%s|%s' % (appid, country, date_s)
    now = time.time()
    if not fresh:
        cached = _get_day_cache(key, is_today, now)
        if cached is not None:
            cached['cached'] = True
            return cached
    if not COOKIE:
        return dict(base_out, series=[], empty_reason='本地快照未收录该日小时排名')
    m_start, m_end = _month_bounds_for(d_obj, today)
    month_key = '%s|%s|%s' % (appid, country, m_start.strftime('%Y-%m-%d'))
    with DAY_LOCK:
        if not fresh:
            cached = _get_day_cache_locked(key, is_today, time.time())
            if cached is not None:
                cached['cached'] = True
                return cached
        ev_existing = DAY_MONTH_INFLIGHT.get(month_key)
        if ev_existing is not None:
            leader = False
            ev = ev_existing
        else:
            leader = True
            ev = threading.Event()
            DAY_MONTH_INFLIGHT[month_key] = ev
    if not leader:
        if not ev.wait(timeout=20):
            return {'ok': False, 'error': '小时排名查询超时'}
        cached = _get_day_cache(key, is_today)
        if cached is not None:
            cached['cached'] = True
            return cached
        # 领头请求失败时的兜底：只查当前所选这一天
        q_start = q_end = d_obj
        store_dates = [date_s]
    else:
        q_start, q_end = m_start, m_end
        store_dates = []
        cur = m_start
        while cur <= m_end:
            store_dates.append(cur.strftime('%Y-%m-%d'))
            cur += timedelta(days=1)
    try:
        t0 = time.time()
        params = {
            'appid': appid, 'country': country, 'export_type': 'app_rank', 'brand': 'grossing',
            'day': '0', 'appRankShow': '1', 'subclass': 'all', 'simple': '1',
            'sdate': q_start.strftime('%Y-%m-%d'), 'edate': q_end.strftime('%Y-%m-%d'),
        }
        try:
            url = sign([{'path': '/app/rankMore', 'params': params}])[0]
            j = http_get_json(url, timeout=(4, 12))
        except Exception:
            return {'ok': False, 'error': '无法获取小时排名'}
        elapsed_ms = int((time.time() - t0) * 1000)
        base_out['duration_ms'] = elapsed_ms
        if not isinstance(j, dict):
            return {'ok': False, 'error': '七麦排名趋势接口无响应'}
        if j.get('code') != 10000:
            msg = j.get('msg') or ''
            if j.get('code') == 20000:
                order = _parse_rank_order(j.get('data') or {})
                ts_now = time.time()
                for ds in store_dates:
                    _store_day_payload(appid, gid_en, country, ds, order, {}, 3600, ts_now=ts_now)
                out = _get_day_cache(key, is_today) or dict(
                    base_out, series=[], empty_reason=msg or '所选日期暂无小时排名数据')
                res = dict(out)
                res.update({'cached': False, 'duration_ms': elapsed_ms})
                return res
            return {'ok': False, 'error': msg or '七麦排名趋势接口返回异常'}
        d = j.get('data') or {}
        if not isinstance(d, dict):
            return {'ok': False, 'error': '小时排名数据格式无效'}
        order = _parse_rank_order(d)
        step = d.get('step') or 3600
        by_date = {}
        for ts, ds, row in _rank_rows(d.get('table')):
            by_date.setdefault(ds, {})[ts] = row
        ts_now = time.time()
        for ds in store_dates:
            _store_day_payload(appid, gid_en, country, ds, order, by_date.get(ds, {}), step, ts_now=ts_now)
        out = _get_day_cache(key, is_today)
        if out is None:
            out = dict(base_out, step=step, series=[], empty_reason='所选日期暂无小时排名数据')
        res = dict(out)
        res.update({'cached': False, 'duration_ms': elapsed_ms})
        return res
    finally:
        if leader:
            with DAY_LOCK:
                DAY_MONTH_INFLIGHT.pop(month_key, None)
            ev.set()


def share_inflight(fn):
    """相同的并发请求共享一次计算，完成后立即移除，包括异常结果。"""
    lock = threading.Lock()
    pending = {}

    @wraps(fn)
    def shared(*args, **kwargs):
        key = (args, tuple(sorted(kwargs.items())))
        with lock:
            future = pending.get(key)
            if future is None:
                future = pending[key] = Future()
                leader = True
            else:
                leader = False
        if not leader:
            return future.result(timeout=90)
        try:
            value = fn(*args, **kwargs)
            future.set_result(value)
            return value
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with lock:
                pending.pop(key, None)
    return shared


@share_inflight
def resolve_trend(game_id, rng, country, fresh=False):
    with LIVE_LOCK:
        generation = LIVE_META.get('ts', 0)
    data = fetch_precomputed_trend(game_id, rng, country, fresh=fresh)
    if data is not None:
        return data
    if OFFLINE:
        return {'ok': True, 'game_id': game_id, 'country': country, 'range': rng, 'series': [],
                'empty_reason': '本地快照未收录该时段的数据', 'source': 'offline'}
    if not COOKIE:
        return {'ok': False, 'error': '当前快照不含该时段的数据'}
    if rng == 'hourly':
        data = fetch_hourly_window_payload(game_id, country, days=91)
    else:
        data = fetch_trend(game_id, rng, fresh=fresh, country=country)
    result = dict(data, source='live_fallback')
    if result.get('ok'):
        _cache_resolved_trend('%s|%s|%s' % (game_id, country, rng), generation, result)
    return result


def fetch_precomputed_trend(game_id, rng='week', country='cn', fresh=False):
    """从快照、远程静态站点或本地发布目录读取预计算趋势。
    优先 Render 内存里 GitHub Actions 上传的快照，其次 GitHub Pages 的静态 JSON。
    只有预计算数据缺失时才由调用方决定是否回退实时抓取。"""
    if rng not in (*TREND_RANGES, 'hourly'):
        rng = 'week'
    if country not in COUNTRIES:
        country = 'cn'
    gid = str(game_id)
    if not re.fullmatch(r'[0-9]{1,12}', gid):
        return None
    if not appid_for(gid, country):
        return {'ok': True, 'appid': '', 'game_id': gid, 'country': country, 'range': rng,
                'series': [], 'empty_reason': '暂无排名趋势数据', 'source': 'precomputed'}
    key = '%s|%s|%s' % (gid, country, rng)
    with LIVE_LOCK:
        buf = LIVE_FILES.get('trends/%s_%s_%s.json' % (gid, country, rng))
        live_ts = LIVE_META.get('ts', 0)
    now = time.time()
    if not fresh:
        with PRE_TREND_LOCK:
            c = PRE_TREND_CACHE.get(key)
            if c and now - c['ts'] < PRE_TREND_TTL and c.get('live_ts') == live_ts:
                out = dict(c['data'])
                out['cached'] = True
                return out
    rel = 'trends/%s_%s_%s.json' % (gid, country, rng)
    name = rel[7:]
    j, source = None, ''
    if buf:
        j = json.loads(buf)
        source = 'snapshot'
    if j is None and not OFFLINE:
        try:
            r = PUBLIC_SESSION.get(STATIC_DATA_BASE + rel, timeout=(2.5, 8), headers={'Cache-Control': 'no-cache'})
            if r.status_code == 200:
                j, source = r.json(), 'static'
        except (ValueError, requests.RequestException):
            pass
    if source == 'static' and not _valid_trend(j, name):
        j = None
    if j is None:
        try:
            j, source = json.loads((STATIC_DIR / rel).read_bytes()), 'local_snapshot'
        except (OSError, ValueError):
            return None
    if source == 'local_snapshot' and not _valid_trend(j, name):
        return None
    out = dict(j)
    out['source'] = source
    out['cached'] = False
    _cache_resolved_trend(key, live_ts, out)
    return out


def _cache_resolved_trend(key, live_ts, out):
    with PRE_TREND_LOCK:
        PRE_TREND_CACHE[key] = {'ts': time.time(), 'live_ts': live_ts, 'data': out}
        if len(PRE_TREND_CACHE) > 128:
            keep = sorted(PRE_TREND_CACHE.items(), key=lambda kv: kv[1].get('ts', 0))[-96:]
            PRE_TREND_CACHE.clear()
            PRE_TREND_CACHE.update(keep)


def _live_snapshot_entry():
    """上传内容优先。并发冷启动仅回源一次，失败时暂时保留最近一次有效结果。"""
    with LIVE_LOCK:
        if _LIVE_API_CACHE:
            return _LIVE_API_CACHE['data'], _LIVE_API_CACHE['body']
    if OFFLINE:
        return None, None
    with _STATIC_LOCK:
        with LIVE_LOCK:
            if _LIVE_API_CACHE:
                return _LIVE_API_CACHE['data'], _LIVE_API_CACHE['body']
        if time.monotonic() >= _STATIC_API_CACHE.get('retry_at', 0):
            try:
                r = PUBLIC_SESSION.get(STATIC_DATA_BASE + 'data.json', timeout=(2.5, 8),
                                       headers={'Cache-Control': 'no-cache'})
                data = r.json() if r.status_code == 200 else None
                if not has_ranks(data) or not is_timestamp(data.get('fetched_ts')):
                    raise ValueError('invalid data.json')
                if data['fetched_ts'] < _STATIC_API_CACHE.get('data', {}).get('fetched_ts', 0):
                    raise ValueError('older data.json')
                current = _active_snapshot(data)
                if not has_ranks(current):
                    raise ValueError('no active ranks in data.json')
                packed = dict(current, cached=True, source='static_fallback')
                _STATIC_API_CACHE.update(data=packed, body=json_bytes(packed))
            except (requests.RequestException, ValueError):
                if _STATIC_API_CACHE.get('data'):
                    old = dict(_STATIC_API_CACHE['data'], stale=True)
                    _STATIC_API_CACHE.update(data=old, body=json_bytes(old))
            _STATIC_API_CACHE['retry_at'] = time.monotonic() + STATIC_DATA_FALLBACK_TTL
        with LIVE_LOCK:
            entry = _LIVE_API_CACHE or _STATIC_API_CACHE
            return entry.get('data'), entry.get('body')


def _digest(body):
    return hashlib.sha256(body).hexdigest()[:24]


def _hourly_slice(data, window):
    """只裁剪现成的小时曲线，不额外请求历史库或数据源。"""
    start, end = window.split('~')
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last or first.year < 2000 or last.year > 9998:
        raise ValueError('日期范围无效')
    lo = int(datetime.combine(first, datetime.min.time(), TZ8).timestamp()) * 1000
    hi = lo + ((last - first).days + 1) * 86400000
    series = [dict(s, points=[p for p in s['points'] if lo <= p[0] < hi]) for s in data['series']]
    return dict(data, start=start, end=end, series=series,
                update_dates=_window_updates(data.get('update_dates'), start, end))


@lru_cache(maxsize=4)
def _rank_packets(body, generation):
    """每版快照只生成一次。目录包含地区、顺序和列名，只有完全一致才复用。"""
    data = json.loads(body)
    groups = data.pop('countries', {})
    if not groups.get('cn', {}).get('games'):
        return None
    data.pop('devices', None)  # 页面用 cn 还原 iphone，旧版 API 仍提供完整数据
    fields = ('id', 'appid', 'kind', 'name', 'appname', 'icon', 'version', 'update_date', 'cols')
    catalog, ranks = {}, {}
    for country, group in groups.items():
        catalog[country] = [{k: g[k] for k in fields if k in g} for g in group['games']]
        ranks[country] = [[g['id'], g['rank'], g.get('rank_status', '')] for g in group['games']]
    # 小时补点也会改变 generation，榜单时间相同仍需通知正在看曲线的页面。
    version = _digest(json_bytes([_digest(body), generation]))
    base = _digest(json_bytes(catalog))
    data.update(rankVersion=version, rankBase=base, ranks=ranks)
    return version, base, json_bytes(dict(data, catalog=catalog)), json_bytes(data)


@lru_cache(maxsize=16)
def _compress(body):
    return gzip.compress(body, compresslevel=6, mtime=0)


@lru_cache(maxsize=64)
def _validator(body):
    return 'W/"%s"' % _digest(body)


def accepts_gzip(header):
    for entry in header.lower().split(','):
        name, _, params = entry.strip().partition(';')
        if name.strip() == 'gzip':
            if not params:
                return True
            try:
                return float(params.strip().removeprefix('q=')) > 0
            except ValueError:
                return False
    return False


class Handler(BaseHTTPRequestHandler):
    timeout = 30
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def _send_ranks(self, body, query):
        extra = {}
        if query.get('compact') == ['1']:
            with LIVE_LOCK:
                live = _LIVE_API_CACHE.get('body') is body
                generation = LIVE_META.get('ts', 0) if live else 0
                observations = tuple(_LIVE_API_CACHE.get('observations', {}).items()) if live else ()
            # 204 也携带独立变化的卡池版本和分区核对时间，不改排名时间或曲线缓存键。
            extra['X-Pickup-Version'] = pickup_packet()[0]
            if observations:
                extra['X-Rank-Checked'] = _verified_header(body, observations)
            if not self.path.startswith('/admin/'):
                extra['Access-Control-Expose-Headers'] = 'X-Pickup-Version, X-Rank-Checked'
            packets = _rank_packets(body, generation)
            if packets:
                version, base, full, changes = packets
                if query.get('base') == [base]:
                    if query.get('v') == [version]:
                        self._send(204, b'', extra=extra)
                        return
                    body = changes
                else:
                    body = full
        self._send(200, body, extra=extra)

    def _send_cacheable(self, body, ctype='application/json; charset=utf-8'):
        # 要求每次复核，浏览器可复用未改变的页面和曲线。压缩与原文共享弱验证器。
        tag = _validator(body) if len(body) <= 512 * 1024 else 'W/"%s"' % _digest(body)
        extra = {'ETag': tag, 'Cache-Control': 'private, no-cache'}
        tags = self.headers.get('If-None-Match', '').split(',')
        if any(t.strip() in ('*', tag, tag[2:]) for t in tags):
            self._send(304, b'', ctype, dict(extra, Vary='Accept-Encoding'))
        else:
            self._send(200, body, ctype, extra)

    def _send_image(self, body, cache):
        # 图片带弱验证器：每次回源确认的路径在内容未变时只返回 304，不再重传整张图。
        tag = _validator(body) if len(body) <= 512 * 1024 else 'W/"%s"' % _digest(body)
        extra = {'ETag': tag, 'Cache-Control': cache}
        tags = self.headers.get('If-None-Match', '').split(',')
        if any(t.strip() in ('*', tag, tag[2:]) for t in tags):
            self._send(304, b'', 'image/png', extra)
        else:
            self._send(200, body, 'image/png', extra)

    def _send_window(self, data, window):
        try:
            part = _hourly_slice(data, window)
        except ValueError:
            self._send(400, json_bytes({'ok': False, 'error': '日期范围无效'}))
            return
        self._send_cacheable(json_bytes(part))

    def _send(self, code, body, ctype='application/json; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('X-Content-Type-Options', 'nosniff')
        if len(body) >= 1024 and ctype.startswith(('application/json', 'text/')):
            self.send_header('Vary', 'Accept-Encoding')
            if accepts_gzip(self.headers.get('Accept-Encoding', '')):
                body = _compress(body) if len(body) <= 512 * 1024 else gzip.compress(body, compresslevel=3)
                self.send_header('Content-Encoding', 'gzip')
        if code not in (204, 304):
            self.send_header('Content-Length', str(len(body)))
        if not self.path.startswith('/admin') and not (extra and 'X-Frame-Options' in extra):
            self.send_header('Access-Control-Allow-Origin', '*')
        if not (extra and 'Cache-Control' in extra):
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)
        if OWNER.enabled and self.command == 'GET' and not self.path.startswith('/admin'):
            try:
                STATS.record(self.path, code, len(body))
            except Exception:
                LOG.warning('跳过无法统计的响应')

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception as exc:
            LOG.warning('请求处理失败 (%s)', type(exc).__name__)
            self._send(500, json_bytes({'ok': False, 'error': '请求处理失败，请稍后重试'}))

    def _get(self):
        try:
            p = urlparse(self.path)
            q = parse_qs(p.query, max_num_fields=32)
        except ValueError:
            self._send(400, json_bytes({'ok': False, 'error': '请求参数无效'}))
            return
        path = p.path
        if path == '/admin' or path.startswith('/admin/'):
            owner_stats.handle(self, path, OWNER, STATS, q)
            return
        self._public_get(path, q)

    def _personal_get(self, path, q):
        # 站主登录后仅复用榜单的只读请求。原始 self.path 始终保留 /admin/ 前缀。
        if path == '/':
            self._send(200, public_index_html(personal=True), 'text/html; charset=utf-8', {
                'Cache-Control': 'private, no-store',
                'X-Frame-Options': 'DENY',
                'Referrer-Policy': 'no-referrer',
                'X-Robots-Tag': 'noindex, nofollow',
                'Content-Security-Policy': "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; connect-src 'self'",
            })
        elif path in ('/api/data', '/api/trend', '/api/hourly', '/api/history', '/api/pickups') or path.startswith('/up/'):
            self._public_get(path, q)
        else:
            self._send(404, json_bytes({'ok': False, 'error': 'not found'}))

    def _public_get(self, path, q):
        if path == '/' or path == '/index.html':
            self._send_cacheable(public_index_html(), 'text/html; charset=utf-8')
            return
        force = q.get('fresh', ['0'])[0] == '1'
        if path == '/api/data':
            cloud = bool(os.environ.get('PORT')) and not OFFLINE
            if cloud:
                _, body = _live_snapshot_entry()
                if body is not None:
                    self._send_ranks(body, q)
                    return
            data = STORE._result() if cloud else STORE.get(force=force)
            if not data.get('ok') and not cloud:
                _, body = _live_snapshot_entry()
                if body is not None:
                    self._send_ranks(body, q)
                    return
            if cloud and data.get('ok'):
                data.update(stale=True, source='local_snapshot')
            if data.get('ok'):
                if q.get('compact') == ['1']:
                    data.pop('age_ms', None)  # 页面自行根据 fetched_ts 算年龄，避免每次检查都改变版本
                self._send_ranks(json_bytes(data), q)
            else:
                self._send(503, json_bytes(data))
            return
        if path in ('/api/history', '/api/history/bounds'):
            self._send_cacheable(json_bytes(history_public_manifest()))
            return
        if path in ('/api/trend', '/api/day', '/api/hourly'):
            appid = (q.get('id') or q.get('appid') or [''])[0].strip()
            country = (q.get('country') or ['cn'])[0].strip().lower()
            if not re.fullmatch(r'[0-9]{1,12}', appid) or country not in COUNTRIES:
                self._send(400, json_bytes({'ok': False, 'error': '游戏编号或地区无效'}))
                return
            if path == '/api/day':
                today = now_bj().date()
                date_s = q.get('date', [today.isoformat()])[0].strip()
                try:
                    if not DAY_DATE_RE.fullmatch(date_s) or not 0 <= (today - date.fromisoformat(date_s)).days <= 364:
                        raise ValueError
                except ValueError:
                    self._send(400, json_bytes({'ok': False, 'error': '日期无效或超出范围'}))
                    return
                data = fetch_day_trend(appid, date_s, country=country, fresh=force)
            elif path == '/api/hourly' and (q.get('start') or q.get('end')):
                start_s = (q.get('start') or [''])[0].strip()
                end_s = (q.get('end') or [''])[0].strip()
                if not start_s or not end_s:
                    self._send(400, json_bytes({'ok': False, 'error': '日期范围无效'}))
                    return
                try:
                    data = resolve_hourly_range(appid, country, start_s, end_s, fresh=force)
                except ValueError as exc:
                    self._send(400, json_bytes({'ok': False, 'error': str(exc)}))
                    return
            else:
                rng = 'hourly' if path == '/api/hourly' else q.get('range', ['week'])[0].strip()
                if rng not in (*TREND_RANGES, 'hourly'):
                    self._send(400, json_bytes({'ok': False, 'error': '时间范围无效'}))
                    return
                data = resolve_trend(appid, rng, country, force)
            if not data.get('ok'):
                self._send(503, json_bytes(data))
            elif path == '/api/hourly' and q.get('window'):
                self._send_window(data, q['window'][0])
            else:
                self._send_cacheable(json_bytes(data))
            return
        if path == '/api/ping':
            self._send(200, json_bytes({'ok': True, 'app': 'qimai-live', 'offline': OFFLINE, 'time': time.time()}))
            return
        if path == '/api/pickups':
            self._send_cacheable(pickup_packet()[1])
            return
        if path == '/live/pickups.json':
            self._send_cacheable(json_bytes(pickups.CURRENT))
            return
        if path == '/live/status' or path == '/api/live/status':
            with LIVE_LOCK:
                meta = dict(LIVE_META)
                raw = LIVE_FILES.get('data.json')
                names = set(LIVE_FILES)
            data = json.loads(raw) if raw else {}
            expected = expected_trends(data)
            meta['pickups'] = {k:{'checked':v['checked'],'latest':max(v['days'])}
                               for k,v in pickups.CURRENT['feeds'].items()}
            meta.update(expected_count=1 + len(expected), full_ts=data.get('full_ts'),
                        hourly_gap=bool(data.get('hourly_gap')), rank_sig=data_rank_sig(data),
                        regions=region_signatures(data),
                        restoring=not raw and bool(COOKIE) and time.time()-STATS.start < 150,
                        complete=bool(expected) and names == expected | {'data.json'})
            self._send(200, json.dumps({'ok': True, 'has_snapshot': meta.get('count', 0) > 0, **meta}, ensure_ascii=False))
            return
        if path == '/live/data.json':
            with LIVE_LOCK:
                buf = LIVE_FILES.get('data.json')
            if buf is not None:
                self._send(200, buf, 'application/json; charset=utf-8')
            elif OFFLINE:
                data = STORE._result()
                self._send(200 if data.get('ok') else 503, json_bytes(data))
            else:
                self._send(302, b'', 'text/plain; charset=utf-8', {'Location': STATIC_DATA_BASE + 'data.json'})
            return
        if path.startswith('/live/trends/'):
            name = path[len('/live/trends/'):]
            if not TREND_NAME.fullmatch(name):
                self._send(404, json.dumps({'ok': False, 'error': 'not found'}))
                return
            rel = 'trends/' + name
            with LIVE_LOCK:
                buf = LIVE_FILES.get(rel)
            if buf is not None:
                if name.endswith('_hourly.json') and q.get('window'):
                    self._send_window(json.loads(buf), q['window'][0])
                else:
                    self._send_cacheable(buf)
            elif OFFLINE:
                file = STATIC_DIR / rel
                if file.is_file():
                    self._send_cacheable(file.read_bytes())
                else:
                    self._send(404, json_bytes({'ok': False, 'error': '暂无本地数据'}))
            else:
                self._send(302, b'', 'text/plain; charset=utf-8', {'Location': STATIC_DATA_BASE + rel})
            return
        if path.startswith('/up/'):
            name = path[len('/up/'):]
            if not re.match(r'^[0-9A-Za-z_\-]+\.png$', name):
                self._send(404, json.dumps({'ok': False, 'error': 'not found'}))
                return
            encoded = pickups.CURRENT['images'].get(name)
            if encoded:
                buf = base64.b64decode(encoded)
            else:
                fp = os.path.join(BASE, 'up', name)
                if not os.path.isfile(fp):
                    if OFFLINE:
                        self._send(404, b'')
                        return
                    self._send(302, b'', 'text/plain; charset=utf-8', {'Location': STATIC_DATA_BASE + 'up/' + name})
                    return
                with open(fp, 'rb') as f:
                    buf = f.read()
            private = self.path.startswith('/admin/')
            # 地址里的版本号与当前内容一致时内容不可变，浏览器可长期缓存；否则每次回源确认，未变返回 304。
            if q.get('v') == [_digest(buf)]:
                cache = ('private' if private else 'public') + ', max-age=31536000, immutable'
            else:
                cache = ('private' if private else 'public') + ', no-cache'
            self._send_image(buf, cache)
            return
        if path == '/favicon.ico':
            self._send(204, b'')
            return
        self._send(404, json.dumps({'ok': False, 'error': 'not found'}))

    def crawl_status(self):
        with LIVE_LOCK:
            data = _LIVE_API_CACHE.get('data', {})
            return dict(limit=health.gate.state(), full=data.get('full_ts'),
                        snapshot=LIVE_META.get('fetched_ts'),
                        checked=LIVE_META.get('hourly_checked_at'),
                        pending=LIVE_META.get('hourly_unresolved'),
                        requested=LIVE_META.get('hourly_requested'),
                        low=LIVE_META.get('hourly_low_priority'),
                        reused=LIVE_META.get('hourly_reused', 0),
                        delayed=LIVE_META.get('hourly_delayed', 0),
                        gap=bool(data.get('hourly_gap')),
                        files=len(LIVE_FILES), expected=len(expected_trends(data))+1)

    def do_POST(self):
        # 拒绝上传时请求体可能尚未消费，不能复用该连接。
        self.close_connection = True
        path = self.path.partition('?')[0]
        if path.startswith('/admin/'):
            owner_stats.handle(self, path, OWNER, STATS)
            return
        if path not in ('/api/ingest', '/api/ingest-data', '/api/ingest-health', '/api/ingest-export'):
            self._send(404, json.dumps({'ok': False, 'error': 'not found'}))
            return
        key = (self.headers.get('X-Ingest-Key') or '').strip()
        if not INGEST_KEY or not key or not key.isascii() or not hmac.compare_digest(key, INGEST_KEY):
            self._send(403, json.dumps({'ok': False, 'error': 'forbidden'}))
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except Exception:
            length = 0
        if (self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1
                or length <= 0 or length > MAX_UPLOAD):
            self._send(413, json.dumps({'ok': False, 'error': 'bad length'}))
            return
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError('incomplete upload')
            if path == '/api/ingest-health':
                packet = json.loads(body)
                if not isinstance(packet, dict) or length > 4096:
                    raise ValueError
                counts, probes, limit = (packet.get(k, {}) for k in ('counts','probes','limit'))
                if not all(isinstance(v,dict) for v in (counts, probes, limit)) or any(
                        k not in COUNTRIES or type(v) is not int or v not in (0,1,2) for k,v in probes.items()):
                    raise ValueError
                before = health.gate.state()
                health.gate.adopt(limit)
                current = health.gate.state()
                meter = packet.get('meter')
                STATS.record_crawl(counts, probes, current if current != before else {}, meter=meter)
                _remember_probe(packet.get('observation'), time.time())
                self._send(200, json_bytes(dict(ok=True, limit=current, ack=(meter or {}).get('source'))))
                return
            if path == '/api/ingest-export':
                with LIVE_LOCK:
                    files = LIVE_FILES.copy()
                if not files:
                    raise ValueError
                self._send(200, _pack_snapshot(files), 'application/gzip')
                return
            if path == '/api/ingest-data':
                meta = _apply_live_rank_data(json.loads(body))
            else:
                meta = _apply_live_bundle(body, require_complete=True)
        except (ValueError, EOFError, gzip.BadGzipFile, zlib.error, tarfile.TarError, RecursionError, UnicodeDecodeError):
            self._send(400, json_bytes({'ok': False, 'error': '快照无效、过旧或不完整'}))
            return
        except OSError:
            self._send(503, json_bytes({'ok': False, 'error': '无法接收或保存快照'}))
            return
        self._send(200, json.dumps({'ok': True, 'files': meta.get('count', 0), 'complete': meta.get('complete', True), 'bytes': length, 'ts': meta.get('ts', 0), 'data_fetched_at': meta.get('data_fetched_at', '')}, ensure_ascii=False))


def find_running():
    """并行检查已有实例，不让 Windows 上空闲端口的超时累加。"""
    def check(port):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=0.25)
        try:
            conn.request('GET', '/api/ping')
            j = json.loads(conn.getresponse().read(1024))
            if isinstance(j, dict) and j.get('ok') and j.get('app') == 'qimai-live' and bool(j.get('offline')) == OFFLINE:
                return port
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        return None

    with ThreadPoolExecutor(max_workers=15) as pool:
        return next((p for p in pool.map(check, range(PORT_START, PORT_START + 30)) if p), None)


def local_server():
    for port in range(PORT_START, PORT_START + 30):
        try:
            return ThreadingHTTPServer(('127.0.0.1', port), Handler)
        except OSError:
            continue
    raise RuntimeError('找不到可用的本地端口')


def main():
    # Render / 云平台：按平台注入的 PORT 监听公网地址
    env_port = os.environ.get('PORT')
    if OFFLINE or not env_port:
        pickups.CURRENT = pickups.restore(pickups.CURRENT, STATIC_DIR / 'pickups.json')
        publish_pickups()
    if env_port and not OFFLINE:
        port = int(env_port)
        httpd = ThreadingHTTPServer(('0.0.0.0', port), Handler)
        httpd.daemon_threads = True
        health.gate.sink = STATS.record_crawl
        archive = owner_stats.start_archive(STATS, STATS_KEY) if OWNER.enabled else None
        if archive:
            def shutdown_stats(*_):
                threading.Thread(target=httpd.shutdown, daemon=True).start()
            signal.signal(signal.SIGTERM, shutdown_stats)
        threading.Thread(target=pickups.worker, args=(publish_pickups,STATIC_DATA_BASE), daemon=True).start()
        if COOKIE:
            threading.Thread(target=_hourly_worker, daemon=True).start()
        print('二游畅销榜云服务已启动: 0.0.0.0:%d' % port, flush=True)
        print('静态数据源:', STATIC_DATA_BASE, flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
            if archive:
                STATS.stopping.set()
                STATS.signal.set()
                archive.join(timeout=18)
        return
    runp = find_running()
    if runp:
        url = 'http://127.0.0.1:%d/' % runp
        print('二游畅销榜实时服务已在运行:', url, flush=True)
        if '--no-browser' not in sys.argv:
            webbrowser.open(url)
        return
    httpd = local_server()
    url = 'http://127.0.0.1:%d/' % httpd.server_port
    print('二游畅销榜服务已启动:', url, flush=True)
    if COOKIE:
        threading.Thread(target=warm_loop, args=(STORE,), daemon=True).start()
        UPDATES.ensure_updates(GAMES)
    else:
        print('本地快照模式，实时抓取已关闭', flush=True)
    if '--no-browser' not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('bye', flush=True)
    finally:
        httpd.server_close()


if __name__ == '__main__':
    main()
