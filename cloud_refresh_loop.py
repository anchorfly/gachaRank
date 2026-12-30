# -*- coding: utf-8 -*-
"""GitHub Actions 云端监视刷新循环。

全天每 5 分钟探测一次，常规探测按开始时间计时。
发现变化后独立等待 2 分钟复查，连续两次结果一致才发布。探测使用整榜接口
/rank/index：每个国家总榜+游戏总榜各最多 4 页，所有地区一轮约 40 次请求，
替代逐个游戏请求 /app/rank 的 138 次探测。

榜单数值变化并稳定后，优先把已拿到的整榜结果增量上传到 Render，只更新
data.json（并给主站已有趋势补当前点），不再每次变化都全量重抓几百个趋势；
每轮检查快照完整性和小时缺口，每日 01:20 起为延迟的 Pages 构建补做 Render 全量刷新。
遇到限流时指数退避，不再立即结束交接到下一轮而产生连环探测。
"""
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import refresh_once
import rank_list

HTTP = requests.Session()
DEFAULT_PROBE_SECONDS = 300
CONFIRM_SECONDS = 120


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
    return rank_list.data_rank_sig(data)


def fetch_current_signature():
    """读取 Render 当前线上快照的榜单指纹，防止服务重启或每日构建后仍使用进程内旧基准。"""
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


