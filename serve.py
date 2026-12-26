# -*- coding: utf-8 -*-
"""
二游畅销榜 · 实时聚合服务
------------------------------------------------
本地 HTTP 服务：
  GET /              实时聚合榜页面（index.html）
  GET /api/data      实时抓取七麦数据并返回 JSON
                      ?fresh=1 强制刷新（默认 15 秒内复用上次结果）

每次打开页面，页面 JS 都会调用 /api/data，由本服务端实时向七麦
api.qimai.cn 发起签名请求（/app/rank 畅销榜 × iPhone/iPad + /app/appinfo），
现场聚合后返回。页面每 60 秒自动刷新一次。
"""
import json, os, sys, time, threading, subprocess, webbrowser, re, hashlib, hmac, io, tarfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone, date

TZ8 = timezone(timedelta(hours=8))


def now_bj():
    return datetime.now(TZ8)

import requests
from requests.adapters import HTTPAdapter
import updates_source as UPDATES

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, 'games.json'), encoding='utf-8') as _f:
    GAMES = json.load(_f)
PRIMARY_COUNTRY = {str(g['id']): (g.get('primary') or 'cn') for g in GAMES}
COUNTRIES = ('cn', 'jp', 'kr', 'tw', 'us')
try:
    with open(os.path.join(BASE, 'country_appids.json'), encoding='utf-8') as _f:
        COUNTRY_APPIDS = json.load(_f)
except Exception:
    COUNTRY_APPIDS = {}


def _atomic_write_json(path, obj):
    tmp = '%s.%d.%d.tmp' % (path, os.getpid(), threading.get_ident())
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)


def _atomic_write_bytes(path, data):
    tmp = '%s.%d.%d.tmp' % (path, os.getpid(), threading.get_ident())
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, path)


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


def _load_cookie():
    env_cookie = (os.environ.get('QIMAI_COOKIE') or '').strip()
    if env_cookie:
        return env_cookie
    with open(os.path.join(BASE, 'cookie.txt'), encoding='utf-8') as f:
        return f.read().strip()
COOKIE = _load_cookie()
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
    inp = json.dumps(items, ensure_ascii=False)
    p = subprocess.run(
        ['node', os.path.join(BASE, 'qimai_sign.js'), BASE],
        input=inp, capture_output=True, text=True, encoding='utf-8', timeout=60,
        creationflags=(getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0),
    )
    if p.returncode != 0:
        raise RuntimeError('sign fail: ' + (p.stderr or '')[:400])
    return json.loads(p.stdout)['urls']


def http_get_json(url, timeout=None):
    try:
        r = SESSION.get(url, timeout=timeout or REQ_TIMEOUT)
        return r.json()
    except Exception as e:
        return {'code': -1, 'msg': str(e)[:120]}


def parse_rank(resp):
    """从 /app/rank 响应里解析【畅销】这一行，返回 (cols, values)"""
    if not isinstance(resp, dict) or resp.get('code') != 10000:
        return None, None
    rt = resp.get('realTimeRank') or []
    if len(rt) < 2 or not isinstance(rt[0], list):
        return None, None
    cols = rt[0][1:]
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
    if not ai:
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
        'genre': (ai.get('genre') or {}).get('name') or '',
        'version': ai.get('version') or '',
        'release': ai.get('releaseTime') or '',
        'url': ai.get('appstore_url') or '',
        'icon': ai.get('icon') or '',
        'snap': snap,
    }


