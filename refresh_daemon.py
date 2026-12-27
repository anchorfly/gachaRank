# -*- coding: utf-8 -*-
"""gachaRank 定时全量刷新进程。

刷新窗口（北京时间）：
  06:00-10:00、10:00-13:00、14:00-18:00、18:00-21:00
窗口内每 60 秒执行一次全量 static_build 并上传到 Render 实时快照；
窗口外每 15 分钟刷新一次；同时每 3 分钟 ping 一次 Render 保持服务唤醒。
"""
import os
import tempfile
import threading
import time
from datetime import timedelta

import requests

import upload_snapshot
from refresh_once import WINDOWS, acquire_single_instance, in_fast_window, now_bj, run_cycle

LOG_PATH = os.path.join(tempfile.gettempdir(), 'gacharank_refresh_daemon.log')
RENDER_BASE = upload_snapshot.RENDER_BASE


def at_time(day, hm):
    return day.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)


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


def main():
    lock = acquire_single_instance()
    if lock is None:
        print('refresh daemon already running', flush=True)
        return
    stop_event = threading.Event()
    threading.Thread(target=keepalive_loop, args=(stop_event,), daemon=True).start()
    log('daemon started pid=%d' % os.getpid())
    with lock:
        try:
            while True:
                fast = in_fast_window(now_bj())
                interval = 60 if fast else 900
                t0 = time.monotonic()
                run_cycle(log_event=log, timeout=240)
                sleep_s = max(0.5, interval - (time.monotonic() - t0))
                now = now_bj()
                if not fast:
                    sleep_s = min(sleep_s, 1 if in_fast_window(now) else max(1, (next_window_start(now) - now).total_seconds()))
                stop_event.wait(sleep_s)
        except KeyboardInterrupt:
            pass
        finally:
            stop_event.set()


if __name__ == '__main__':
    main()