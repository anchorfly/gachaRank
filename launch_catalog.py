"""Combine the hand-maintained list with confirmed App Store releases. No network at import."""
import json
from pathlib import Path
import re

from rank_io import RETIRED_IDS

ROOT = Path(__file__).resolve().parent
REGIONS = ('cn', 'jp', 'kr', 'tw', 'us')


def read(name):
    return json.loads((ROOT / name).read_bytes())


def check_title(name):
    if not isinstance(name, str) or not re.fullmatch(r'[\w ·・：:！!？?（）()《》\-—.]{2,48}', name):
        raise ValueError('invalid game title')


def check_region(country, appid):
    if country not in REGIONS or not re.fullmatch(r'[1-9][0-9]{5,11}', appid):
        raise ValueError('invalid storefront or app id')


def check_calendar(scope, slug):
    if scope not in (*REGIONS, 'all', 'default') or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,60}', slug):
        raise ValueError('invalid pickup calendar')


def combine(games, stores, additions):
    games, stores = list(games), dict(stores)
    owned = {g['id'] for g in games} | {str(v) for m in stores.values() for v in m.values() if v}
    calendars = {}
    for gid, entry in additions.items():
        if gid in RETIRED_IDS:
            continue
        check_title(entry['name'])
        regions = entry['regions']
        if regions.get('cn') != gid or owned.intersection(regions.values()):
            raise ValueError('duplicate or inconsistent store ID')
        for country, appid in regions.items():
            check_region(country, appid)
        owned.update(regions.values())
        games.append({'id': gid, 'name': entry['name']})
        stores[gid] = {c:i for c,i in regions.items() if c != 'cn'}
        feeds = entry['calendars']
        if 'all' in feeds and len(feeds) > 1:
            raise ValueError('mixed global and regional calendars')
        for scope, slug in feeds.items():
            check_calendar(scope, slug)
            calendars[gid + '/' + scope] = slug
    return games, stores, calendars


GAMES, STORES, CALENDARS = combine(read('games.json'), read('country_appids.json'), read('auto_games.json'))