class Store:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = None          # 最近一次完整结果
        self.meta = {}            # appid -> appinfo 精简字段
        self.meta_ts = 0
        self.snapshot = ''
        self.refreshing = False
        self._done = threading.Event()
        self._done.set()
        valid_ids = {g['id'] for g in GAMES}
        try:
            with open(META_CACHE_FILE, encoding='utf-8') as f:
                raw = json.load(f)
            cache_meta = raw.get('meta') if isinstance(raw, dict) else None
            if isinstance(cache_meta, dict):
                self.meta = {k: v for k, v in cache_meta.items() if k in valid_ids and isinstance(v, dict)}
                self.meta_ts = float(raw.get('ts') or 0)
        except Exception:
            pass
        # 上一次成功抓取的完整快照：服务重启后也能第一秒返回数据
        try:
            with open(DATA_CACHE_FILE, encoding='utf-8') as f:
                raw = json.load(f)
            if isinstance(raw, dict) and raw.get('ok') and isinstance(raw.get('devices'), dict):
                games = (raw['devices'].get('iphone') or {}).get('games') or []
                if games:
                    self.data = raw
                    self.snapshot = raw.get('snapshot') or ''
        except Exception:
            pass

    def save_meta(self):
        try:
            _atomic_write_json(META_CACHE_FILE, {'ts': self.meta_ts, 'meta': self.meta})
        except Exception:
            pass

    def save_data(self, data):
        try:
            _atomic_write_json(DATA_CACHE_FILE, data)
        except Exception:
            pass

    # ---------- 实时抓取 ----------
    def refresh(self):
        t0 = time.time()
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
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            fmap = {ex.submit(http_get_json, u): k for u, k in zip(url_list, keys)}
            for f in as_completed(fmap):
                results[fmap[f]] = f.result()

            # 失败的并发快速补抓一轮（短超时；仍失败则沿用上次数据）
            bad = [k for k, v in results.items() if not isinstance(v, dict) or v.get('code') != 10000]
            if bad and time.time() - t0 < 3.5:
                retry_items = []
                retry_keys = []
                for kind, aid in bad:
                    if kind == 'info':
                        mcountry = PRIMARY_COUNTRY.get(str(aid), 'cn')
                        retry_items.append({'path': '/app/appinfo', 'params': {'appid': appid_for(aid, mcountry) or aid, 'country': mcountry}})
                        retry_keys.append((kind, aid))
                    else:
                        _, country, dev = kind.split(':', 2)
                        rid = appid_for(aid, country)
                        if not rid:
                            continue
                        retry_items.append({'path': '/app/rank', 'params': {'appid': rid, 'country': country, 'device': dev}})
                        retry_keys.append((kind, aid))
                if retry_items:
                    try:
                        retry_urls = sign(retry_items)
                    except Exception:
                        retry_urls = []
                    if retry_urls:
                        rfmap = {ex.submit(http_get_json, u, (1.2, 1.2)): k for u, k in zip(retry_urls, retry_keys)}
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
        try:
            UPDATES.ensure_updates(GAMES)
        except Exception:
            pass

        snap = ''
        for m in meta.values():
            if m.get('snap') and m['snap'] > snap:
                snap = m['snap']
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
                m = meta.get(aid) or {}
                upd = UPDATES.get_update(aid, country) or {}
                rid = appid_for(aid, country) or ''
                cols, vals = None, None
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
                        if prev and rid and prev.get('cols'):
                            cols = prev.get('cols')
                            vals = prev.get('rank')
                        else:
                            cols, vals = [], []
                arr.append({
                    'id': aid,
                    'appid': rid,
                    'name': g['name'],
                    'appname': m.get('appname') or g['name'],
                    'publisher': m.get('publisher') or '',
                    'subtitle': m.get('subtitle') or '',
                    'genre': m.get('genre') or '',
                    'version': m.get('version') or '',
                    'update_date': upd.get('latest') or m.get('version') or '',
                    'release': m.get('release') or '',
                    'url': m.get('url') or ('https://apps.apple.com/cn/app/id' + aid),
                    'icon': m.get('icon') or '',
                    'cols': cols,
                    'rank': vals,
                })
            countries[country] = {'games': arr}
        devices = {'iphone': {'games': countries['cn']['games']}}

        finished = time.time()
        data = {
            'ok': True,
            'fetched_at': datetime.fromtimestamp(finished, TZ8).strftime('%Y-%m-%d %H:%M:%S'),
            'fetched_ts': finished,
            'duration_ms': int((finished - t0) * 1000),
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
    def _claim_refresh(self):
        with self.lock:
            if self.refreshing:
                return False
            self.refreshing = True
            self._done.clear()
            return True

    def _finish_refresh(self):
        with self.lock:
            self.refreshing = False
        self._done.set()

    def _bg_refresh(self):
        try:
            newdata = self.refresh()
            if newdata.get('need_rank', 0) > 0 and newdata.get('ok_rank', 0) == 0:
                return
            with self.lock:
                self.data = newdata
            self.save_data(newdata)
        except Exception:
            pass
        finally:
            self._finish_refresh()

    def kick_refresh(self):
        if self._claim_refresh():
            threading.Thread(target=self._bg_refresh, daemon=True).start()
            return True
        return False

    def _pack(self, data, cached, age_ms, refreshing):
        out = dict(data)
        out['cached'] = bool(cached)
        out['age_ms'] = max(0, int(age_ms))
        out['refreshing'] = bool(refreshing)
        return out

    def get(self, force=False):
        """普通请求永远立即返回内存/磁盘快照，绝不等实时抓取；
        快照太旧时只触发后台线程更新，下一次请求即拿到新快照。
        仅无任何快照的首启或用户手动 fresh=1 重试才同步等待抓取完成。"""
        now = time.time()
        with self.lock:
            data = self.data
            refreshing = self.refreshing
        age = (now - data['fetched_ts']) if data is not None else None

        if data is not None and not force:
            if age >= CACHE_TTL and not refreshing:
                self.kick_refresh()
            with self.lock:
                data = self.data
                refreshing = self.refreshing
            return self._pack(data, True, (time.time() - data['fetched_ts']) * 1000, refreshing)

        if data is not None and force and age < MIN_FORCE_INTERVAL:
            return self._pack(data, True, age * 1000, refreshing)

        # 需要真正同步刷新：没有任何缓存的首启，或用户手动强制刷新
        if refreshing:
            self._done.wait(timeout=10)
            with self.lock:
                data = self.data
                refreshing = self.refreshing
            if data is None:
                return {'ok': False, 'error': '数据刷新超时，请稍后重试'}
            return self._pack(data, True, (time.time() - data['fetched_ts']) * 1000, refreshing)

        if not self._claim_refresh():
            self._done.wait(timeout=10)
            with self.lock:
                data = self.data
            if data is None:
                return {'ok': False, 'error': '数据刷新超时，请稍后重试'}
            return self._pack(data, True, (time.time() - data['fetched_ts']) * 1000, False)

        try:
            newdata = self.refresh()
            if newdata.get('need_rank', 0) > 0 and newdata.get('ok_rank', 0) == 0:
                with self.lock:
                    old = self.data
                if old is not None:
                    out = self._pack(old, True, (time.time() - old['fetched_ts']) * 1000, False)
                    out['stale'] = True
                    out['error'] = '抓取失败（全部榜单请求异常），已保留上次数据'
                    return out
                return self._pack(newdata, False, 0, False)
            with self.lock:
                self.data = newdata
            self.save_data(newdata)
            return self._pack(newdata, False, 0, False)
        except Exception as e:
            with self.lock:
                data = self.data
            if data is not None:
                out = self._pack(data, True, (time.time() - data['fetched_ts']) * 1000, False)
                out['stale'] = True
                out['error'] = str(e)[:300]
                return out
            return {'ok': False, 'error': str(e)[:500]}
        finally:
            self._finish_refresh()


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
_INDEX_CACHE = None


def public_index_html():
    global _INDEX_CACHE
    if _INDEX_CACHE is not None:
        return _INDEX_CACHE
    with open(os.path.join(BASE, 'index.html'), encoding='utf-8') as f:
        html = f.read()
    _INDEX_CACHE = html
    return html


# ---------------- 云端实时快照（由 GitHub Actions / 本地刷新进程上传） ----------------
LIVE_FILES = {}
LIVE_META = {'ts': 0, 'data_fetched_at': '', 'count': 0}
LIVE_LOCK = threading.Lock()
_LIVE_API_CACHE = {'live_ts': -1, 'fetched_at': 0.0, 'data': None, 'bytes': None, 'source': ''}
_LIVE_API_LOCK = threading.Lock()
STATIC_DATA_FALLBACK_TTL = 15
INGEST_KEY = hashlib.sha256(COOKIE.encode('utf-8')).hexdigest() if COOKIE else ''
LIVE_SNAPSHOT_FILE = os.path.join('/tmp', 'gacharank_live_snapshot.tar.gz')


def _extract_live_bundle(body):
    files = {}
    total = 0
    with tarfile.open(fileobj=io.BytesIO(body), mode='r:gz') as tf:
        for m in tf.getmembers():
            if not m.isfile() or m.size > 8 * 1024 * 1024:
                continue
            name = m.name
            while name.startswith('./'):
                name = name[2:]
            if name != 'data.json' and not re.match(r'^trends/[0-9A-Za-z_\-]+\.json$', name):
                continue
            total += m.size
            if total > 40 * 1024 * 1024:
                raise ValueError('snapshot too large')
            f = tf.extractfile(m)
            if f is None:
                continue
            files[name] = f.read()
    if 'data.json' not in files:
        raise ValueError('missing data.json')
    parsed = json.loads(files['data.json'].decode('utf-8'))
    if not isinstance(parsed, dict) or not parsed.get('ok'):
        raise ValueError('invalid data.json')
    fetched_at = parsed.get('fetched_at') or ''
    return files, fetched_at


def _apply_live_bundle(body, persist=True):
    files, fetched_at = _extract_live_bundle(body)
    now = time.time()
    with LIVE_LOCK:
        LIVE_FILES.clear()
        LIVE_FILES.update(files)
        LIVE_META.update({'ts': now, 'data_fetched_at': fetched_at, 'count': len(files)})
    with _LIVE_API_LOCK:
        _LIVE_API_CACHE['live_ts'] = -1
    if persist:
        try:
            _atomic_write_bytes(LIVE_SNAPSHOT_FILE, body)
        except Exception:
            pass


try:
    if os.environ.get('PORT') and os.path.exists(LIVE_SNAPSHOT_FILE):
        with open(LIVE_SNAPSHOT_FILE, 'rb') as _f:
            _apply_live_bundle(_f.read(), persist=False)
except Exception:
    pass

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
    except Exception as e:
        return {'ok': False, 'error': str(e)[:300]}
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
TREND_RANGES = ('week', 'month', '3m', 'year')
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
            _atomic_write_json(VERSION_CACHE_FILE, snap)
        except Exception:
            pass


def parse_cn_date(s):
    """把 2026年12月15日 解析为 2026-12-15"""
    s = (s or '').strip()
    try:
        y, rest = s.split('年', 1)
        m, rest = rest.split('月', 1)
        d = rest.replace('日', '').strip()
        return '%04d-%02d-%02d' % (int(y), int(m), int(d))
    except Exception:
        return ''


def fetch_versions(appid, pre_url=None, save=True):
    """/app/version 历史版本记录，返回 [{date,version}]（按日期升序、同日去重）"""
    now = time.time()
    with VERSION_LOCK:
        c = VERSION_CACHE.get(appid)
        if c and now - c['ts'] < VERSION_TTL:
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
        iv = int(v)
        return iv if iv > 0 else None
    if isinstance(v, str):
        s = v.strip().lstrip('#')
        if s.isdigit():
            iv = int(s)
            return iv if iv > 0 else None
    return None


TODAY_HIGH_CACHE = {}
TODAY_HIGH_LOCK = threading.Lock()
TODAY_HIGH_TTL = 600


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


def parse_today_high(j):
    """解析小时级响应，返回当天（北京时间）各条曲线的最小名次，即当日最高排名。"""
    if not isinstance(j, dict) or j.get('code') != 10000:
        return {}
    d = j.get('data') or {}
    header = d.get('table_header') or {}
    gids = [str(k) for k in header.keys()]
    today_s = now_bj().strftime('%Y-%m-%d')
    out = {}
    for row in (d.get('table') or []):
        if not isinstance(row, dict):
            continue
        ts = row.get('date')
        if not isinstance(ts, (int, float)):
            continue
        if datetime.fromtimestamp(ts / 1000.0, TZ8).strftime('%Y-%m-%d') != today_s:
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
        'step': int(step or 3600), 'series': series,
        'empty_reason': '' if series else '暂无小时排名数据',
    }
    if ts_list:
        out['start'] = datetime.fromtimestamp(ts_list[0] / 1000.0, TZ8).strftime('%Y-%m-%d')
        out['end'] = datetime.fromtimestamp(ts_list[-1] / 1000.0, TZ8).strftime('%Y-%m-%d')
    return out


