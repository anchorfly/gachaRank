"""七麦请求计数、跨任务限流和探测上报。上报只含汇总值。"""
import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta

import requests

TZ = timezone(timedelta(hours=8))
REGIONS = ('cn', 'jp', 'kr', 'tw', 'us')
LIMITED = {'code': 429, 'msg': 'rate limited'}


def limited(value):
    if isinstance(value, dict):
        if str(value.get('code')) == '429':
            return True
        value = value.get('msg') or value.get('error')
    return any(s in str(value).lower() for s in ('账号异常', '半小时后', 'rate limited', 'too many requests', 'http 429'))


class Gate:
    def __init__(self):
        self.lock = threading.Lock()
        self.until = self.level = 0
        self.counts = {}
        self.sink = None

    def blocked(self):
        with self.lock:
            return time.time() < self.until

    def reserve(self):
        with self.lock:
            now = time.time()
            if now < self.until:
                return False
            day = datetime.fromtimestamp(now, TZ).date().isoformat()
            if not self.sink:
                self.counts[day] = self.counts.get(day, 0) + 1
        if self.sink:
            self.sink({day: 1}, {}, {})
        return True

    def trip(self):
        with self.lock:
            now = time.time()
            if now < self.until:
                return
            self.level = 1 if now > self.until + 21600 else min(3, self.level + 1)
            self.until = int(now) + 1800 * 2**(self.level-1)
        if self.sink:
            self.sink({}, {}, self.state())

    def state(self):
        with self.lock:
            return dict(until=self.until, level=self.level)

    def adopt(self, state):
        with self.lock:
            until, level = state.get('until'), state.get('level')
            if (type(until) is int and self.until < until <= time.time()+7260
                    and type(level) is int and 1 <= level <= 3):
                self.until, self.level = until, level

    def sync(self, probes=None):
        # 仅 Actions 调用。协调服务暂时不可用时保留本地保护，榜单仍能自恢复。
        if os.getenv('GITHUB_ACTIONS') != 'true' or not os.getenv('QIMAI_COOKIE'):
            return
        with self.lock:
            counts, self.counts = self.counts, {}
        try:
            base = (os.getenv('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
            key = hashlib.sha256(os.environ['QIMAI_COOKIE'].strip().encode()).hexdigest()
            r = requests.post(base + '/api/ingest-health',
                              headers={'X-Ingest-Key':key}, allow_redirects=False, timeout=(4, 8),
                              json=dict(counts=counts, probes=probes or {}, limit=self.state()))
            if r.status_code != 200:
                raise ValueError
            self.adopt(r.json()['limit'])
        except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError):
            logging.warning('抓取健康上报暂不可用')


gate = Gate()
