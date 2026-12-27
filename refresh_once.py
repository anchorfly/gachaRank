# -*- coding: utf-8 -*-
"""单次全量刷新：由 Windows 任务计划在刷新窗口内每分钟调用一次。

每次只执行一轮 static_build + 上传快照，然后立即退出；绝不常驻循环。
带单实例端口锁和构建超时，上一轮未结束时本轮直接跳过，避免叠进程。
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import upload_snapshot

TZ = timezone(timedelta(hours=8))
WINDOWS = [
    ((6, 0), (13, 0)),
    ((14, 0), (21, 0)),
]
DIST_DIR = os.environ.get('GACHARANK_DIST_DIR') or os.path.join(tempfile.gettempdir(), 'gacharank_live_dist')
LOG_PATH = os.path.join(tempfile.gettempdir(), 'gacharank_refresh_once.log')
LOCK_PORT = 8799
BUILD_TIMEOUT = 100


def now_bj():
    return datetime.now(TZ)


def in_fast_window(dt):
    cur = dt.hour * 60 + dt.minute
    return any(a[0] * 60 + a[1] <= cur < b[0] * 60 + b[1] for a, b in WINDOWS)


def log(msg):
    line = '[%s] %s\n' % (now_bj().strftime('%Y-%m-%d %H:%M:%S'), msg)
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + '.old')
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line)
    except Exception:
        pass


def acquire_single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(('127.0.0.1', LOCK_PORT))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def main():
    if '--force' not in sys.argv and not in_fast_window(now_bj()):
        log('SKIP outside window')
        return 0
    lock = acquire_single_instance()
    if lock is None:
        log('SKIP busy: previous refresh still running')
        return 2 if '--force' in sys.argv else 0
    with lock:
        return run_cycle()


def run_cycle(log_event=log, timeout=BUILD_TIMEOUT):
    t0 = time.monotonic()
    try:
        os.makedirs(DIST_DIR, exist_ok=True)
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
        cp = subprocess.run(
            [sys.executable, os.path.join(BASE, 'static_build.py'), DIST_DIR],
            cwd=BASE,
            env={**os.environ, 'PYTHONUTF8': '1'},
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            creationflags=flags,
        )
        if cp.returncode != 0:
            log_event('BUILD_FAIL rc=%s err=%s' % (cp.returncode, (cp.stderr or cp.stdout or '')[-300:].replace('\n', ' ')))
            return 1
        build_s = time.monotonic() - t0
        try:
            res, nbytes = upload_snapshot.upload(DIST_DIR, retries=1, timeout=(5, 75))
        except Exception as e:
            log_event('UPLOAD_FAIL build=%.1fs err=%s' % (build_s, str(e)[:200]))
            return 1
        log_event('OK build=%.1fs upload=%.1fs total=%.1fs files=%s fetched_at=%s bytes=%d' % (
            build_s, time.monotonic() - t0 - build_s, time.monotonic() - t0,
            res.get('files'), res.get('data_fetched_at'), nbytes,
        ))
        return 0
    except subprocess.TimeoutExpired:
        log_event('BUILD_TIMEOUT after %ss' % timeout)
        return 1
    except Exception as e:
        log_event('ERROR %s' % str(e)[:200])
        return 1


if __name__ == '__main__':
    raise SystemExit(main())