def build_hourly_payload(gid_en, appid, country, order, table, step):
    """把 /app/rankMore 的 day=0 小时表整理成多日小时级静态数据。
    只保留至少有一条曲线有效的时刻，避免海外地区历史空行把文件撑大。"""
    by_ts = {}
    for row in (table or []):
        if not isinstance(row, dict):
            continue
        ts = row.get('date')
        if not isinstance(ts, (int, float)):
            continue
        ts = int(ts)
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
    except Exception as e:
        return {'ok': False, 'error': str(e)[:300]}
    if not isinstance(j, dict):
        return {'ok': False, 'error': '七麦小时级接口无响应'}
    if j.get('code') != 10000:
        msg = j.get('msg') or ''
        if j.get('code') == 20000:
            today_s = now_bj().strftime('%Y-%m-%d')
            key = '%s|%s|%s' % (appid, country, today_s)
            with TODAY_HIGH_LOCK:
                TODAY_HIGH_CACHE[key] = {'ts': time.time(), 'data': {}, 'ttl': 120}
            return build_hourly_payload(gid_en, appid, country, [], [], 3600)
        return {'ok': False, 'error': msg or '七麦小时级接口返回异常'}
    d = j.get('data') or {}
    order = _parse_rank_order(d)
    step = d.get('step') or 3600
    table = d.get('table') or []
    payload = build_hourly_payload(gid_en, appid, country, order, table, step)
    # 这份响应本身包含今天的小时数据，顺便写入当日最高排名缓存，趋势任务不用再额外请求
    today_s = now_bj().strftime('%Y-%m-%d')
    key = '%s|%s|%s' % (appid, country, today_s)
    th = parse_today_high(j)
    with TODAY_HIGH_LOCK:
        TODAY_HIGH_CACHE[key] = {'ts': time.time(), 'data': th, 'ttl': 1800 if th else 120}
    return payload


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
    with TODAY_HIGH_LOCK:
        TODAY_HIGH_CACHE[key] = {'ts': time.time(), 'data': data, 'ttl': TODAY_HIGH_TTL if data else 60}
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
    if country == 'cn':
        day_flag, echart = '0', None
    else:
        day_flag, echart = '1', '1'
    days_ago = {'week': 6, 'month': 29, '3m': 91, 'year': 364}[rng]
    sdate = today - timedelta(days=days_ago)
    edate = today
    params = {
        'appid': appid, 'country': country, 'export_type': 'app_rank', 'brand': 'grossing',
        'day': day_flag, 'appRankShow': '1', 'subclass': 'all', 'simple': '1',
        'sdate': sdate.strftime('%Y-%m-%d'), 'edate': edate.strftime('%Y-%m-%d'),
    }
    if echart is not None:
        params['rankEchartType'] = echart
    return params


