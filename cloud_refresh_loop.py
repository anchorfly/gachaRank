# -*- coding: utf-8 -*-
"""GitHub Actions 云端刷新循环。

由 realtime-refresh.yml 在 GitHub 云端运行，只在该工作流任务存活期间循环；
每次循环调用 refresh_once.py 完成一轮全量构建并上传 Render 实时快照。
刷新窗口内每轮间隔对齐到下一分钟；窗口外只等待，不做任何抓取。
任务最长运行 MAX_LOOP_MINUTES 分钟后结束，由工作流提前排队的下一段任务接续。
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


def max_loop_minutes():
    try:
        return max(1, int(os.environ.get('MAX_LOOP_MINUTES', '330') or '330'))
    except ValueError:
        return 330


def now_bj():
    return datetime.now(refresh_once.TZ)


def log(msg):
    print('[cloud] %s' % msg, flush=True)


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
        log('cycle timeout')
        return
    dt = time.time() - t0
    out = (out or '').strip().replace('\n', ' | ')[:300]
    err = (err or '').strip().replace('\n', ' | ')[:300]
    log('cycle rc=%s %.1fs %s %s' % (p.returncode, dt, out, err))


def main():
    minutes = max_loop_minutes()
    start = time.monotonic()
    deadline = start + minutes * 60
    log('loop start max_minutes=%s now=%s' % (minutes, now_bj().strftime('%Y-%m-%d %H:%M:%S')))
    while time.monotonic() < deadline:
        if refresh_once.in_fast_window(now_bj()):
            run_cycle()
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            sleep_s = 60 - (time.time() % 60) + 0.2
            if sleep_s <= 0:
                sleep_s += 60
            time.sleep(min(sleep_s, remain))
        else:
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            time.sleep(min(30, remain))
    log('loop end')
    try:
        with open(refresh_once.LOG_PATH, encoding='utf-8', errors='replace') as f:
            for line in f.readlines()[-10:]:
                print('R | ' + line.rstrip(), flush=True)
    except Exception:
        pass


if __name__ == '__main__':
    main()