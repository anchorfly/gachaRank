# -*- coding: utf-8 -*-
"""GitHub Actions 云端监视刷新循环。

不再高频全量抓取：每分钟探测一次所有跟踪游戏的榜单数值指纹，
只有榜单数值真的发生变化时才执行一轮全量构建（含趋势）并上传 Render。
"""
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests
from rank_io import has_ranks

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import refresh_once

HTTP = requests.Session()


def env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, str(default)) or str(default)))
    except ValueError:
        return default


def now_bj():
    return datetime.now(refresh_once.TZ)


def log(msg):
    print('[cloud] %s' % msg, flush=True)


def last_refresh_log():
    try:
        with open(refresh_once.LOG_PATH, encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        for line in reversed(lines):
            line = line.strip()
            if line:
                return line
    except Exception:
        pass
    return ''


def data_rank_sig(data):
    if not has_ranks(data):
        return ''
    cs = data.get('countries')
    if not isinstance(cs, dict) or not cs:
        return ''
    rows = []
    for country in sorted(cs.keys()):
        games = (cs.get(country) or {}).get('games') or []
        rows.append([country, [[str(g.get('id')), g.get('rank')] for g in games]])
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()


def ping_render():
    """顺手保活 Render 免费实例，避免长时间无请求休眠。"""
    base = (os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
    try:
        HTTP.get(base + '/api/ping?ts=%d' % int(time.time()), timeout=(3, 10))
    except Exception:
        pass


def fetch_current_signature():
    """读取 Render 当前线上快照的榜单指纹和数值缓存，作为本次任务的初始基准。"""
    base = (os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
    cache = {}
    try:
        r = HTTP.get(base + '/live/data.json?ts=%d' % int(time.time()), timeout=(5, 20))
        if r.status_code == 200:
            d = r.json()
            sig = data_rank_sig(d)
            for country, cobj in (d.get('countries') or {}).items():
                for g in (cobj or {}).get('games') or []:
                    cache[(country, str(g.get('id')))] = g.get('rank') or []
            if sig:
                return sig, cache
    except Exception:
        pass
    return '', cache


def read_local_snapshot_sig():
    """读取本轮刚构建完成的 data.json 指纹与缓存，避免因探测时个别超时回填旧值导致重复构建。"""
    path = os.path.join(refresh_once.DIST_DIR, 'data.json')
    cache = {}
    try:
        with open(path, encoding='utf-8') as f:
            d = json.load(f)
        sig = data_rank_sig(d)
        for country, cobj in (d.get('countries') or {}).items():
            for g in (cobj or {}).get('games') or []:
                cache[(country, str(g.get('id')))] = g.get('rank') or []
        return sig, cache
    except Exception:
        return '', cache


def probe_rank_signature(cache):
    """只抓轻量榜单请求并计算数值指纹，不抓趋势也不构建。"""
    import serve
    items = []
    keys = []
    for g in serve.GAMES:
        aid = str(g['id'])
        for country in serve.COUNTRIES:
            rid = serve.appid_for(aid, country)
            if not rid:
                continue
            items.append({'path': '/app/rank', 'params': {'appid': rid, 'country': country, 'device': 'iphone'}})
            keys.append((aid, country))
    try:
        urls = serve.sign(items)
    except Exception as e:
        return '', 'sign fail: ' + str(e)[:160]
    results = {}
    with ThreadPoolExecutor(max_workers=serve.WORKERS) as ex:
        fmap = {ex.submit(serve.http_get_json, u): k for u, k in zip(urls, keys)}
        for fut in as_completed(fmap):
            results[fmap[fut]] = fut.result()

    countries = {}
    ok = 0
    bad = 0
    first_err = ''
    rate_limited = False
    new_cache = {}
    for country in serve.COUNTRIES:
        arr = []
        for g in serve.GAMES:
            aid = str(g['id'])
            rid = serve.appid_for(aid, country) or ''
            if not rid:
                vals = []
            else:
                r = results.get((aid, country))
                cols, vals = serve.parse_rank(r)
                if cols is None:
                    bad += 1
                    r = r if isinstance(r, dict) else {}
                    msg = str(r.get('msg') or ('code=%s' % r.get('code')))[:120]
                    if is_rate_limit(msg):
                        rate_limited = True
                        first_err = msg
                    elif not first_err:
                        first_err = msg
                    vals = cache.get((country, aid), [])
                else:
                    ok += 1
                    new_cache[(country, aid)] = vals
            arr.append([aid, vals])
        countries[country] = arr
    if rate_limited or bad > max(1, len(items) // 10) or ok < max(1, int(len(items) * 0.9)):
        return '', 'rank incomplete ok=%d bad=%d need=%d err=%s' % (ok, bad, len(items), first_err)
    cache.update(new_cache)
    rows = [[country, countries[country]] for country in sorted(countries.keys())]
    sig = hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
    return sig, ''


def run_cycle():
    t0 = time.monotonic()
    env = os.environ.copy()
    env['TZ'] = 'Asia/Shanghai'
    env['PYTHONUTF8'] = '1'
    env['FORCE_META'] = '1'
    args = [sys.executable, os.path.join(BASE, 'refresh_once.py'), '--force']
    p = subprocess.Popen(
        args,
        cwd=BASE,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        errors='replace',
        start_new_session=True,
    )
    try:
        out, err = p.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except Exception:
            p.kill()
        try:
            p.communicate(timeout=5)
        except Exception:
            pass
        log('cycle timeout tail=%s' % last_refresh_log())
        return False
    dt = time.monotonic() - t0
    out = (out or '').strip().replace('\n', ' | ')[:300]
    err = (err or '').strip().replace('\n', ' | ')[:300]
    tail = last_refresh_log()
    log('cycle rc=%s %.1fs tail=%s out=%s err=%s' % (p.returncode, dt, tail, out, err))
    return p.returncode == 0


def is_rate_limit(text):
    return ('账号异常' in text) or ('半小时后重试' in text) or ('rate limited' in text)


def main():
    minutes = env_int('MAX_LOOP_MINUTES', 330)
    max_cycles = env_int('MAX_CYCLES_PER_JOB', 30)
    interval = env_int('PROBE_INTERVAL_SECONDS', 60)
    start = time.monotonic()
    deadline = start + minutes * 60
    cycles = 0
    last_sig, probe_cache = fetch_current_signature()
    log('watch start max_minutes=%s probe_seconds=%s max_cycles=%s base_sig=%s now=%s' % (
        minutes, interval, max_cycles, (last_sig[:12] if last_sig else '-'), now_bj().strftime('%Y-%m-%d %H:%M:%S')))

    while time.monotonic() < deadline and cycles < max_cycles:
        ping_render()
        probe_start = time.monotonic()
        try:
            sig, err = probe_rank_signature(probe_cache)
        except Exception as exc:
            sig, err = '', 'probe error (%s)' % type(exc).__name__
        if not sig:
            log('probe failed err=%s' % err)
            if is_rate_limit(err):
                log('rate limited; hand off to successor runner')
                break
            cool = interval
            remain = deadline - time.monotonic()
            if remain > 0:
                time.sleep(min(cool, remain))
            continue
        if last_sig and sig == last_sig:
            log('probe unchanged sig=%s' % sig[:12])
            remain = deadline - time.monotonic()
            wait_s = probe_start + interval - time.monotonic()
            if wait_s > 0 and remain > 0:
                time.sleep(min(wait_s, remain))
            continue

        log('rank data changed last=%s new=%s; build' % (last_sig[:12] if last_sig else '-', sig[:12]))
        ok = run_cycle()
        if ok:
            built_sig, built_cache = read_local_snapshot_sig()
            if built_sig:
                last_sig = built_sig
                probe_cache.update(built_cache)
            else:
                last_sig = sig
            cycles += 1
            log('snapshot refreshed sig=%s cycles=%s' % (last_sig[:12], cycles))
        else:
            tail = last_refresh_log()
            log('refresh failed tail=%s' % tail)
            if is_rate_limit(tail):
                log('refresh rate limited; hand off to successor runner')
                break
            elif 'BUILD_TIMEOUT' in tail:
                cool = 5 * 60
            else:
                cool = interval
            remain = deadline - time.monotonic()
            if remain > 0 and cool > 0:
                time.sleep(min(cool, remain))

        remain = deadline - time.monotonic()
        wait_s = probe_start + interval - time.monotonic()
        if wait_s > 0 and remain > 0:
            time.sleep(min(wait_s, remain))

    log('watch end cycles=%s last_sig=%s' % (cycles, last_sig[:12] if last_sig else '-'))
    try:
        with open(refresh_once.LOG_PATH, encoding='utf-8', errors='replace') as f:
            for line in f.readlines()[-10:]:
                print('R | ' + line.rstrip(), flush=True)
    except Exception:
        pass


if __name__ == '__main__':
    main()