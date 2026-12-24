# -*- coding: utf-8 -*-
"""GitHub Actions 云端监视刷新循环。

不再每分钟全量抓取：每隔约 5 分钟只用一次轻量 appinfo 请求探测七麦榜单快照时间
（appRealTimeRanks.rank.time），只有快照时间变化时才执行一轮全量构建并上传 Render。
任务分段存活期间持续监视，长时间无变化几乎不消耗请求量。
"""
import os
import signal
import subprocess
import sys
import time
from datetime import datetime

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import refresh_once

PROBE_APPS = (
    ('1467190251', 'cn'),  # 原神
    ('1523037824', 'cn'),  # 崩坏：星穹铁道
)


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


def fetch_current_snapshot():
    """读取 Render 当前线上快照的七麦快照时间，作为本次任务的初始基准。"""
    base = (os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
    try:
        r = requests.get(base + '/live/data.json?ts=%d' % int(time.time()), timeout=(5, 15))
        if r.status_code == 200:
            data = r.json() or {}
            snap = str(data.get('snapshot') or '')
            if snap:
                return snap
    except Exception:
        pass
    return ''


def probe_qimai():
    """轻量探测：只请求 1 个 appinfo，取七麦榜单全局刷新时间。"""
    import serve
    last_err = ''
    for aid, country in PROBE_APPS:
        try:
            url = serve.sign([{'path': '/app/appinfo', 'params': {'appid': aid, 'country': country}}])[0]
            r = serve.http_get_json(url, timeout=(3, 8))
        except Exception as e:
            last_err = str(e)[:200]
            continue
        if isinstance(r, dict) and r.get('code') == 10000:
            ai = r.get('appInfo') or {}
            art = ai.get('appRealTimeRanks') or {}
            rank = art.get('rank') if isinstance(art, dict) else None
            snap = (rank or {}).get('time') if isinstance(rank, dict) else ''
            if snap:
                return str(snap), ''
            last_err = 'empty snapshot time'
        else:
            msg = str((r or {}).get('msg') or (r or {}).get('code') or 'bad response')
            last_err = msg[:160]
            if '账号异常' in msg or '半小时后重试' in msg or 'rate limited' in msg:
                return None, last_err
    return None, last_err or 'probe failed'


def run_cycle():
    t0 = time.time()
    env = os.environ.copy()
    env['TZ'] = 'Asia/Shanghai'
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
    dt = time.time() - t0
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
    interval = env_int('PROBE_INTERVAL_SECONDS', 300)
    start = time.monotonic()
    deadline = start + minutes * 60
    cycles = 0
    last_snap = fetch_current_snapshot()
    log('watch start max_minutes=%s probe_seconds=%s max_cycles=%s last_snap=%s now=%s' % (
        minutes, interval, max_cycles, last_snap or '-', now_bj().strftime('%Y-%m-%d %H:%M:%S')))

    while time.monotonic() < deadline and cycles < max_cycles:
        probe_start = time.time()
        snap, err = probe_qimai()
        if not snap:
            log('probe failed err=%s' % err)
            cool = 31 * 60 if is_rate_limit(err) else interval
            remain = deadline - time.monotonic()
            if remain > 0:
                time.sleep(min(cool, remain))
            continue
        if last_snap and snap == last_snap:
            log('probe unchanged snap=%s' % snap)
            remain = deadline - time.monotonic()
            wait_s = probe_start + interval - time.time()
            if wait_s > 0 and remain > 0:
                time.sleep(min(wait_s, remain))
            continue

        log('snapshot changed last=%s new=%s; build' % (last_snap or '-', snap))
        ok = run_cycle()
        if ok:
            last_snap = snap
            cycles += 1
            log('snapshot refreshed snap=%s cycles=%s' % (snap, cycles))
        else:
            tail = last_refresh_log()
            log('refresh failed tail=%s' % tail)
            if is_rate_limit(tail):
                cool = 31 * 60
            elif 'BUILD_TIMEOUT' in tail:
                cool = 5 * 60
            else:
                cool = interval
            remain = deadline - time.monotonic()
            if remain > 0 and cool > 0:
                time.sleep(min(cool, remain))

        remain = deadline - time.monotonic()
        wait_s = probe_start + interval - time.time()
        if wait_s > 0 and remain > 0:
            time.sleep(min(wait_s, remain))

    log('watch end cycles=%s last_snap=%s' % (cycles, last_snap or '-'))
    try:
        with open(refresh_once.LOG_PATH, encoding='utf-8', errors='replace') as f:
            for line in f.readlines()[-10:]:
                print('R | ' + line.rstrip(), flush=True)
    except Exception:
        pass


if __name__ == '__main__':
    main()