DAY_CACHE = {}
DAY_LOCK = threading.Lock()
DAY_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
DAY_MONTH_INFLIGHT = {}
HOURLY_CACHE_ENABLED = True


def _parse_rank_order(d):
    header = d.get('table_header') or {}
    order = []
    seen = set()
    for it in (d.get('list') or []):
        gid = str(it.get('genre_id') or '')
        if not gid or gid in seen:
            continue
        seen.add(gid)
        order.append((gid, header.get(gid) or it.get('name') or gid))
    if not order:
        for gid, name in header.items():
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
        if len(DAY_CACHE) > 3000:
            cutoff = now - 2 * 86400
            for k in [k for k, v in DAY_CACHE.items() if v.get('ts', 0) < cutoff]:
                DAY_CACHE.pop(k, None)
        if len(DAY_CACHE) > 3500:
            ordered = sorted(DAY_CACHE.items(), key=lambda kv: kv[1].get('ts', 0))
            for k, _ in ordered[:len(DAY_CACHE) - 3000]:
                DAY_CACHE.pop(k, None)
    return out


def _store_hourly_days_from_table(gid_en, appid, country, order, table, step, ts_now=None):
    if not HOURLY_CACHE_ENABLED or not order:
        return
    gids = [g for g, _ in order]
    valid_dates = set()
    by_date = {}
    for row in (table or []):
        if not isinstance(row, dict):
            continue
        ts = row.get('date')
        if not isinstance(ts, (int, float)):
            continue
        ds = datetime.fromtimestamp(ts / 1000.0, TZ8).strftime('%Y-%m-%d')
        by_date.setdefault(ds, {})[int(ts)] = row
        if ds not in valid_dates and any(_rank_val(row.get(g)) is not None for g in gids):
            valid_dates.add(ds)
    for ds, rows_by_ts in by_date.items():
        # 七麦小时级历史只保留最近约 3 个月，更早日期整段都是空值，不能当作“该日无数据”写进按天缓存
        if ds not in valid_dates:
            continue
        _store_day_payload(appid, gid_en, country, ds, order, rows_by_ts, step, ts_now=ts_now)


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
    if country == 'cn':
        day_flag, echart = '0', None
    else:
        day_flag, echart = '1', '1'
    days_ago = {'week': 6, 'month': 29, '3m': 91, 'year': 364}[rng]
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
    key = '%s|%s|%s|%s' % (appid, country, rng, edate)
    now = time.time()
    if not fresh:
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
    except Exception as e:
        return {'ok': False, 'error': str(e)[:300]}
    base_out['duration_ms'] = int((time.time() - t0) * 1000)
    if not isinstance(j, dict):
        return {'ok': False, 'error': '七麦排名趋势接口无响应'}
    if j.get('code') != 10000:
        msg = j.get('msg') or ''
        if j.get('code') == 20000:
            # 未获取到排行数据：游戏没进畅销榜，按空数据正常返回
            out = dict(base_out, series=[], empty_reason=msg or '未获取到排行数据')
            if include_hourly and day_flag == '0':
                out['hourly'] = build_hourly_payload(gid_cn, appid, country, [], [], 3600)
            with TREND_LOCK:
                TREND_CACHE[key] = {'ts': time.time(), 'data': out}
            res = dict(out)
            res['cached'] = False
            return res
        return {'ok': False, 'error': msg or '七麦排名趋势接口返回异常'}
    d = j.get('data') or {}
    order = _parse_rank_order(d)
    table = d.get('table') or []
    step = d.get('step') or 0
    # 单次遍历完成：按天取最小名次 + （按需）按天小时缓存 + （按需）静态小时数据
    need_hourly = bool(include_hourly and day_flag == '0')
    need_day_cache = bool(day_flag == '0' and HOURLY_CACHE_ENABLED and order)
    buckets = {}
    hourly_by_ts = {} if need_hourly else None
    by_date_rows = {} if need_day_cache else None
    valid_day_dates = set() if need_day_cache else None
    for row in table:
        if not isinstance(row, dict):
            continue
        ts = row.get('date')
        if not isinstance(ts, (int, float)):
            continue
        ts_int = int(ts)
        ds = datetime.fromtimestamp(ts_int / 1000.0, TZ8).strftime('%Y-%m-%d')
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
        if isinstance(dj, dict) and dj.get('code') == 10000:
            dd = dj.get('data') or {}
            dhead = dd.get('table_header') or {}
            if not order:
                order = _parse_rank_order(dd)
            dgids = {g for g, _ in order}
            dgids.update(str(g) for g in dhead.keys())
            for row in (dd.get('table') or []):
                if not isinstance(row, dict):
                    continue
                ts = row.get('date')
                if not isinstance(ts, (int, float)):
                    continue
                ds = datetime.fromtimestamp(ts / 1000.0, TZ8).strftime('%Y-%m-%d')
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
        base_out['duration_ms'] = int((time.time() - t0) * 1000)
    dates = sorted(set(buckets.keys()) | daily_dates)
    date_ts_ms = {}
    for ds in dates:
        y, m, dd_i = (int(x) for x in ds.split('-'))
        date_ts_ms[ds] = int(datetime(y, m, dd_i, tzinfo=TZ8).timestamp() * 1000)
    today_s = now_bj().strftime('%Y-%m-%d')
    # 国服小时级表已含今天全部小时行，今日最高直接由表内取最小，无需再单独查一次今日接口
    today_high = fetch_today_high(gid_cn, country) if country != 'cn' else {}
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
    if d.get('_partial') and not is_today and now - c.get('ts', 0) >= 60:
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
        ev.wait(timeout=20)
        if not fresh:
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
        except Exception as e:
            return {'ok': False, 'error': str(e)[:300]}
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
        order = _parse_rank_order(d)
        step = d.get('step') or 3600
        by_date = {}
        for row in (d.get('table') or []):
            if not isinstance(row, dict):
                continue
            ts = row.get('date')
            if not isinstance(ts, (int, float)):
                continue
            ds = datetime.fromtimestamp(ts / 1000.0, TZ8).strftime('%Y-%m-%d')
            by_date.setdefault(ds, {})[int(ts)] = row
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


