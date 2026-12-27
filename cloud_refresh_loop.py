# -*- coding: utf-8 -*-
"""GitHub Actions 云端监视刷新循环。

按七麦小时榜的更新规律探测：北京时间每天 01/04/07/10/13/16/19/22 点后的
40 分钟内每 10 分钟探测一次，其余时段每 30 分钟一次。探测改用整榜接口
/rank/index：每个国家总榜+游戏总榜各最多 4 页，所有地区一轮约 40 次请求，
替代逐个游戏请求 /app/rank 的 138 次探测。

榜单数值变化并稳定后，优先把已拿到的整榜结果增量上传到 Render，只更新
data.json（并给主站已有趋势补当前点），不再每次变化都全量重抓几百个趋势；
只有增量上传失败时才回退到全量构建。每日 01:10 的 Pages 构建负责全量刷新趋势。
遇到限流时指数退避，不再立即结束交接到下一轮而产生连环探测。
"""
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime

import requests
from rank_io import has_ranks

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import refresh_once
import rank_list

HTTP = requests.Session()
UPDATE_HOURS = (1, 4, 7, 10, 13, 16, 19, 22)


def env_int(name, default):
    try:
        return max(1, int(os.environ.get(name, str(default)) or str(default)))
    except ValueError:
        return default


def now_bj():
    return datetime.now(refresh_once.TZ)


def log(msg):
    print('[cloud] %s' % msg, flush=True)


def probe_delay_seconds(dt, active_interval, quiet_interval, window_minutes=40):
    """返回下一次榜单探测前应等待的秒数，dt 为北京时间。

    七麦小时榜的主要变化集中在每天 01/04/07/10/13/16/19/22 点。更新时段
    （每小时前 window_minutes 分钟）用较短间隔，其余时段降频；如果下一个
    更新时段比常规间隔更早到来，则提前到更新时段开始附近探测。
    """
    if dt.hour in UPDATE_HOURS and dt.minute < window_minutes:
        return max(1, active_interval)
    minute_of_day = dt.hour * 60 + dt.minute + dt.second / 60.0
    waits = []
    for hour in UPDATE_HOURS:
        delta = (hour * 60 - minute_of_day) % 1440
        if delta <= 0:
            delta += 1440
        waits.append(delta * 60)
    return max(1, min(quiet_interval, min(waits)))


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
    return rank_list.data_rank_sig(data)


