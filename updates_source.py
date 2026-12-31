# -*- coding: utf-8 -*-
"""
游戏更新时间来源
------------------------------------------------
旧的“更新时间”直接取七麦 appinfo 的 App Store 版本日期，存在两个问题：
1. App Store 接口给的是 UTC 日期，北京时间凌晨发布时会提前一天（原神 7.3 / 鸣潮 4.0 等）；
2. 不少老游戏靠热更新/资源更新，App Store 安装包长期不提审（奇迹暖暖等），日期严重滞后。

本模块改为：
- 主来源：TapTap 官方论坛的版本更新/维护公告（解析公告里的实际维护更新日期）；
- 官方补充：阴阳师官网公告列表（每周维护更新公告）、FGO 国服官网公告（维护公告与公告内的内容开放节点）；
- 基线：App Store 官方 lookup 接口的 currentVersionReleaseDate（按北京时间换算）；
- 更新节点：官方公告日期 + 七麦版本历史里的主版本号（x.y.0，UTC 日期 +1 天）+ App Store 最新版本日期。

缓存写入 updates_cache.json，默认 12 小时内复用；过期后在后台刷新，不阻塞页面。
"""
import copy
import html
import json
import os
import re
import threading
import time
from datetime import datetime, date, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter
from rank_io import atomic_write_json

TZ8 = timezone(timedelta(hours=8))


def now_bj():
    return datetime.now(TZ8)

BASE = os.path.dirname(os.path.abspath(__file__))
UPDATES_FILE = os.path.join(BASE, 'updates_cache.json')
MAP_FILE = os.path.join(BASE, 'taptap_map.json')
VERSIONS_FILE = os.path.join(BASE, 'versions_cache.json')
UP_TIMELINE_FILE = os.path.join(BASE, 'up_timeline.json')

TTL = 12 * 3600
TT_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'
XUA = 'V=1&PN=WebApp&LANG=zh_CN&VN_CODE=100000000&LOC=CN&PLT=PC&DS=Android'
TT_FORUM = 'https://www.taptap.cn/webapiv2/forum-feed-search/v1/by-keyword'
TT_KWS = ['更新公告', '维护公告', '版本更新', '更新说明', '更新维护']
WORKERS = 8

ALIAS_APPID = {
    '1569029742': '1467190251',   # 云·原神 -> 原神
    '6475038985': '1523037824',   # 云·星穹铁道 -> 崩坏：星穹铁道
    '6503421200': '1606359076',   # 云·绝区零 -> 绝区零
    '6478398975': '6450693428',   # 云·鸣潮 -> 鸣潮
}

_LOCK = threading.Lock()
_REFRESHING = False
_CACHE = None
_CACHE_TS = 0.0
_UP_TIMELINES = None


def reload_pickups():
    global _UP_TIMELINES
    with _LOCK:
        _UP_TIMELINES = None


def _read_up_timelines():
    global _UP_TIMELINES
    with _LOCK:
        if _UP_TIMELINES is None:
            try:
                with open(UP_TIMELINE_FILE, encoding='utf-8') as f:
                    raw = json.load(f)
                import pickups
                _UP_TIMELINES = pickups.timeline(raw, pickups.CURRENT)[0] if isinstance(raw, dict) else {}
            except Exception:
                _UP_TIMELINES = {}
        return _UP_TIMELINES


def _timeline_array(raw, country='cn'):
    if isinstance(raw, dict):
        arr = raw.get(country) if country else None
        if arr is None:
            arr = raw.get('default', raw.get('cn', []))
        return arr if isinstance(arr, list) else []
    return raw if isinstance(raw, list) else []


def _up_change_dates(aid, country='cn'):
    """返回某游戏真实换 UP / 开新卡池的日期列表，没有时间线的游戏返回空。"""
    timelines = _read_up_timelines()
    gid = ALIAS_APPID.get(str(aid), str(aid))
    raw = timelines.get(gid) or []
    arr = _timeline_array(raw, country)
    out = []
    for it in arr:
        if isinstance(it, (list, tuple)) and len(it) >= 2 and it[0]:
            out.append((str(it[0]), str(it[1])))
    out.sort(key=lambda x: x[0])
    return out


