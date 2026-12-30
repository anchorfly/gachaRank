"""七麦请求计数、跨任务限流和探测上报。上报只含汇总值。"""
from contextvars import ContextVar
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit
import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta

import requests

TZ = timezone(timedelta(hours=8))
REGIONS = ('cn', 'jp', 'kr', 'tw', 'us')
LIMITED = {'code': 429, 'msg': 'rate limited'}


KINDS = ('probe', 'confirm', 'hourly', 'build', 'retry', 'other')
SOURCE = ContextVar('qimai_source', default=('other', 'unknown'))


def peak(now):
    # 北京时间 00:50–01:50 起每三小时一轮，右端不包含。
    bj = now.astimezone(TZ)
    return (bj.hour*60 + bj.minute - 50) % 180 < 60


def regular_regions(now):
    bj = now.astimezone(TZ)
    return REGIONS if peak(bj) or (bj.minute - 50) % 15 < 5 else ('cn',)


def call(kind, country, func, *args, **kwargs):
    token = SOURCE.set((kind, country))
    try:
        return func(*args, **kwargs)
    finally:
        SOURCE.reset(token)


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
        self.source = secrets.token_hex(8)
        self.sink = None

    def blocked(self):
        with self.lock:
            return time.time() < self.until

    def reserve(self, url=''):
        kind, country = SOURCE.get()
        if country not in REGIONS and isinstance(url, str):
            country = parse_qs(urlsplit(url).query).get('country', ['unknown'])[0]
        key = kind + '.' + (country if country in REGIONS else 'unknown')
        with self.lock:
            now = time.time()
            if now < self.until:
                return False
            day = datetime.fromtimestamp(now, TZ).date().isoformat()
            row = self.counts.setdefault(day, {})
            row[key] = row.get(key, 0) + 1
            if len(self.counts) > 2:
                del self.counts[min(self.counts)]
            if self.sink:
                meter = {'source':self.source, 'days':{day:dict(row)}}
        if self.sink:
            self.sink({}, {}, {}, meter=meter)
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

    def sync(self, probes=None, observation=None, *, final=False):
        # 仅 Actions 调用。协调服务暂时不可用时保留本地保护，榜单仍能自恢复。
        if os.getenv('GITHUB_ACTIONS') != 'true' or not os.getenv('QIMAI_COOKIE'):
            return
        # 发送本进程的按日累计数。丢包后下次自动补齐，接收端按来源取最大值。
        with self.lock:
            meter = {'source':self.source, 'days':{d:dict(row) for d,row in self.counts.items()}}
        base = (os.getenv('RENDER_BASE_URL') or 'https://gacharank.onrender.com').rstrip('/')
        key = hashlib.sha256(os.environ['QIMAI_COOKIE'].strip().encode()).hexdigest()
        for attempt in range(3 if final else 1):
            try:
                r = requests.post(base + '/api/ingest-health',
                                  headers={'X-Ingest-Key':key}, allow_redirects=False, timeout=(4, 8),
                                  json=dict(meter=meter, probes=probes or {}, limit=self.state(),
                                            observation=observation or {}))
                result = r.json() if r.status_code == 200 else {}
                if result.get('ack') != self.source:
                    raise ValueError
                self.adopt(result['limit'])
                return
            except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError):
                logging.warning('抓取健康上报暂不可用，保留本次累计计数')
                if final and attempt < 2:
                    time.sleep(2**attempt)


gate = Gate()