def ping_render():
    """顺手保活 Render 免费实例，避免长时间无请求休眠。"""
    base = (os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
    try:
        HTTP.get(base + '/api/ping?ts=%d' % int(time.time()), timeout=(3, 10))
    except Exception:
        pass


def fetch_current_signature():
    """读取 Render 当前线上快照的榜单指纹，作为本次任务的初始基准。"""
    base = (os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
    try:
        r = HTTP.get(base + '/live/data.json?ts=%d' % int(time.time()), timeout=(5, 20))
        if r.status_code == 200:
            sig = data_rank_sig(r.json())
            if sig:
                return sig
    except Exception:
        pass
    return ''


def read_local_snapshot_sig():
    """读取本轮刚构建完成的 data.json 指纹，避免因探测时个别超时回填旧值导致重复构建。"""
    path = os.path.join(refresh_once.DIST_DIR, 'data.json')
    try:
        with open(path, encoding='utf-8') as f:
            return data_rank_sig(json.load(f))
    except Exception:
        return ''


def probe_rank_signature():
    """用七麦整榜接口探测榜单指纹，同时返回排名映射供增量上传复用。"""
    try:
        maps, err = rank_list.fetch_rank_maps(workers=env_int('PROBE_WORKERS', 8))
    except Exception as exc:
        return '', None, 'probe error (%s)' % type(exc).__name__
    if not maps:
        return '', None, err or 'rank list failed'
    pairs = rank_list.pairs_from_maps(maps)
    if not pairs:
        return '', None, 'empty tracked pairs'
    return rank_list.pairs_signature(pairs), maps, ''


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
    max_cycles = env_int('MAX_CYCLES_PER_JOB', 12)
    active_interval = env_int('ACTIVE_PROBE_INTERVAL_SECONDS', 600)
    quiet_interval = env_int('QUIET_PROBE_INTERVAL_SECONDS', 1800)
    active_window = env_int('ACTIVE_WINDOW_MINUTES', 40)
    min_build = env_int('MIN_BUILD_INTERVAL_SECONDS', 1800)
    base_backoff = env_int('RATE_LIMIT_BACKOFF_SECONDS', 1800)
    rate_backoff = base_backoff
    start = time.monotonic()
    deadline = start + minutes * 60
    cycles = 0
    pending_sig = ''
    last_full_build = None
    last_sig = fetch_current_signature()
    log('watch start max_minutes=%s active_probe=%ss quiet_probe=%ss window=%smin min_build=%ss max_cycles=%s base_sig=%s now=%s' % (
        minutes, active_interval, quiet_interval, active_window, min_build, max_cycles,
        (last_sig[:12] if last_sig else '-'), now_bj().strftime('%Y-%m-%d %H:%M:%S')))

    def sleep_until_deadline(seconds):
        remain = deadline - time.monotonic()
        wait = min(seconds, remain)
        if wait > 0:
            time.sleep(wait)

    def next_probe_wait():
        return probe_delay_seconds(now_bj(), active_interval, quiet_interval, active_window)

    while time.monotonic() < deadline and cycles < max_cycles:
        ping_render()
        try:
            sig, maps, err = probe_rank_signature()
        except Exception as exc:
            sig, maps, err = '', None, 'probe error (%s)' % type(exc).__name__
        if not sig:
            pending_sig = ''
            log('probe failed err=%s' % err)
            if is_rate_limit(err):
                wait = max(1, min(rate_backoff, int(deadline - time.monotonic())))
                log('rate limited; backoff %ss' % wait)
                sleep_until_deadline(wait)
                rate_backoff = min(rate_backoff * 2, 7200)
            else:
                sleep_until_deadline(next_probe_wait())
            continue
        rate_backoff = base_backoff

        if last_sig and sig == last_sig:
            pending_sig = ''
            log('probe unchanged sig=%s' % sig[:12])
            sleep_until_deadline(next_probe_wait())
            continue

        if pending_sig != sig:
            pending_sig = sig
            log('rank data changed last=%s new=%s; settle wait' % (
                last_sig[:12] if last_sig else '-', sig[:12]))
            sleep_until_deadline(next_probe_wait())
            continue

        log('rank data stable last=%s new=%s; update' % (
            last_sig[:12] if last_sig else '-', sig[:12]))
        pending_sig = ''
        try:
            updated, res = rank_list.refresh_render_data(maps)
            last_sig = data_rank_sig(updated) or sig
            cycles += 1
            log('rank list increment ok sig=%s cycles=%s fetched_at=%s' % (
                last_sig[:12], cycles, res.get('data_fetched_at')))
            sleep_until_deadline(next_probe_wait())
            continue
        except Exception as exc:
            log('increment update failed err=%s; try full build' % str(exc)[:160])

        if last_full_build is not None:
            cooldown_left = min_build - (time.monotonic() - last_full_build)
            if cooldown_left > 0:
                log('full build cooldown=%.0fs; wait' % cooldown_left)
                sleep_until_deadline(min(cooldown_left, next_probe_wait()))
                continue

        ok = run_cycle()
        if ok:
            last_full_build = time.monotonic()
            built_sig = read_local_snapshot_sig()
            last_sig = built_sig or sig
            cycles += 1
            log('snapshot full rebuilt sig=%s cycles=%s' % (last_sig[:12], cycles))
        else:
            tail = last_refresh_log()
            log('refresh failed tail=%s' % tail)
            if is_rate_limit(tail):
                wait = max(1, min(rate_backoff, int(deadline - time.monotonic())))
                log('refresh rate limited; backoff %ss' % wait)
                sleep_until_deadline(wait)
                rate_backoff = min(rate_backoff * 2, 7200)
            elif 'BUILD_TIMEOUT' in tail:
                sleep_until_deadline(5 * 60)
            else:
                sleep_until_deadline(next_probe_wait())
            continue

        sleep_until_deadline(next_probe_wait())

    log('watch end cycles=%s last_sig=%s' % (cycles, last_sig[:12] if last_sig else '-'))
    try:
        with open(refresh_once.LOG_PATH, encoding='utf-8', errors='replace') as f:
            for line in f.readlines()[-10:]:
                print('R | ' + line.rstrip(), flush=True)
    except Exception:
        pass


if __name__ == '__main__':
    main()