def _filter_by_up_timeline(aid, info, country='cn'):
    """使用已核对的时间线及云端同步的卡池节点。
    原始更新日期（维护、公告、复刻等）一律不再作为更新节点；
    没有 UP 时间线的游戏保持原逻辑。"""
    if not isinstance(info, dict):
        return info
    changes = _up_change_dates(aid, country)
    if not changes:
        return info
    arr = []
    for ds, name in changes:
        arr.append({'date': ds, 'title': '新UP ' + name, 'ct': 0, 'source': 'up'})
    out = dict(info)
    out['dates'] = arr
    today = now_bj().strftime('%Y-%m-%d')
    past = [x for x in arr if (x.get('date') or '') <= today]
    latest = past[-1] if past else None
    if latest:
        out['latest'] = latest.get('date') or ''
        out['latest_source'] = latest.get('source') or ''
        out['latest_title'] = latest.get('title') or ''
    else:
        out['latest'] = ''
        out['latest_source'] = ''
        out['latest_title'] = ''
    return out


# ---------------- 缓存读写 / 对外接口 ----------------
def _load_cache():
    global _CACHE, _CACHE_TS
    try:
        with open(UPDATES_FILE, encoding='utf-8') as f:
            raw = json.load(f)
        if isinstance(raw, dict) and isinstance(raw.get('games'), dict):
            _CACHE = raw['games']
            _CACHE_TS = float(raw.get('ts') or 0)
    except Exception:
        pass


def _read_games():
    from launch_catalog import GAMES
    return GAMES


def updates_due(games):
    with _LOCK:
        return (not _CACHE or not 0 <= time.time() - _CACHE_TS < TTL
                or any(str(g['id']) not in _CACHE for g in games if g.get('kind') != 'app'))


def refresh_updates(games):
    """静态构建与后台刷新共用同一份写入逻辑，写盘成功后再替换内存缓存。"""
    global _CACHE, _CACHE_TS
    cache = build_updates_cache(games)
    if cache.get('games'):
        atomic_write_json(UPDATES_FILE, cache)
        with _LOCK:
            _CACHE = cache['games']
            _CACHE_TS = cache['ts']
    return len(cache.get('games', {}))


def ensure_updates(games=None):
    global _REFRESHING
    games = games or _read_games()
    if not updates_due(games):
        return
    with _LOCK:
        if _REFRESHING:
            return
        _REFRESHING = True
    try:
        threading.Thread(target=_refresh_worker, args=(games,), daemon=True).start()
    except RuntimeError:
        with _LOCK:
            _REFRESHING = False
        raise


def _refresh_worker(games):
    global _REFRESHING
    try:
        refresh_updates(games)
    except (OSError, ValueError):
        pass
    finally:
        with _LOCK:
            _REFRESHING = False


def get_update(appid, country='cn'):
    info = (_CACHE or {}).get(str(appid)) or {}
    return _filter_by_up_timeline(appid, info, country)


def get_update_dates(appid, country='cn'):
    info = get_update(appid, country) or {}
    return [x.get('date') for x in (info.get('dates') or []) if x.get('date')]