def fetch_status():
    base = (os.environ.get('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
    try:
        r = HTTP.get(base + '/live/status?ts=%d' % int(time.time()), timeout=(5, 15))
        r.raise_for_status()
        meta = r.json()
        if meta.get('ok') is not True:
            raise ValueError
        return meta
    except (requests.RequestException, ValueError, AttributeError):
        log('snapshot status unavailable; retry next probe')
        return {}


def recovery_reason(now, meta=None):
    if meta is None:
        meta = fetch_status()
    if not meta:
        return ''
    try:
        if meta.get('complete') is False or meta['count'] <= 1:
            return 'incomplete snapshot'
        if meta['count'] != meta.get('expected_count', meta['count']):
            return 'missing trends'
        # 排名未变化时 fetched_ts 不前进，已完成的小时巡检也可证明趋势正常。
        observed = max(meta['fetched_ts'], meta.get('hourly_ok_ts') or 0, meta.get('hourly_verified_ts') or 0)
        if meta.get('hourly_gap') or now.timestamp() // 3600 - observed // 3600 >= 2:
            return 'missing hourly observations'
        # 旧版服务未提供 full_ts，部署过渡期避免反复重建。
        target = now.replace(hour=1, minute=10, second=0, microsecond=0)
        if now < target + timedelta(minutes=10):
            target -= timedelta(days=1)
        if 'full_ts' in meta and (meta['full_ts'] or 0) < target.timestamp():
            return 'daily build overdue'
    except (ValueError, KeyError, TypeError, AttributeError):
        log('snapshot status unavailable; retry next probe')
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
    for country, group in maps.items():
        if group.get('game_excluded'):
            log('ignored untracked apps in game list %s positions=%s' % (
                country, sorted(group['game_excluded'].values())))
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
        out, err = p.communicate(timeout=420)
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
    from daily_jobs import start_watch
    start_watch()
    minutes = env_int('MAX_LOOP_MINUTES', 330)
    max_cycles = env_int('MAX_CYCLES_PER_JOB', 12)
    interval = env_int('PROBE_INTERVAL_SECONDS', DEFAULT_PROBE_SECONDS)
    min_build = env_int('MIN_BUILD_INTERVAL_SECONDS', 1800)
    base_backoff = env_int('RATE_LIMIT_BACKOFF_SECONDS', 1800)
    rate_backoff = base_backoff
    start = time.monotonic()
    deadline = start + minutes * 60
    cycles = 0
    pending_sig = ''
    last_full_build = None
    last_sig = ''
    next_probe = start
    confirm_at = None
    log('watch start max_minutes=%s probe=%ss confirm=%ss min_build=%ss max_cycles=%s now=%s' % (
        minutes, interval, CONFIRM_SECONDS, min_build, max_cycles,
        now_bj().strftime('%Y-%m-%d %H:%M:%S')))

    def sleep_until_deadline(seconds):
        remain = deadline - time.monotonic()
        wait = min(seconds, remain)
        if wait > 0:
            time.sleep(wait)

    while time.monotonic() < deadline and cycles < max_cycles:
        # 复查不推迟下一次常规探测；遇到限流或耗时过长则跳过错过的轮次。
        due = next_probe if confirm_at is None else min(next_probe, confirm_at)
        sleep_until_deadline(due - time.monotonic())
        started = time.monotonic()
        if started >= deadline:
            break
        if started >= next_probe:
            next_probe += (int((started - next_probe) // interval) + 1) * interval
        # 不依赖排名是否变化。全量构建重新获取七麦 91 天小时窗口。
        status = fetch_status()
        reason = recovery_reason(now_bj(), status)
        # 推送时 Pages 正在构建并上传。同一次部署先等它发布，超时后再自行重建。
        if reason and os.environ.get('GITHUB_EVENT_NAME') == 'push' and started - start < 120:
            log('waiting for deployment snapshot: ' + reason)
            next_probe = min(start + 120, time.monotonic() + 15)
            continue
        if reason and (last_full_build is None or started - last_full_build >= min_build):
            log('repair: ' + reason)
            pending_sig = ''
            confirm_at = None
            ok = run_cycle()
            last_full_build = time.monotonic()
            if ok:
                last_sig = read_local_snapshot_sig()
                cycles += 1
                continue
            if is_rate_limit(last_refresh_log()):
                sleep_until_deadline(rate_backoff)
                rate_backoff = min(rate_backoff * 2, 7200)
                continue
        # 恢复失败或冷却期间仍允许榜单继续更新。
        # 同一响应同时提供完整性与榜单指纹。旧服务或状态不可用时才下载榜单。
        last_sig = status.get('rank_sig') or fetch_current_signature() or last_sig
        observed_at = time.time()
        try:
            sig, maps, err = probe_rank_signature()
        except Exception as exc:
            sig, maps, err = '', None, 'probe error (%s)' % type(exc).__name__
        if not sig:
            pending_sig = ''
            confirm_at = None
            log('probe failed err=%s' % err)
            if is_rate_limit(err):
                wait = max(1, min(rate_backoff, int(deadline - time.monotonic())))
                log('rate limited; backoff %ss' % wait)
                sleep_until_deadline(wait)
                rate_backoff = min(rate_backoff * 2, 7200)
            continue
        rate_backoff = base_backoff

        if last_sig and sig == last_sig:
            pending_sig = ''
            confirm_at = None
            log('probe unchanged sig=%s' % sig[:12])
            continue

        if pending_sig != sig:
            pending_sig = sig
            confirm_at = time.monotonic() + CONFIRM_SECONDS
            log('rank data changed last=%s new=%s; confirm in %ss' % (
                last_sig[:12] if last_sig else '-', sig[:12], CONFIRM_SECONDS))
            continue
        if started < confirm_at:
            # 常规探测与复查相隔不足两分钟时，等待原定确认时间。
            continue
        confirm_at = None

        log('rank data stable last=%s new=%s; update' % (
            last_sig[:12] if last_sig else '-', sig[:12]))
        pending_sig = ''
        try:
            updated, res = rank_list.refresh_render_data(maps, observed_at=observed_at)
            last_sig = data_rank_sig(updated) or sig
            cycles += 1
            log('rank list increment ok sig=%s cycles=%s fetched_at=%s' % (
                last_sig[:12], cycles, res.get('data_fetched_at')))
            continue
        except rank_list.StaleProbe:
            log('newer snapshot already published; skip this probe')
            continue
        except Exception as exc:
            log('increment update failed err=%s; try full build' % str(exc)[:160])

        if last_full_build is not None:
            cooldown_left = min_build - (time.monotonic() - last_full_build)
            if cooldown_left > 0:
                log('full build cooldown=%.0fs; wait' % cooldown_left)
                continue

        ok = run_cycle()
        # 失败同样计入冷却，避免上传异常时反复全量请求。
        last_full_build = time.monotonic()
        if ok:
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
            continue

    log('watch end cycles=%s last_sig=%s' % (cycles, last_sig[:12] if last_sig else '-'))
    try:
        with open(refresh_once.LOG_PATH, encoding='utf-8', errors='replace') as f:
            for line in f.readlines()[-10:]:
                print('R | ' + line.rstrip(), flush=True)
    except Exception:
        pass


if __name__ == '__main__':
    main()
