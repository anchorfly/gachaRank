"""Discover recent CN releases. Only --apply writes the validated, data-only catalog."""
import argparse
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import re
import unicodedata

from bs4 import BeautifulSoup
import requests

import cloud_banners as banners
import launch_catalog as catalog
import pickup_sources
import pickups
from rank_io import RETIRED_IDS, atomic_write_bytes

CN = timezone(timedelta(hours=8))
STORE = 'https://itunes.apple.com'
REGION_LABEL = {'国服':'cn', '日服':'jp', '韩服':'kr', '台服':'tw', '美服':'us', '国际服':'default'}
ANIME = re.compile(r'二次元|日系动漫|日系动画风|日式动画风|日系番剧')
PLAY = re.compile(r'角色扮演|角色养成|角色收集|卡牌|开放世界|冒险|策略|战斗|RPG|动作|回合制|音游', re.I)
EXCLUDE = re.compile(r'模拟抽卡|抽卡模拟|测试服|体验服|先行服|先锋服|测试版|云游戏|云[·・]|攻略助手|壁纸|私服|国际服|渠道服')
# The first run must not sweep unrelated old titles into the established list.
START = '2026-12-31'


def norm(name):
    return re.sub(r'[\s·・:：\-—]', '', unicodedata.normalize('NFKC', name).casefold())


def warn(label, error):
    print(f'::warning::{label} ({type(error).__name__})', flush=True)


def get_json(url, **params):
    r = requests.get(url, params=params, timeout=(5, 15))
    r.raise_for_status()
    return r.json()


def chart_ids(now):
    ids = set()
    successful = 0
    since = max(START, (now - timedelta(days=30)).date().isoformat())
    for chart, genre in [('topfreeapplications',6014), ('topgrossingapplications',6014),
                         ('topfreeapplications',7014), ('topfreeapplications',7017)]:
        try:
            rows = get_json(f'{STORE}/cn/rss/{chart}/limit=100/genre={genre}/json')['feed']['entry']
            for row in rows:
                gid = row['id']['attributes']['im:id']
                release = row['im:releaseDate']['label'][:10]
                if re.fullmatch(r'[1-9][0-9]{5,11}', gid) and since <= release <= now.date().isoformat():
                    ids.add(gid)
            successful += 1
        except Exception as exc:
            warn(f'Apple chart {chart}/{genre}', exc)
    return ids, successful


def lookup(country, ids):
    result = {}
    ids = sorted(set(ids))
    for start in range(0, len(ids), 40):
        batch = ids[start:start+40]
        try:
            rows = get_json(STORE+'/lookup', country=country, id=','.join(batch))['results']
            for x in rows:
                gid = str(x['trackId'])
                if gid in batch and x.get('primaryGenreId') == 6014 and x.get('bundleId'):
                    result[gid] = x
        except Exception as exc:
            warn('App Store lookup '+country, exc)
    return result


def released(x, country, now):
    # Lookup lists preorders too. Check the offer for this product, never a recommendation.
    release = datetime.fromisoformat(x['releaseDate'].replace('Z', '+00:00'))
    if release.date() > now.date() or x.get('isPreorder'):
        return False
    if release <= now and (x.get('userRatingCount') or 0) > 0:
        return True
    gid = str(x['trackId'])
    try:
        response = requests.get(f'https://apps.apple.com/{country}/app/id{gid}', timeout=(5, 12))
        response.raise_for_status()
        page = BeautifulSoup(response.content,'html.parser',from_encoding='utf8')
        data = json.loads(page.select_one('#serialized-server-data').get_text())
        offer = data['data'][0]['data']['lockup']['offerDisplayProperties']
        return (str(offer['adamId']) == gid and offer['bundleId'] == x['bundleId']
                and offer['isPreorder'] is False)
    except Exception as exc:
        warn('Unconfirmed release '+country+'/'+gid, exc)
        return False


def calendar_index(html):
    index = defaultdict(lambda: defaultdict(set))
    for link in BeautifulSoup(html, 'html.parser').select('a[href$="-pickup-history"]'):
        match = re.fullmatch(r'/zh/([a-z0-9-]{1,60})-pickup-history', link['href'])
        block = link.find_parent('ul')
        if not match or not block or block.parent.name != 'li':
            continue
        label = block.parent.find('a', recursive=False)
        if not label:
            continue
        title = unicodedata.normalize('NFKC', label.get_text(strip=True))
        title, sep, suffix = title.partition('(')
        scope = REGION_LABEL.get(suffix.rstrip(')')) if sep else 'all'
        if scope and title.strip():
            index[norm(title)][scope].add(match[1])
    if not index:
        raise ValueError('empty game directory')
    return index


def candidates(names, index):
    by_scope = defaultdict(set)
    for name in names:
        for scope, slugs in index.get(norm(name), {}).items():
            by_scope[scope].update(slugs)
    if len(by_scope) > 1:
        by_scope.pop('all', None)
    return {k:next(iter(v)) for k,v in by_scope.items() if len(v) == 1}


def verified_calendar(slug, now):
    try:
        html = pickup_sources.download(f'{banners.BH}/zh/{slug}-pickup-history', 8_000_000).decode()
        rows = banners.embedded(html, 'rows')
        for day, name, url, end in banners.history(slug, rows, now):
            if end is not None and end <= now.timestamp():
                continue
            pickups.validate(day, name, end)
            pickups.portrait(url, {})
            return True
    except Exception as exc:
        warn('Unconfirmed character calendar '+slug, exc)
    return False