# ---------------- 日期解析 ----------------
FULL = r'(20\d{2})\s*[年/.\-]\s*(\d{1,2})\s*[月/.\-]\s*(\d{1,2})\s*日?'
MD = r'(\d{1,2})\s*月\s*(\d{1,2})\s*日'
DATE = r'(?:' + FULL + r'|' + MD + r')'
RE_FULL = re.compile(FULL)
RE_DATE = re.compile(DATE)
RE_TIME_LABEL = re.compile(r'(?:更新维护时间|更新开始时间|维护时间|更新时间|维护更新开始时间|停服维护时间|维护更新时段|更新维护时段|实施时间|开启时间|开放时间)[^0-9]{0,14}' + DATE)
RE_WILL_BE = re.compile(r'(?:将于|预计于|预计将于|将在|定于|即将于|会于|会在|计划于)[^，。；;\n]{0,12}' + DATE)
RE_VERB_BEFORE = re.compile(r'(?:版本更新|更新维护|停服更新|维护更新|版本开启|版本上线|更新公告|维护公告|更新说明|更新完成|已更新)')
RE_VERB_AFTER = re.compile(DATE + r'.{0,14}(?:更新|维护|开启|上线)')
RE_TITLE_FALLBACK = re.compile(r'版本更新公告|更新公告|维护公告|更新说明|停服维护公告|停机维护公告|版本开启|版本上线|版本平衡性调整|更新完成公告')
RE_TITLE_SKIP = re.compile(r'预告|前瞻|预下载|情报')
RE_OFFICIAL_V = re.compile(r'官方|运营|制作组|团队|小助手|版主|GM|管理员|社区|客服|协会')
RE_OFFICIAL_A = re.compile(r'官方|运营|制作组|团队|小助手|版主|院司|协会')
RE_NOT_OFFICIAL_V = re.compile(r'视频作者|玩赏家|攻略|主播|UP主')
RE_YYS_LINK = re.compile(r'<a href="//yys\.163\.com/gonggao/(\d{4})(\d{2})(\d{2})/[^"]+" title="([^"]*?(\d{1,2})月(\d{1,2})日维护更新公告)"')
RE_HTML_TAG = re.compile(r'<[^>]+>')
RE_FGO_STOP = re.compile(r'为止|截止|结束|关闭|删除|关闭时间')
RE_FGO_START = re.compile(r'开始|开幕|开放|登场|出现|上线|举办|追加|实装|公开|维护后|实施|开启|更新')
RE_FGO_MAINT = re.compile(r'维护|更新')
RE_MAJOR_VER = re.compile(r'^\d+(\.\d+)?$')


def _infer_date(y, m, d, ct):
    try:
        if y:
            return date(int(y), int(m), int(d))
        cd = datetime.fromtimestamp(ct, TZ8).date()
        best = None
        for yy in (cd.year - 1, cd.year, cd.year + 1):
            try:
                c = date(yy, int(m), int(d))
            except Exception:
                continue
            if best is None or abs((c - cd).days) < abs((best - cd).days):
                best = c
        return best
    except Exception:
        return None


def parse_update_date(p):
    title = p.get('title') or ''
    summary = p.get('summary') or ''
    ct = p.get('ct') or 0
    if not ct:
        return None
    try:
        ct = int(ct)
        if ct > 100_000_000_000:
            ct //= 1000
        cdate = datetime.fromtimestamp(ct, TZ8).date()
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    text = title + '\n' + summary
    cands = []

    def add(d, pri):
        if not d:
            return
        delta = (d - cdate).days
        if -3 <= delta <= 45:
            cands.append((pri, delta, d))

    def dates_in(seg):
        out = []
        for m in RE_DATE.finditer(seg):
            g = m.groups()
            d = _infer_date(g[0], g[1], g[2], ct) if g[0] else _infer_date(None, g[3], g[4], ct)
            if d:
                out.append(d)
        return out

    for m in RE_TIME_LABEL.finditer(text):
        g = m.groups()
        add(_infer_date(g[0], g[1], g[2], ct) if g[0] else _infer_date(None, g[3], g[4], ct), 10)
    for d in dates_in(title):
        add(d, 9)
    for m in RE_WILL_BE.finditer(text):
        g = m.groups()
        add(_infer_date(g[0], g[1], g[2], ct) if g[0] else _infer_date(None, g[3], g[4], ct), 8)
    for m in RE_VERB_BEFORE.finditer(text):
        for d in dates_in(text[m.end():m.end() + 55]):
            add(d, 7)
    for m in RE_VERB_AFTER.finditer(text):
        g = m.groups()
        add(_infer_date(g[0], g[1], g[2], ct) if g[0] else _infer_date(None, g[3], g[4], ct), 7)
    if not cands:
        if RE_TITLE_FALLBACK.search(title) and not RE_TITLE_SKIP.search(title):
            add(cdate, 5)
    if not cands:
        return None
    cands.sort(key=lambda x: (-x[0], abs(x[1] - 1)))
    return cands[0][2]