def fetch_precomputed_trend(game_id, rng='week', country='cn', fresh=False):
    """论天趋势（周/月/三个月/一年）只读预计算数据：
    优先 Render 内存里 GitHub Actions 上传的快照，其次 GitHub Pages 的静态 JSON。
    只有预计算数据缺失时才由调用方决定是否回退实时抓取。"""
    if rng not in TREND_RANGES:
        rng = 'week'
    if country not in COUNTRIES:
        country = 'cn'
    gid = str(game_id)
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
            if c and now - c['ts'] < PRE_TREND_TTL and (not buf or c.get('live_ts') == live_ts):
                out = dict(c['data'])
                out['cached'] = True
                return out
    rel = 'trends/%s_%s_%s.json' % (gid, country, rng)
    j = None
    source = ''
    if buf:
        try:
            j = json.loads(buf.decode('utf-8'))
            source = 'snapshot'
        except Exception:
            j = None
    if not isinstance(j, dict) or not j.get('ok'):
        try:
            url = STATIC_DATA_BASE + rel
            r = PUBLIC_SESSION.get(url, timeout=(2.5, 8), headers={'Cache-Control': 'no-cache'})
            if r.status_code == 200:
                j = r.json()
                source = 'static'
        except Exception:
            j = None
    if not isinstance(j, dict) or not j.get('ok'):
        return None
    out = dict(j)
    out['source'] = source
    out['cached'] = False
    with PRE_TREND_LOCK:
        PRE_TREND_CACHE[key] = {'ts': time.time(), 'live_ts': live_ts if source == 'snapshot' else -1, 'data': out}
        if len(PRE_TREND_CACHE) > 800:
            keep = sorted(PRE_TREND_CACHE.items(), key=lambda kv: kv[1].get('ts', 0))[-600:]
            PRE_TREND_CACHE.clear()
            PRE_TREND_CACHE.update(dict(keep))
    return dict(out)


