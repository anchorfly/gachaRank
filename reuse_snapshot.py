"""纯展示层发布复用实时趋势，保留真实采集时间。"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

import requests

from rank_io import expected_trends, is_timestamp, json_bytes, load_cookie, MAX_UPLOAD


def presentation_only(before):
    if not re.fullmatch('[a-f0-9]{40}', before):
        return False
    diff = subprocess.run(['git','diff','--name-only','-z',before,'HEAD'],
                          capture_output=True, check=False)
    if diff.returncode:
        return False
    return all(p in ('README.md','index.html','up_timeline.json','owner_stats.py',
                     'pickups.py','pickup_sources.py','cloud_banners.py','pickup_seed.json','reuse_snapshot.py',
                     'serve.py','rank_io.py')
               or p.startswith(('owner/','up/','tests/'))
               for p in diff.stdout.decode().split('\0') if p)


def prepare(body, out):
    import serve
    import static_build
    if not body or len(body) > MAX_UPLOAD:
        raise ValueError('invalid size')
    files, data = serve._extract_live_bundle(body)
    now = time.time()
    if (not is_timestamp(data.get('full_ts')) or not data['full_ts'] <= data['fetched_ts'] <= now+60
            or now - data['full_ts'] > 26*3600 or data.get('hourly_gap')
            or files.keys() != expected_trends(data) | {'data.json'}):
        raise ValueError('stale or incomplete snapshot')
    for c in serve.COUNTRIES:
        expected = [(str(g['id']),serve.appid_for(g['id'],c) or '') for g in serve.GAMES
                    if g.get('kind') != 'app' or serve.appid_for(g['id'],c)]
        actual = [(g['id'],g['appid']) for g in data['countries'][c]['games']]
        if actual != expected:
            raise ValueError('catalog changed')
    data['published_ts'] = now
    files['data.json'] = json_bytes(data)
    packed = serve._pack_snapshot(files)
    (out/'trends').mkdir(parents=True,exist_ok=True)
    for name,raw in files.items():
        (out/name).write_bytes(raw)
    (out/'snapshot.tar.gz').write_bytes(packed)
    static_build.write_frontend(out)
    print('Reused',len(files),'files, observed',data['fetched_at'])


def main():
    if not presentation_only(os.getenv('BEFORE','')):
        return
    from upload_snapshot import RENDER_BASE
    key = hashlib.sha256(load_cookie().encode()).hexdigest()
    try:
        response = requests.post(RENDER_BASE+'/api/ingest-export', json={},
                                 headers={'X-Ingest-Key':key}, timeout=(5,20), allow_redirects=False)
        if response.status_code != 200:
            raise ValueError
        prepare(response.content,Path('dist'))
    except (ValueError,KeyError,TypeError,OSError,requests.RequestException) as exc:
        print('Snapshot unavailable, using full build:',type(exc).__name__)
        return
    with open(os.environ['GITHUB_OUTPUT'],'a',encoding='utf-8') as f:
        print('reused=true',file=f)


if __name__ == '__main__':
    main()