def watchlist(entries):
    result = {}
    for item in entries:
        catalog.check_title(item['name'])
        gid = item['regions']['cn'][0]
        if gid in result or datetime.fromisoformat(item['not_before']).tzinfo is None:
            raise ValueError('duplicate ID or missing time zone')
        for country, (appid, bundle) in item['regions'].items():
            catalog.check_region(country, appid)
            if not re.fullmatch(r'[a-zA-Z0-9_.-]{3,180}', bundle):
                raise ValueError('invalid bundle ID')
        for scope, slug in item.get('calendars', {}).items():
            catalog.check_calendar(scope, slug)
        result[gid] = item
    return result


def scan(previous, watch, charts, index, now):
    result = deepcopy(previous)
    owned = {g['id'] for g in catalog.GAMES} | RETIRED_IDS
    owned.update(str(i) for row in catalog.STORES.values() for i in row.values())
    titles = {norm(g['name']) for g in catalog.GAMES}
    titles.update(norm(g['name']) for g in catalog.read('retired_games.json') if g.get('name'))
    reserved = {norm(n) for w in watch.values() for n in [w['name'], *w.get('aliases', [])]}
    pending = (set(watch) | charts) - owned
    cn = lookup('cn', pending)
    for gid in sorted(pending):
        x, rule = cn.get(gid), watch.get(gid)
        if not x:
            if rule:
                warn('No listing for '+gid, ValueError())
            continue
        try:
            name = rule['name'] if rule else x['trackName'].strip()
            catalog.check_title(name)
            if norm(name) in titles or EXCLUDE.search(x['trackName']):
                continue
            verified = {}
            if rule:
                if x['bundleId'] != rule['regions']['cn'][1]:
                    raise ValueError('bundle mismatch')
                print('Watch', gid, name, 'Apple release', x.get('releaseDate'))
                if now < datetime.fromisoformat(rule['not_before']):
                    continue
            else:
                text = name + ' ' + x.get('description','')[:1000]
                since = max(START, (now - timedelta(days=30)).date().isoformat())
                if x['releaseDate'][:10] < since or norm(name) in reserved:
                    continue
                if not PLAY.search(text):
                    continue
                if not ANIME.search(text):
                    # Some games omit genre tags. Require a matching live character calendar.
                    if not re.search(r'日系|日式|动漫|番剧|动画渲染|漫画风|ACG', text, re.I):
                        continue
                    for scope, slug in candidates([name], index).items():
                        if scope in ('cn', 'all') and verified_calendar(slug, now):
                            verified[scope] = slug
                    if not verified:
                        continue
            if not released(x, 'cn', now):
                continue
            result[gid] = dict(name=name, bundle=x['bundleId'], regions={'cn':gid}, calendars=verified)
            owned.add(gid)
            titles.add(norm(name))
            print('New release', gid, name)
        except Exception as exc:
            warn('Rejected candidate '+gid, exc)

    # A global SKU may be shared. Different IDs require a pre-verified mapping.
    for country in catalog.REGIONS[1:]:
        expected = {}
        for gid, item in result.items():
            if country in item['regions'] or gid in RETIRED_IDS:
                continue
            rule = watch.get(gid)
            if rule:
                if country not in rule['regions']:
                    continue
                expected[gid] = rule['regions'][country]
            else:
                expected[gid] = (gid, item['bundle'])
        listings = lookup(country, [i for i,_ in expected.values()])
        for gid,(appid,bundle) in expected.items():
            x = listings.get(appid)
            if appid in owned and appid not in result[gid]['regions'].values():
                continue
            if x and x['bundleId'] == bundle and released(x, country, now):
                result[gid]['regions'][country] = appid
                owned.add(appid)
                print('Storefront', gid, country, appid)

    for gid, item in result.items():
        if gid in RETIRED_IDS:
            continue
        rule = watch.get(gid, {})
        options = rule.get('calendars') or candidates([item['name'], *rule.get('aliases', [])], index)
        feeds = item['calendars']
        for scope, slug in options.items():
            if scope in feeds or 'all' in feeds or (scope == 'all' and feeds):
                continue
            if scope == 'default' and len(item['regions']) == 1:
                continue
            if scope not in ('all', 'default') and scope not in item['regions']:
                continue
            if verified_calendar(slug, now):
                feeds[scope] = slug
                print('Verified UP source', gid, scope, slug)
    catalog.combine(catalog.read('games.json'), catalog.read('country_appids.json'), result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    now = datetime.now(CN)
    previous = catalog.read('auto_games.json')
    watch = watchlist(catalog.read('launch_watch.json'))
    charts, count = chart_ids(now)
    index = {}
    if previous or watch or charts:
        try:
            index = calendar_index(pickup_sources.download(banners.BH+'/zh', 8_000_000).decode())
        except Exception as exc:
            warn('Calendar directory unavailable', exc)
    updated = scan(previous, watch, charts, index, now)
    print(f'Charts {count}/4, recent IDs {len(charts)}, calendar titles {len(index)}, tracked releases {len(updated)}')
    if previous != updated and args.apply:
        atomic_write_bytes(catalog.ROOT/'auto_games.json',
                           (json.dumps(updated, ensure_ascii=False, indent=2, sort_keys=True)+'\n').encode())
    if not count and previous == updated:
        raise SystemExit('All release charts unavailable')


if __name__ == '__main__':
    main()