HARD_BAD = re.compile(r'停止更新|停止运营|停运|关服|恢复更新|活动跃迁|唤取|卡池|礼包|优惠|问卷|反馈|补偿|中奖|开奖|直播|鉴赏|皮肤|时装|套装|角色|CG|壁纸|表情包|福利|预约|抽奖|云游戏|下载安装|客户端下载|版本已更新至|新闻|公告解读')
SOFT_BAD = re.compile(r'前瞻|情报|预告|预下载')
GOOD = re.compile(r'更新公告|维护公告|更新说明|维护说明|更新维护|维护更新|停服更新|停服维护|停机维护|停机更新|更新通知|更新的通知|更新预告|维护预告|版本更新|版本开启|版本上线|版本前瞻|更新前瞻|更新内容|更新介绍|版本维护|版本平衡性调整|版本调整|更新情报|维护通知|维护结束|停服维护结束|内容更新|更新完成')
STRONG = re.compile(r'版本更新|更新公告|维护公告|更新说明|更新维护|维护更新|停服更新|停服维护|停机维护|停机更新|更新通知|版本开启|版本上线|版本平衡性调整|更新预告|维护预告')


def _officialish(p, name):
    v = p.get('vreason') or ''
    a = p.get('author') or ''
    if RE_OFFICIAL_V.search(v):
        return True
    if RE_OFFICIAL_A.search(a):
        return True
    if v and name in v and not RE_NOT_OFFICIAL_V.search(v):
        return True
    if a == name:
        return True
    # 少数官方运营/社区账号没有认证标识，但长期发布官方模板公告
    if name == '火环' and a in ('阿尔法', '黄金鸮商会'):
        return True
    if name == '物华弥新' and a == '桃不掉了':
        return True
    if name == '行界' and a == '叮叮当':
        return True
    return False


def _keep_post(p, name):
    t = p.get('title') or ''
    if HARD_BAD.search(t):
        return False
    if not _officialish(p, name):
        return False
    if SOFT_BAD.search(t) and not STRONG.search(t):
        return False
    return bool(GOOD.search(t))


# ---------------- 网络抓取 ----------------
_TT_LOCAL = threading.local()


def _tt_session():
    s = getattr(_TT_LOCAL, 's', None)
    if s is None:
        s = requests.Session()
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=0)
        s.mount('https://', adapter)
        s.mount('http://', adapter)
        s.headers.update({'User-Agent': TT_UA, 'Accept': 'application/json'})
        _TT_LOCAL.s = s
    return s


def fetch_tt_posts(ttid):
    if not ttid:
        return []
    s = _tt_session()
    seen = {}
    for kw in TT_KWS:
        try:
            r = s.get(TT_FORUM, params={'kw': kw, 'sort': 'created', 'app_id': str(ttid), 'limit': '30', 'X-UA': XUA}, timeout=(3, 8))
            if r.status_code != 200:
                continue
            j = r.json()
        except Exception:
            continue
        for it in ((j.get('data') or {}).get('list') or []):
            m = it.get('moment') or {}
            top = ((m.get('extended_entities') or {}).get('topics') or [{}])[0]
            au = (m.get('author') or {}).get('user') or {}
            ver = au.get('verified') or {}
            pid = str(m.get('id') or '')
            ct = m.get('created_time') or m.get('publish_time') or 0
            if not pid or not ct:
                continue
            seen[pid] = {
                'id': pid,
                'title': (top.get('title') or (m.get('sharing') or {}).get('title') or '').strip(),
                'summary': (top.get('summary') or '').strip()[:1200],
                'ct': int(ct),
                'author': (au.get('name') or '').strip(),
                'vreason': (ver.get('reason') or '').strip(),
            }
        time.sleep(0.04)
    return list(seen.values())


