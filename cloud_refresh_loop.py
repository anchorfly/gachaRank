# -*- coding: utf-8 -*-
"""GitHub Actions 云端刷新循环。

由 realtime-refresh.yml 在 GitHub 云端运行，只在该工作流任务存活期间循环；
每次循环调用 refresh_once.py 完成一轮全量构建并上传 Render 实时快照。
刷新窗口内每轮间隔约 60 秒；窗口外只等待，不做任何抓取。
每段任务跑完固定轮数后主动结束，由提前排队的下一段任务接续到新的云端运行器，
避免同一运行器连续请求过久被七麦限流。
"""
import os
import signal
import subprocess
import sys
import time
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import refresh_once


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


def run_cycle():
    t0 = time.time()
    env = os.environ.copy()
    env['TZ'] = 'Asia/Shanghai'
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


def main():
    minutes = env_int('MAX_LOOP_MINUTES', 330)
    max_cycles = env_int('MAX_CYCLES_PER_JOB', 4)
    start = time.monotonic()
    deadline = start + minutes * 60
    cycles = 0
    log('loop start max_minutes=%s max_cycles=%s now=%s' % (minutes, max_cycles, now_bj().strftime('%Y-%m-%d %H:%M:%S')))
    while time.monotonic() < deadline and cycles < max_cycles:
        if refresh_once.in_fast_window(now_bj()):
            cycle_start = time.time()
            ok = run_cycle()
            cycles += 1
            if not ok:
                tail = last_refresh_log()
                cool_s = 0
                if '账号异常' in tail or '半小时后重试' in tail or 'rate limited' in tail:
                    cool_s = 31 * 60
                    log('rate limited; cooling down %ss before handing over' % cool_s)
                elif 'BUILD_TIMEOUT' in tail:
                    cool_s = 5 * 60
                    log('build timeout; cooling down %ss before handing over' % cool_s)
                else:
                    log('cycle failed; handing over to fresh cloud runner')
                remain = deadline - time.monotonic()
                if cool_s > 0 and remain > 0:
                    time.sleep(min(cool_s, remain))
                break
            if cycles >= max_cycles:
                break
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            wait_s = cycle_start + 60.0 - time.time()
            if wait_s > 0:
                time.sleep(min(wait_s, remain))
        else:
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            time.sleep(min(30, remain))
    log('loop end cycles=%s' % cycles)
    try:
        with open(refresh_once.LOG_PATH, encoding='utf-8', errors='replace') as f:
            for line in f.readlines()[-10:]:
                print('R | ' + line.rstrip(), flush=True)
    except Exception:
        pass


if __name__ == '__main__':
    main()