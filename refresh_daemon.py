# -*- coding: utf-8 -*-
"""gachaRank 定时全量刷新进程。

刷新窗口（北京时间）：
  06:00-10:00、10:00-13:00、14:00-18:00、18:00-21:00
窗口内每 60 秒执行一次全量 static_build 并上传到 Render 实时快照；
窗口外每 15 分钟刷新一次；同时每 3 分钟 ping 一次 Render 保持服务唤醒。
"""
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import upload_snapshot

TZ = timezone(timedelta(hours=8))
WINDOWS = [
    ((6, 0), (10, 0)),
    ((10, 0), (13, 0)),
    ((14, 0), (18, 0)),
    ((18, 0), (21, 0)),
]
DIST_DIR = os.path.join(tempfile.gettempdir(), 'gacharank_live_dist')
LOG_PATH = os.path.join(tempfile.gettempdir(), 'gacharank_refresh_daemon.log')
RENDER_BASE = upload_snapshot.RENDER_BASE
LOCK_PORT = 8799


def now_bj():
    return datetime.now(TZ)


def at_time(day, hm):
    return day.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)


def in_fast_window(dt):
    for start, end in WINDOWS:
        if at_time(dt, start) <= dt < at_time(dt, end):
            return True
    return False


def next_window_start(dt):
    for start, end in WINDOWS:
        t = at_time(dt, start)
        if t > dt:
            return t
    return at_time(dt + timedelta(days=1), WINDOWS[0][0])


def log(msg):
    line = '[%s] %s\n' % (now_bj().strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2 * 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + '.old')
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line)
    except Exception:
        pass
    try:
        print(line, end='', flush=True)
    except Exception:
        pass


def keepalive_loop(stop_event):
    while not stop_event.is_set():
        try:
            requests.get(RENDER_BASE + '/api/ping', timeout=(5, 75))
        except Exception:
            pass
        stop_event.wait(180)


def run_cycle():
    t0 = time.time()
    os.makedirs(DIST_DIR, exist_ok=True)
    cp = subprocess.run(
        [sys.executable, os.path.join(BASE, 'static_build.py'), DIST_DIR],
        cwd=BASE,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=240,
    )
    if cp.returncode != 0:
        log('BUILD_FAIL rc=%s err=%s' % (cp.returncode, (cp.stderr or cp.stdout or '')[-300:].replace('\n', ' ')))
        return False
    build_s = time.time() - t0
    try:
        res, nbytes = upload_snapshot.upload(DIST_DIR)
        log('OK build=%.1fs upload=%.1fs total=%.1fs files=%s fetched_at=%s bytes=%d' % (
            build_s, time.time() - t0 - build_s, time.time() - t0,
            res.get('files'), res.get('data_fetched_at'), nbytes,
        ))
        return True
    except Exception as e:
        log('UPLOAD_FAIL build=%.1fs err=%s' % (build_s, str(e)[:200]))
        return False


def acquire_single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(('127.0.0.1', LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        return None


def main():
    lock = acquire_single_instance()
    if lock is None:
        print('refresh daemon already running', flush=True)
        return
    stop_event = threading.Event()
    threading.Thread(target=keepalive_loop, args=(stop_event,), daemon=True).start()
    log('daemon started pid=%d' % os.getpid())
    while True:
        try:
            dt = now_bj()
            fast = in_fast_window(dt)
            interval = 60.0 if fast else 900.0
            t0 = time.time()
            run_cycle()
            elapsed = time.time() - t0
            sleep_s = max(0.5, interval - elapsed)
            if not fast:
                wake = next_window_start(now_bj())
                sleep_s = min(sleep_s, max(1.0, (wake - now_bj()).total_seconds()))
            time.sleep(sleep_s)
        except KeyboardInterrupt:
            break
        except Exception as e:
            log('LOOP_ERR %s' % str(e)[:200])
            time.sleep(5)


if __name__ == '__main__':
    main()