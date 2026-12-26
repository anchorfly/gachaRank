# -*- coding: utf-8 -*-
"""把 static_build.py 生成的静态目录打包上传到 Render 的实时快照接口。"""
import hashlib
import io
import os
import sys
import tarfile
import time

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
RENDER_BASE = (os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')


def load_cookie():
    env_cookie = (os.environ.get('QIMAI_COOKIE') or '').strip()
    if env_cookie:
        return env_cookie
    try:
        with open(os.path.join(BASE, 'cookie.txt'), encoding='utf-8') as f:
            return f.read().strip()
    except Exception:
        return ''


def make_bundle(dist_dir):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz', compresslevel=1) as tf:
        data_path = os.path.join(dist_dir, 'data.json')
        if not os.path.isfile(data_path):
            raise FileNotFoundError('data.json not found in ' + dist_dir)
        tf.add(data_path, arcname='data.json')
        trend_dir = os.path.join(dist_dir, 'trends')
        if os.path.isdir(trend_dir):
            for fn in sorted(os.listdir(trend_dir)):
                if not fn.endswith('.json'):
                    continue
                fp = os.path.join(trend_dir, fn)
                if os.path.isfile(fp):
                    tf.add(fp, arcname='trends/' + fn)
    return buf.getvalue()


def upload(dist_dir, retries=2, timeout=(5, 60)):
    cookie = load_cookie()
    if not cookie:
        raise RuntimeError('missing QIMAI_COOKIE / cookie.txt')
    key = hashlib.sha256(cookie.encode('utf-8')).hexdigest()
    body = make_bundle(dist_dir)
    last_err = None
    for attempt in range(retries + 1):
        try:
            r = requests.post(
                RENDER_BASE + '/api/ingest',
                data=body,
                headers={'Content-Type': 'application/gzip', 'X-Ingest-Key': key},
                timeout=timeout,
            )
            if r.status_code == 200:
                return r.json(), len(body)
            last_err = 'HTTP %s %s' % (r.status_code, (r.text or '')[:160])
        except Exception as e:
            last_err = str(e)[:200]
        if attempt < retries:
            time.sleep(2)
    raise RuntimeError('upload failed: ' + str(last_err))


if __name__ == '__main__':
    dist = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.join(BASE, 'dist_static')
    res, size = upload(dist)
    print('uploaded snapshot bytes=%d files=%s fetched_at=%s' % (size, res.get('files'), res.get('data_fetched_at')))