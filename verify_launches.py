"""Gate newly discovered storefronts on the same queries used by the daily snapshot."""
from copy import deepcopy
import json
import subprocess

import launch_catalog as catalog
from rank_io import atomic_write_bytes


def ready(gid, country, appid):
    import serve
    if not serve.COOKIE or serve.health.gate.blocked():
        return False
    params = {'appid': appid, 'country': country}
    urls = serve.sign([{'path':'/app/rank','params':dict(params, device='iphone')},
                       {'path':'/app/appinfo','params':params}])
    if serve.parse_rank(serve.http_get_json(urls[0]))[0] is None:
        return False
    if country == 'cn':
        meta = serve.parse_appinfo(serve.http_get_json(urls[1]))
        if not meta or not meta.get('icon'):
            return False
        quarter = serve.fetch_trend(gid, '3m', fresh=True, country=country, include_hourly=True)
        if not serve._valid_trend(quarter, f'{gid}_{country}_3m.json'):
            return False
        hourly = quarter.get('hourly')
    else:
        hourly = serve.fetch_hourly_window_payload(gid, country, 91)
    if not serve._valid_trend(hourly, f'{gid}_{country}_hourly.json'):
        return False
    year = serve.fetch_trend(gid, 'year', fresh=True, country=country)
    return serve._valid_trend(year, f'{gid}_{country}_year.json')


def checked(previous, proposed):
    allowed = deepcopy(proposed)
    for gid, game in proposed.items():
        existing = previous.get(gid, {}).get('regions', {})
        for country in catalog.REGIONS:
            if country not in game['regions'] or country in existing:
                continue
            try:
                if ready(gid, country, game['regions'][country]):
                    continue
            except Exception as exc:
                print('Rank check failed', gid, country, type(exc).__name__)
            print('::warning::Pending rank or trend data', gid, country)
            if country == 'cn':
                del allowed[gid]
                break
            item = allowed[gid]
            del item['regions'][country]
            item['calendars'].pop(country, None)
            if len(item['regions']) == 1:
                item['calendars'].pop('default', None)
    return allowed


if __name__ == '__main__':
    previous = json.loads(subprocess.check_output(['git', 'show', 'HEAD:auto_games.json'], cwd=catalog.ROOT))
    verified = checked(previous, catalog.read('auto_games.json'))
    catalog.combine(catalog.read('games.json'), catalog.read('country_appids.json'), verified)
    atomic_write_bytes(catalog.ROOT/'auto_games.json',
                       (json.dumps(verified, ensure_ascii=False, indent=2, sort_keys=True)+'\n').encode())