def fetch_appstore_date(appid, country='cn'):
    try:
        r = _tt_session().get('https://itunes.apple.com/lookup', params={'id': str(appid), 'country': country}, timeout=(3, 8))
        res = r.json().get('results') or []
        if not res:
            return '', ''
        x = res[0]
        raw = x.get('currentVersionReleaseDate') or ''
        dt = datetime.strptime(raw, '%Y-%m-%dT%H:%M:%SZ') + timedelta(hours=8)
        return dt.strftime('%Y-%m-%d'), x.get('version') or ''
    except Exception:
        return '', ''


def fetch_yys_updates(today):
    """阴阳师官网公告列表：抓取近一年每周的维护更新公告日期"""
    out = {}
    with requests.Session() as s:
        s.headers.update({'User-Agent': TT_UA})
        for page in range(1, 16):
            url = 'https://yys.163.com/m/gonggao/' if page == 1 else 'https://yys.163.com/m/gonggao/index_%d.html' % page
            try:
                r = s.get(url, timeout=(3, 8))
                r.encoding = 'utf-8'
                t = r.text
            except Exception:
                break
            found = 0
            for m in RE_YYS_LINK.finditer(t):
                try:
                    py, pm, pd, title, mm, dd = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4), int(m.group(5)), int(m.group(6))
                    pub = date(py, pm, pd)
                    d = date(pub.year, mm, dd)
                    if (pub - d).days > 20:
                        d = date(pub.year + 1, mm, dd)
                    elif (d - pub).days > 180:
                        d = date(pub.year - 1, mm, dd)
                    if d > today + timedelta(days=1) or (today - d).days > 400:
                        continue
                    ds = d.strftime('%Y-%m-%d')
                    out[ds] = {'date': ds, 'title': title[:70], 'ct': 0, 'source': 'official'}
                    found += 1
                except Exception:
                    continue
            if page > 1 and found == 0:
                break
    return list(out.values())


FGO_APPID = '1108397779'
FGO_NEWS_LIST = 'https://api.biligame.com/news/list.action'
FGO_NEWS_DETAIL = 'https://api.biligame.com/news/%s.action'


def _fgo_plain_text(raw):
    t = RE_HTML_TAG.sub('\n', raw or '')
    return html.unescape(t)


def _fgo_detail_milestones(nid, pub, today, title, session=None):
    """解析 FGO 官方公告里的内容开放节点（例如终章公告中的 12/23 团体战）。
    只取公告发布日之后、今天之前且带开始/开放等语义的日期，排除截止/结束日期。"""
    try:
        client = session or _tt_session()
        r = client.get(FGO_NEWS_DETAIL % str(nid), headers={'User-Agent': TT_UA, 'Accept': 'application/json'}, timeout=(3, 8))
        if r.status_code != 200:
            return []
        body = r.json()
        content = ((body.get('data') or {}).get('content') or '')
    except Exception:
        return []
    if not content:
        return []
    text = _fgo_plain_text(content)
    ct = int(datetime(pub.year, pub.month, pub.day, 12, 0, tzinfo=TZ8).timestamp())
    out = {}
    for m in RE_DATE.finditer(text):
        g = m.groups()
        d = _infer_date(g[0], g[1], g[2], ct) if g[0] else _infer_date(None, g[3], g[4], ct)
        if not d or d < pub or d > today:
            continue
        ctx = text[max(0, m.start() - 36):m.end() + 50]
        if RE_FGO_STOP.search(ctx):
            continue
        if not RE_FGO_START.search(ctx):
            continue
        ds = d.strftime('%Y-%m-%d')
        if ds not in out:
            out[ds] = {'date': ds, 'title': title[:70], 'ct': 0, 'source': 'official'}
    return list(out.values())


