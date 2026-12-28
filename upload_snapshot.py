# -*- coding: utf-8 -*-
"""把 static_build.py 生成的静态目录打包上传到 Render 的实时快照接口。"""
import hashlib
import io
import os
import sys
import json
from pathlib import Path
import tarfile
import time

import requests
from rank_io import expected_trends, has_ranks, is_timestamp, load_cookie, TREND_NAME, MAX_UPLOAD

BASE = os.path.dirname(os.path.abspath(__file__))
RENDER_BASE = (os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')


def make_bundle(dist_dir):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz', compresslevel=1) as tf:
        data_path = os.path.join(dist_dir, 'data.json')
        if not os.path.isfile(data_path):
            raise FileNotFoundError('data.json not found in ' + dist_dir)
        data = json.loads(Path(data_path).read_bytes())
        if not has_ranks(data) or not is_timestamp(data.get('fetched_ts')):
            raise ValueError('无有效排名，取消上传')
        active = {(str(g['id']), country) for country, group in data.get('countries', {}).items()
                  for g in group['games'] if g.get('appid')}
        tf.add(data_path, arcname='data.json')
        trend_dir = os.path.join(dist_dir, 'trends')
        if os.path.isdir(trend_dir):
            for fn in sorted(os.listdir(trend_dir)):
                match = TREND_NAME.fullmatch(fn)
                if not match or (active and match.groups()[:2] not in active):
                    continue
                fp = os.path.join(trend_dir, fn)
                if os.path.isfile(fp) and not os.path.islink(fp):
                    tf.add(fp, arcname='trends/' + fn)
        required = expected_trends(data)
        if not required or set(tf.getnames()) != required | {'data.json'}:
            raise ValueError('趋势文件不完整，取消上传')
    if buf.tell() > MAX_UPLOAD:
        raise ValueError('快照压缩后超过上传上限')
    return buf.getvalue()


def upload(dist_dir, retries=2, timeout=(5, 60), *, publish_bundle=False):
    cookie = load_cookie()
    if not cookie:
        raise RuntimeError('missing QIMAI_COOKIE / cookie.txt')
    key = hashlib.sha256(cookie.encode('utf-8')).hexdigest()
    body = make_bundle(dist_dir)
    if publish_bundle:
        # 只包含已经公开的 data.json 和当前游戏的趋势文件。
        (Path(dist_dir) / 'snapshot.tar.gz').write_bytes(body)
    with tarfile.open(fileobj=io.BytesIO(body), mode='r:gz') as archive:
        count = len(archive.getnames())
    last_err = None
    for attempt in range(retries + 1):
        try:
            r = requests.post(
                RENDER_BASE + '/api/ingest',
                data=body,
                headers={'Content-Type': 'application/gzip', 'X-Ingest-Key': key},
                timeout=timeout, allow_redirects=False,
            )
            if r.status_code == 200:
                result = r.json()
                if isinstance(result, dict) and result.get('ok') is True and result.get('files') == count:
                    return result, len(body)
                last_err = '服务器未确认保存快照'
            else:
                last_err = 'HTTP %s' % r.status_code
                if r.status_code < 500 and r.status_code not in (408, 429):
                    break
        except Exception as e:
            last_err = str(e)[:200]
        if attempt < retries:
            time.sleep(2)
    raise RuntimeError('upload failed: ' + str(last_err))


if __name__ == '__main__':
    dist = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.join(BASE, 'dist_static')
    res, size = upload(dist, publish_bundle='--publish-bundle' in sys.argv[2:])
    print('uploaded snapshot bytes=%d files=%s fetched_at=%s' % (size, res.get('files'), res.get('data_fetched_at')))