def _payload_has_ranks(data):
    try:
        games = ((data.get('devices') or {}).get('iphone') or {}).get('games') or []
        for g in games:
            r = g.get('rank') or []
            if isinstance(r, list) and any(v is not None for v in r):
                return True
    except Exception:
        pass
    return False


def _live_snapshot_entry():
    with LIVE_LOCK:
        buf = LIVE_FILES.get('data.json')
        live_ts = LIVE_META.get('ts', 0)
    if buf is not None:
        with _LIVE_API_LOCK:
            if _LIVE_API_CACHE['source'] == 'live_snapshot' and _LIVE_API_CACHE['live_ts'] == live_ts and _LIVE_API_CACHE['data'] is not None:
                return _LIVE_API_CACHE['data'], _LIVE_API_CACHE['bytes']
        try:
            j = json.loads(buf.decode('utf-8'))
        except Exception:
            j = None
        if isinstance(j, dict) and j.get('ok') and _payload_has_ranks(j):
            packed = dict(j)
            packed['cached'] = True
            packed['source'] = 'live_snapshot'
            raw_bytes = json.dumps(packed, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            with LIVE_LOCK:
                cur_ts = LIVE_META.get('ts', 0)
            if cur_ts == live_ts:
                with _LIVE_API_LOCK:
                    _LIVE_API_CACHE.update({'live_ts': live_ts, 'fetched_at': time.time(), 'data': packed, 'bytes': raw_bytes, 'source': 'live_snapshot'})
            return packed, raw_bytes
    now = time.time()
    with _LIVE_API_LOCK:
        if _LIVE_API_CACHE['source'] == 'static_fallback' and _LIVE_API_CACHE['data'] is not None and (now - _LIVE_API_CACHE['fetched_at'] < STATIC_DATA_FALLBACK_TTL):
            return _LIVE_API_CACHE['data'], _LIVE_API_CACHE['bytes']
    try:
        r = PUBLIC_SESSION.get(STATIC_DATA_BASE + 'data.json', timeout=(2.5, 8), headers={'Cache-Control': 'no-cache'})
        if r.status_code == 200:
            j = r.json()
            if isinstance(j, dict) and j.get('ok') and _payload_has_ranks(j):
                packed = dict(j)
                packed['cached'] = True
                packed['source'] = 'live_snapshot'
                raw_bytes = json.dumps(packed, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                with _LIVE_API_LOCK:
                    _LIVE_API_CACHE.update({'live_ts': -1, 'fetched_at': time.time(), 'data': packed, 'bytes': raw_bytes, 'source': 'static_fallback'})
                return packed, raw_bytes
    except Exception:
        pass
    return None, None


def _live_snapshot_data():
    data, _ = _live_snapshot_entry()
    return data


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='application/json; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        if not (extra and 'Cache-Control' in extra):
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        if path == '/' or path == '/index.html':
            self._send(200, public_index_html(), 'text/html; charset=utf-8')
            return
        if path == '/api/data':
            q = parse_qs(p.query)
            force = q.get('fresh', ['0'])[0] == '1'
            # 云平台（Render 等设置了 PORT）不直连七麦，直接使用云端上传的最新快照（复用预序列化字节）
            if os.environ.get('PORT'):
                _, live_bytes = _live_snapshot_entry()
                if live_bytes is not None:
                    self._send(200, live_bytes)
                    return
            data = STORE.get(force=force)
            # 直连七麦抓取失败时，回退到 GitHub Actions 上传的最新云端快照
            if not _payload_has_ranks(data):
                live = _live_snapshot_data()
                if live is not None:
                    old = data if isinstance(data, dict) else {}
                    data = dict(live)
                    data['cached'] = True
                    data['source'] = 'live_snapshot'
                    data['refreshing'] = bool(old.get('refreshing'))
                    data['age_ms'] = old.get('age_ms', 0)
            self._send(200 if data.get('ok') else 500, json.dumps(data, ensure_ascii=False))
            return
        if path == '/api/trend':
            q = parse_qs(p.query)
            appid = (q.get('id') or q.get('appid') or [''])[0].strip()
            rng = (q.get('range') or ['week'])[0].strip()
            country = (q.get('country') or ['cn'])[0].strip().lower()
            fresh = (q.get('fresh') or ['0'])[0] == '1'
            if rng not in TREND_RANGES:
                rng = 'week'
            if country not in COUNTRIES:
                country = 'cn'
            if not appid.isdigit():
                self._send(400, json.dumps({'ok': False, 'error': 'bad appid'}))
                return
            data = fetch_precomputed_trend(appid, rng, country, fresh=fresh)
            if data is None:
                # 预计算文件缺失时兜底实时抓取（正常详情加载不会走到这里）
                data = fetch_trend(appid, rng, fresh=fresh, country=country)
                if isinstance(data, dict) and data.get('ok'):
                    data['source'] = 'live_fallback'
            self._send(200 if data.get('ok') else 500, json.dumps(data, ensure_ascii=False))
            return
        if path == '/api/day':
            q = parse_qs(p.query)
            appid = (q.get('id') or q.get('appid') or [''])[0].strip()
            country = (q.get('country') or ['cn'])[0].strip().lower()
            date_s = (q.get('date') or [now_bj().strftime('%Y-%m-%d')])[0].strip()
            fresh = (q.get('fresh') or ['0'])[0] == '1'
            if country not in COUNTRIES:
                country = 'cn'
            if not appid.isdigit():
                self._send(400, json.dumps({'ok': False, 'error': 'bad appid'}))
                return
            if not DAY_DATE_RE.match(date_s):
                self._send(400, json.dumps({'ok': False, 'error': 'bad date'}))
                return
            try:
                d_obj = datetime.strptime(date_s, '%Y-%m-%d').date()
            except Exception:
                self._send(400, json.dumps({'ok': False, 'error': 'bad date'}))
                return
            today = now_bj().date()
            if d_obj > today or (today - d_obj).days > 364:
                self._send(400, json.dumps({'ok': False, 'error': 'date out of range'}))
                return
            data = fetch_day_trend(appid, date_s, country=country, fresh=fresh)
            self._send(200 if data.get('ok') else 500, json.dumps(data, ensure_ascii=False))
            return
        if path == '/api/ping':
            self._send(200, json.dumps({'ok': True, 'app': 'qimai-live', 'time': time.time()}))
            return
        if path == '/live/status' or path == '/api/live/status':
            with LIVE_LOCK:
                meta = dict(LIVE_META)
            self._send(200, json.dumps({'ok': True, 'has_snapshot': meta.get('count', 0) > 0, **meta}, ensure_ascii=False))
            return
        if path == '/live/data.json':
            with LIVE_LOCK:
                buf = LIVE_FILES.get('data.json')
            if buf is not None:
                self._send(200, buf, 'application/json; charset=utf-8')
            else:
                self._send(302, b'', 'text/plain; charset=utf-8', {'Location': STATIC_DATA_BASE + 'data.json'})
            return
        if path.startswith('/live/trends/'):
            name = path[len('/live/trends/'):]
            if not re.match(r'^[0-9A-Za-z_\-]+\.json$', name):
                self._send(404, json.dumps({'ok': False, 'error': 'not found'}))
                return
            rel = 'trends/' + name
            with LIVE_LOCK:
                buf = LIVE_FILES.get(rel)
            if buf is not None:
                self._send(200, buf, 'application/json; charset=utf-8')
            else:
                self._send(302, b'', 'text/plain; charset=utf-8', {'Location': STATIC_DATA_BASE + rel})
            return
        if path.startswith('/up/'):
            name = path[len('/up/'):]
            if not re.match(r'^[0-9A-Za-z_\-]+\.png$', name):
                self._send(404, json.dumps({'ok': False, 'error': 'not found'}))
                return
            fp = os.path.join(BASE, 'up', name)
            if not os.path.isfile(fp):
                self._send(302, b'', 'text/plain; charset=utf-8', {'Location': STATIC_DATA_BASE + 'up/' + name})
                return
            with open(fp, 'rb') as f:
                buf = f.read()
            self._send(200, buf, 'image/png', {'Cache-Control': 'public, max-age=86400'})
            return
        if path == '/favicon.ico':
            self._send(204, b'')
            return
        self._send(404, json.dumps({'ok': False, 'error': 'not found'}))

    def do_POST(self):
        p = urlparse(self.path)
        if p.path != '/api/ingest':
            self._send(404, json.dumps({'ok': False, 'error': 'not found'}))
            return
        key = (self.headers.get('X-Ingest-Key') or '').strip()
        if not INGEST_KEY or not key or not hmac.compare_digest(key, INGEST_KEY):
            self._send(403, json.dumps({'ok': False, 'error': 'forbidden'}))
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except Exception:
            length = 0
        if length <= 0 or length > 12 * 1024 * 1024:
            self._send(413, json.dumps({'ok': False, 'error': 'bad length'}))
            return
        body = self.rfile.read(length)
        try:
            _apply_live_bundle(body, persist=True)
        except Exception as e:
            self._send(400, json.dumps({'ok': False, 'error': str(e)[:200]}, ensure_ascii=False))
            return
        with LIVE_LOCK:
            meta = dict(LIVE_META)
        self._send(200, json.dumps({'ok': True, 'files': meta.get('count', 0), 'bytes': length, 'ts': meta.get('ts', 0), 'data_fetched_at': meta.get('data_fetched_at', '')}, ensure_ascii=False))


def find_port():
    import socket
    for port in range(PORT_START, PORT_START + 30):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(('127.0.0.1', port))
            s.close()
            return port
        except OSError:
            s.close()
    raise RuntimeError('no free port')


def find_running():
    """已有本服务在运行时直接复用，避免重复起进程/端口漂移"""
    for port in range(PORT_START, PORT_START + 30):
        try:
            r = requests.get('http://127.0.0.1:%d/api/ping' % port, timeout=0.4)
            j = r.json()
            if isinstance(j, dict) and j.get('ok') and j.get('app') == 'qimai-live':
                return port
        except Exception:
            continue
    return None


def main():
    # Render / 云平台：按平台注入的 PORT 监听公网地址
    env_port = os.environ.get('PORT')
    if env_port:
        port = int(env_port)
        httpd = ThreadingHTTPServer(('0.0.0.0', port), Handler)
        httpd.daemon_threads = True
        print('二游畅销榜云服务已启动: 0.0.0.0:%d' % port, flush=True)
        print('静态数据源:', STATIC_DATA_BASE, flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        return
    runp = find_running()
    if runp:
        url = 'http://127.0.0.1:%d/' % runp
        print('二游畅销榜实时服务已在运行:', url, flush=True)
        if '--no-browser' not in sys.argv:
            webbrowser.open(url)
        return
    port = find_port()
    url = 'http://127.0.0.1:%d/' % port
    httpd = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    httpd.daemon_threads = True
    print('二游畅销榜实时服务已启动:', url, flush=True)
    # 启动后台预热线程（磁盘有旧快照也秒开，同时异步刷新到最新）
    threading.Thread(target=warm_loop, args=(STORE,), daemon=True).start()
    threading.Thread(target=lambda: UPDATES.ensure_updates(GAMES), daemon=True).start()
    if '--no-browser' not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('bye', flush=True)


if __name__ == '__main__':
    main()