def fetch_fgo_updates(today):
    """FGO 国服官网公告：维护公告标题直接给出维护日期，近期公告正文补充内容开放时间。"""
    cutoff = today - timedelta(days=400)
    items, seen = [], set()
    out = {}
    with requests.Session() as s:
        s.headers.update({'User-Agent': TT_UA, 'Accept': 'application/json'})
        for page in range(1, 13):
            try:
                r = s.get(FGO_NEWS_LIST, params={
                    'gameExtensionId': '45', 'positionId': '2', 'pageNum': str(page),
                    'pageSize': '30', 'typeId': '',
                }, timeout=(3, 8))
                if r.status_code != 200:
                    break
                j = r.json()
            except Exception:
                break
            data = j.get('data') or []
            if not data:
                break
            recent_in_page = 0
            for it in data:
                nid = str(it.get('id') or '')
                created = str(it.get('createTime') or '')
                title = (it.get('title') or '').strip()
                if not nid:
                    continue
                try:
                    pub = datetime.strptime(created[:10], '%Y-%m-%d').date()
                except Exception:
                    continue
                if pub < cutoff:
                    continue
                recent_in_page += 1
                if nid in seen:
                    continue
                seen.add(nid)
                items.append({'id': nid, 'title': title, 'pub': pub})
            if page > 1 and recent_in_page == 0:
                break
        for it in items:
            title, pub, nid = it['title'], it['pub'], it['id']
            if not title or pub > today:
                continue
            if RE_FGO_MAINT.search(title) and not RE_TITLE_SKIP.search(title):
                ds = None
                m = RE_FULL.search(title)
                if m:
                    try:
                        ds = date(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime('%Y-%m-%d')
                    except Exception:
                        ds = None
                if not ds:
                    ds = pub.strftime('%Y-%m-%d')
                try:
                    dd = date.fromisoformat(ds)
                except Exception:
                    dd = None
                if dd and dd <= today and (today - dd).days <= 400:
                    out[ds] = {'date': ds, 'title': title[:70], 'ct': 0, 'source': 'official'}
            if (today - pub).days <= 21:
                for x in _fgo_detail_milestones(nid, pub, today, title, session=s):
                    prev = out.get(x['date'])
                    if prev is None or len(x['title']) > len(prev.get('title') or ''):
                        out[x['date']] = x
    return sorted(out.values(), key=lambda x: x['date'])


def _add_days(ds, n):
    try:
        return (date.fromisoformat(ds) + timedelta(days=n)).strftime('%Y-%m-%d')
    except Exception:
        return ds


def _build_one(g, today, taptap_map, versions_cache):
    name, aid = g['name'], g['id']
    names = {}
    posts = []
    if name == '阴阳师':
        for x in fetch_yys_updates(today):
            names[x['date']] = x
    elif aid == FGO_APPID:
        for x in fetch_fgo_updates(today):
            names[x['date']] = x
    else:
        ttid = taptap_map.get(aid) or 0
        posts = fetch_tt_posts(ttid) if ttid else []
    for p in posts:
        if not _keep_post(p, name):
            continue
        ud = parse_update_date(p)
        if not ud or ud > today:
            continue
        if (today - ud).days > 400:
            continue
        ds = ud.strftime('%Y-%m-%d')
        prev = names.get(ds)
        if prev is None or (p.get('ct') or 0) > (prev.get('ct') or 0):
            names[ds] = {'date': ds, 'title': p['title'][:70], 'ct': p.get('ct') or 0, 'source': 'taptap'}
    # 七麦版本历史作为主版本节点兜底（UTC 日期 +1 天为北京时间）
    vhist = (versions_cache.get(aid) or {}).get('data') or []
    for v in vhist:
        ds = v.get('date')
        ver = str(v.get('version') or '')
        if not ds:
            continue
        if not (ver.endswith('.0') or RE_MAJOR_VER.match(ver)):
            continue
        ds2 = _add_days(ds, 1)
        try:
            dd = date.fromisoformat(ds2)
        except Exception:
            continue
        if dd > today or (today - dd).days > 400:
            continue
        if ds2 not in names:
            names[ds2] = {'date': ds2, 'title': ('版本 ' + ver) if ver else '版本更新', 'ct': 0, 'source': 'qimai'}
    # App Store 官方版本日期（北京时间）
    # 只有当公告源没有覆盖到该日期（或它比公告最新日期更新）时才加节点；
    # 否则会把“商店安装包重新提审日”误当成内容更新节点（如奇迹暖暖 13.1.0 包 7/21 提审、实际 6/18 已更新）。
    ad, av = fetch_appstore_date(aid, g.get('primary') or 'cn')
    if ad:
        try:
            dd = date.fromisoformat(ad)
        except Exception:
            dd = None
        forum_latest = ''
        for x in names.values():
            if x.get('source') in ('taptap', 'official') and x.get('date', '') > forum_latest:
                forum_latest = x['date']
        if dd and dd <= today and (not forum_latest or ad > forum_latest):
            # 官方内容更新后 1-2 天内上架的商店小版本（如鸣潮 4.0 次日 4.0.1）只是商店跟进，不是新的内容更新日
            try:
                gap_from_forum = (dd - date.fromisoformat(forum_latest)).days if forum_latest else None
            except Exception:
                gap_from_forum = None
            if not (gap_from_forum is not None and 0 <= gap_from_forum <= 2):
                if ad not in names:
                    names[ad] = {'date': ad, 'title': ('App Store 版本 ' + av).strip(), 'ct': 0, 'source': 'appstore'}
    arr = sorted(names.values(), key=lambda x: x['date'])
    latest = arr[-1]['date'] if arr else ''
    info = {
        'latest': latest,
        'latest_source': arr[-1]['source'] if arr else '',
        'latest_title': arr[-1]['title'] if arr else '',
        'dates': arr,
    }
    return aid, info


def build_updates_cache(games=None):
    from launch_catalog import CALENDARS
    games = games or _read_games()
    today = now_bj().date()
    try:
        with open(MAP_FILE, encoding='utf-8') as f:
            taptap_map = json.load(f)
    except Exception:
        taptap_map = {}
    try:
        with open(VERSIONS_FILE, encoding='utf-8') as f:
            versions_cache = json.load(f)
    except Exception:
        versions_cache = {}
    previous = _CACHE or {}
    out = {}
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        # 有人工时间线的游戏直接读取时间线，云游戏复用本体数据。
        futures = {}
        ids = {g['id'] for g in games}
        for game in games:
            if game.get('kind') == 'app':
                continue
            aid = game['id']
            if ALIAS_APPID.get(aid) in ids:
                continue
            # 新接入的分服日程可能不全，未接入的区服继续使用版本日期。
            if _up_change_dates(aid) and not any(k.startswith(aid + '/') for k in CALENDARS):
                out[aid] = _filter_by_up_timeline(aid, {})
            else:
                futures[ex.submit(_build_one, game, today, taptap_map, versions_cache)] = aid
        for f in as_completed(futures):
            aid = futures[f]
            try:
                _, info = f.result()
            except Exception:
                info = {}
            old = previous.get(aid) or {}
            if old.get('latest') and old['latest'] > (info.get('latest') or ''):
                out[aid] = old
            elif info:
                out[aid] = info
    for cid, baseid in ALIAS_APPID.items():
        if baseid in out:
            out[cid] = copy.deepcopy(out[baseid])
    return {
        'ts': time.time(),
        'updated_at': now_bj().strftime('%Y-%m-%d %H:%M:%S'),
        'games': out,
    }


# 载入磁盘缓存（供服务启动时直接读取）
_load_cache()
