"""Private owner metrics. Only aggregated counters leave this process."""
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shlex
import subprocess
import tempfile
import threading
import time
from collections import Counter, OrderedDict, deque
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs

TZ = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger(__name__)
COOKIE = '__Host-rank-owner'
MAX_AGE = 30 * 86400
VISITOR = re.compile('[0-9a-f]{24}')
CODES = ('cn', 'jp', 'kr', 'tw', 'us', 'all')
HEADERS = {
    'Cache-Control': 'private, no-store',
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'DENY',
    'X-Robots-Tag': 'noindex, nofollow',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "connect-src 'self'; img-src data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


class Auth:
    def __init__(self, config):
        try:
            raw = base64.b64decode(config, validate=True)
        except ValueError:
            raw = b''
        self.enabled = len(raw) == 84
        self.salt, self.check, self.secret = raw[:20], raw[20:52], raw[52:]
        self.lock = threading.Lock()
        self.attempts = deque()
        self.blocked = {}

    def sign(self, payload):
        return hmac.digest(self.secret, payload.encode(), 'sha256').hex()

    def valid(self, token):
        if not self.enabled or not re.fullmatch(r'\d{10}\.[0-9a-f]{32}\.[0-9a-f]{64}', token):
            return False
        data, sig = token.rsplit('.', 1)
        with self.lock:
            return (int(data[:10]) > time.time() and sig not in self.blocked
                    and hmac.compare_digest(sig, self.sign(data)))

    def logout(self, token):
        if self.valid(token):
            with self.lock:
                self.blocked[token.rsplit('.', 1)[1]] = int(token[:10])

    def login(self, password, remember, client):
        if not self.enabled:
            return 503, ''
        now = int(time.time())
        key = self.sign('rate:' + client)[:16]
        with self.lock:
            while self.attempts and self.attempts[0][0] <= now - 300:
                self.attempts.popleft()
            if len(self.attempts) >= 25 or sum(k == key for _, k in self.attempts) >= 5:
                return 429, ''
            self.attempts.append((now, key))
            self.blocked = {k:exp for k, exp in self.blocked.items() if exp > now}
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), self.salt, 600000)
        if not hmac.compare_digest(digest, self.check):
            return 401, ''
        with self.lock:
            self.attempts = deque(x for x in self.attempts if x[1] != key)
        exp = now + (MAX_AGE if remember else 12 * 3600)
        data = str(exp) + '.' + secrets.token_hex(16)
        return 200, data + '.' + self.sign(data)


def empty():
    return {'hours': {}, 'games': {}, 'regions': {}, 'errors': {}, 'bits': 0}


def merge(dst, src):
    for name in ('regions', 'games', 'errors'):
        for k, n in src[name].items():
            dst[name][k] = dst[name].get(k, 0) + n
    dst['requests'] = dst.get('requests', 0) + src.get('requests', 0)
    for key, row in src.get('probes', {}).items():
        probes = dst.setdefault('probes', {})
        if row['at'] > probes.get(key, {}).get('at', 0):
            probes[key] = dict(row)
    if src.get('limit', {}).get('until', 0) > dst.get('limit', {}).get('until', 0):
        dst['limit'] = dict(src['limit'])
    dst['bits'] |= src['bits']
    for k, row in src['hours'].items():
        out = dst['hours'].setdefault(k, [0]*6)
        for i, n in enumerate(row):
            out[i] = max(n, out[i]) if i == 2 else out[i] + n
    return dst


# 每小时依次记录浏览量、正文流量、在线峰值、请求数、错误数和未变化的榜单请求。
def totals(day):
    out = [0]*6
    for h in day['hours'].values():
        for i, n in enumerate(h):
            out[i] = max(n, out[i]) if i == 2 else out[i] + n
    return out


def bump(table, key):
    table[key] = table.get(key, 0) + 1


def date_key(now):
    return datetime.fromtimestamp(now, TZ).date().isoformat()


class Traffic:
    def __init__(self, games):
        self.games = {str(g['id']): g['name'] for g in games}
        self.lock = threading.Lock()
        self.active = OrderedDict()
        self.history, self.current = {}, {}
        self.start = int(time.time())
        self.version = 0
        self.synced = 0
        self.storage = '未配置'
        self.signal = threading.Event()
        self.stopping = threading.Event()
        self.clock = (time.monotonic(), time.process_time())
        self.cpu = None

    def prune(self, now):
        while self.active and (next(iter(self.active.values())) <= now-120 or len(self.active) > 50000):
            self.active.popitem(last=False)

    def record(self, uri, status, size, now=None):
        now = int(time.time()) if now is None else now
        path, _, query = uri.partition('?')
        if path.startswith('/admin'):
            return
        visit = game = ''
        if path in ('/api/data', '/api/hourly', '/api/trend'):
            try:
                q = parse_qs(query, max_num_fields=32)
            except ValueError:
                q = {}
            if path == '/api/data' and status in (200, 204):
                visit = q.get('visit', [''])[0]
                region = q.get('region', [''])[0]
            else:
                game = q.get('id', [''])[0]
        elif path.startswith('/live/trends/'):
            game = path[13:].split('_')[0]
        day, hour = date_key(now), str((now//3600+8)%24)
        with self.lock:
            if day not in self.current:
                self.current[day] = empty()
                if len(self.current) > 32:
                    del self.current[min(self.current)]
            bucket = self.current[day]
            h = bucket['hours'].setdefault(hour, [0]*6)
            h[1] += size
            h[3] += 1
            if status >= 400:
                h[4] += 1
                bump(bucket['errors'], str(status))
            if game in self.games and status in (200, 304):
                bump(bucket['games'], game)
            if visit and VISITOR.fullmatch(visit):
                self.active[visit] = now
                self.active.move_to_end(visit)
                self.prune(now)
                h[2] = max(h[2], len(self.active))
                h[0] += int(q.get('open') == ['1'])
                h[5] += int(status == 204)
                if region in CODES:
                    bump(bucket['regions'], region)
                # 每天独立的去重位图，统计文件不含浏览器标识。
                slot = int(visit[:5], 16) % 131072
                bucket['bits'] |= 1 << slot
            self.version += 1

    def crawl_state(self, now):
        state = empty()
        for when in (now-86400, now):
            for source in (self.history, self.current):
                if date_key(when) in source:
                    merge(state, source[date_key(when)])
        return state

    def record_crawl(self, counts, probes, limit):
        now = int(time.time())
        today = date_key(now)
        with self.lock:
            for day, n in counts.items():
                if day in (today, date_key(now-86400)) and type(n) is int and 0 < n <= 100000:
                    bucket = self.current.setdefault(day, empty())
                    bucket['requests'] = bucket.get('requests', 0) + n
            if probes or limit:
                state = self.crawl_state(now)
                bucket = self.current.setdefault(today, empty())
                if limit and limit['until'] > state.get('limit', {}).get('until', 0):
                    bucket['limit'] = limit
                for region, ok in probes.items():
                    prev = state.get('probes', {}).get(region, {})
                    bucket.setdefault('probes', {})[region] = dict(
                        at=now, success=now if ok else prev.get('success', 0),
                        failures=0 if ok else prev.get('failures', 0)+1,
                        changed=now if ok == 2 else prev.get('changed', 0))
            if counts or probes or limit:
                self.version += 1

    def report(self, now=None):
        now = int(time.time()) if now is None else now
        dt = datetime.fromtimestamp(now, TZ)
        today = date_key(now)
        with self.lock:
            self.prune(now)
            online = len(self.active)
            crawl = self.crawl_state(now)
            days = {k: merge(empty(), v) for k, v in self.history.items()}
            for k, v in self.current.items():
                merge(days.setdefault(k, empty()), v)
            t, cpu = time.monotonic(), time.process_time()
            if t - self.clock[0] >= 1:
                self.cpu = round((cpu-self.clock[1])*100/(t-self.clock[0]), 2)
                self.clock = t, cpu
            cpu = self.cpu
        day = days.get(today, empty())
        rows = {k: totals(v) for k, v in days.items()}
        hours = []
        for i in reversed(range(24)):
            stamp = dt - timedelta(hours=i)
            h = days.get(str(stamp.date()), empty())['hours'].get(str(stamp.hour))
            hours.append([stamp.strftime('%m-%d %H'), h])
        daily = [[date_key(now-i*86400), rows.get(date_key(now-i*86400))] for i in reversed(range(30))]
        used = sum(row[1] for k, row in rows.items() if k[:7] == today[:7])
        memory = None
        try:
            memory = round(int(Path('/proc/self/statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')/1048576, 1)
        except (OSError, ValueError, IndexError, AttributeError):
            pass
        # 归档保留历史请求。先按在榜目录过滤，再取前十，避免旧编号占用名额。
        hits = Counter({gid: n for gid, n in day['games'].items() if gid in self.games}).most_common(10)
        bits = day['bits'].bit_count()
        return dict(now=now, start=self.start, first=min(days, default=today), synced=self.synced,
                    storage=self.storage, cpu=cpu, memory=memory, online=online, today=totals(day),
                    crawl=dict(requests=day.get('requests', 0), probes=crawl.get('probes', {})),
                    visitors=round(-131072*math.log1p(-min(bits,131071)/131072)),
                    month=used, peak=max((r[2] for _, r in daily if r), default=0),
                    games=[[self.games[k], n] for k, n in hits],
                    regions=day['regions'], errors=day['errors'], hours=hours, days=daily)


# 每次实例启动独立分片，避免发布切换时互相覆盖。只克隆最新版本。
REMOTE = 'ssh://git@ssh.github.com:443/anchorfly/gachaRank-stats.git'
HOST_KEY = ('[ssh.github.com]:443 ssh-ed25519 '
            'AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n')


class Archive:
    def __init__(self, stats, directory, key):
        self.stats = stats
        self.root = Path(directory)
        self.repo = self.root / 'repo'
        self.instance = secrets.token_hex(8)
        identity = self.root / 'deploy'
        identity.write_bytes(base64.b64decode(key, validate=True).replace(b'\r\n', b'\n'))
        identity.chmod(0o600)
        hosts = self.root / 'known_hosts'
        hosts.write_text(HOST_KEY, encoding='ascii')
        self.env = dict(PATH=os.defpath, HOME=str(self.root), GIT_TERMINAL_PROMPT='0',
                        GIT_AUTHOR_NAME='Rank Stats', GIT_AUTHOR_EMAIL='stats@localhost',
                        GIT_COMMITTER_NAME='Rank Stats', GIT_COMMITTER_EMAIL='stats@localhost',
                        GIT_SSH_COMMAND='ssh -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes '
                        '-o StrictHostKeyChecking=yes -o ConnectTimeout=8 -o UserKnownHostsFile='
                        + shlex.quote(str(hosts)) + ' -i ' + shlex.quote(str(identity)))
        self.last = -1
        self.ready = False

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.repo, env=self.env, timeout=25,
                              check=True, capture_output=True).stdout

    def restore(self):
        if not self.repo.exists():
            self.git_clone()
        self.git('pull', '--rebase', '--quiet', 'origin', 'main')
        days = {}
        cutoff = date_key(time.time()-31*86400)
        for path in self.repo.glob('20??-??-??-*.json'):
            day = path.name[:10]
            if day < cutoff or path.stem.endswith(self.instance) or path.is_symlink():
                continue
            bucket = json.loads(path.read_bytes())
            bucket['bits'] = int(bucket['bits'], 16)
            merge(days.setdefault(day, empty()), bucket)
        with self.stats.lock:
            self.stats.history = days
            limit = self.stats.crawl_state(time.time()).get('limit', {})
        if limit:
            from crawl_health import gate
            gate.adopt(limit)
        self.ready = True

    def git_clone(self):
        subprocess.run(['git', 'clone', '--depth=1', '--single-branch', '--branch', 'main', REMOTE, 'repo'],
                       cwd=self.root, env=self.env, timeout=35, check=True, capture_output=True)

    def sync(self):
        if not self.ready:
            self.restore()
        with self.stats.lock:
            version = self.stats.version
            if version == self.last:
                return
            data = {k:merge(empty(), v) for k, v in self.stats.current.items()}
        for day, bucket in data.items():
            bucket['bits'] = format(bucket['bits'], 'x')
            target = self.repo / (day + '-' + self.instance + '.json')
            if target.is_symlink():
                raise ValueError('invalid archive path')
            target.write_text(json.dumps(bucket, sort_keys=True, separators=(',', ':')), encoding='ascii')
            self.git('add', '--', target.name)
        if self.git('diff', '--cached', '--name-only').strip():
            self.git('commit', '-qm', '更新站点汇总')
        if data:
            try:
                self.git('push', '-q', 'origin', 'HEAD:main')
            except subprocess.CalledProcessError:
                self.ready = False
                raise
        self.last = version
        self.stats.synced = int(time.time())
        self.stats.storage = '已同步'

    def worker(self):
        while True:
            stopping = self.stats.stopping.is_set()
            try:
                self.sync()
                delay = 300
            except Exception as exc:
                LOG.warning('统计同步失败 (%s)', type(exc).__name__)
                self.stats.storage = '同步重试中'
                delay = 60
            if stopping:
                return
            self.stats.signal.wait(delay)
            self.stats.signal.clear()


def start_archive(stats, key):
    if not key:
        return None
    stats.storage = '正在同步'
    def run():
        try:
            with tempfile.TemporaryDirectory(prefix='rank-stats-') as tmp:
                Archive(stats, tmp, key).worker()
        except Exception as exc:
            LOG.warning('无法初始化统计存储 (%s)', type(exc).__name__)
            stats.storage = '配置异常'
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


@lru_cache(maxsize=4)
def asset(name):
    return (ROOT / 'owner' / name).read_bytes()


def handle(handler, path, auth, stats, query=None):
    def send(status, body, mime='application/json', cookie=None):
        headers = HEADERS.copy()
        if cookie:
            headers['Set-Cookie'] = COOKIE + '=' + cookie + '; HttpOnly; Secure; SameSite=Strict; Path=/'
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode('utf8')
        handler._send(status, body, mime + '; charset=utf-8', headers)

    token = ''
    for item in handler.headers.get('Cookie', '').split(';'):
        name, _, value = item.strip().partition('=')
        if name == COOKIE:
            token = value
    if handler.command in ('GET','HEAD'):
        logged = auth.valid(token)
        if path in ('/admin', '/admin/'):
            return send(200, asset('panel.html' if logged else 'login.html'), 'text/html')
        if path == '/admin/style.css':
            return send(200, asset('style.css'), 'text/css')
        if path == '/admin/theme.js':
            return send(200, asset('theme.js'), 'text/javascript')
        if path == '/admin/login.js':
            return send(200, asset('login.js'), 'text/javascript')
        if path in ('/admin/test', '/admin/test/') and not logged:
            return send(200, asset('login.html'), 'text/html')
        if not logged:
            return send(401, {'error':'请先登录'})
        if path == '/admin/test' or path.startswith('/admin/test/'):
            return handler._personal_get(path[len('/admin/test'):] or '/', query or {})
        if path == '/admin/panel.js':
            return send(200, asset('panel.js'), 'text/javascript')
        if path == '/admin/stats':
            report = stats.report()
            report['crawl'].update(handler.crawl_status())
            return send(200, report)
        return send(404, {})
    if path not in ('/admin/login', '/admin/logout', '/admin/sync'):
        return send(404, {})
    # 只接受本域页面发起的 JSON 请求，后台路由不开放跨域。
    host = handler.headers.get('Host', '')
    origin = handler.headers.get('Origin', '')
    local = re.fullmatch(r'(127\.0\.0\.1|localhost):\d+', host) and origin == 'http://'+host
    if (not (local or (host == 'gacharank.onrender.com' and origin == 'https://'+host))
            or handler.headers.get('X-Owner-Request') != '1'
            or handler.headers.get_content_type() != 'application/json'):
        return send(403, {'error':'请求来源无效'})
    if path == '/admin/logout':
        auth.logout(token)
        return send(200, {'ok':True}, cookie='; Max-Age=0')
    if path == '/admin/sync':
        if not auth.valid(token):
            return send(401, {'error':'请先登录'})
        stats.signal.set()
        return send(202, {'ok':True})
    try:
        length = int(handler.headers.get('Content-Length', '0'))
        if (not 0 < length <= 1024 or handler.headers.get('Transfer-Encoding')
                or len(handler.headers.get_all('Content-Length', [])) != 1):
            raise ValueError
        form = json.loads(handler.rfile.read(length))
        if not isinstance(form, dict) or not isinstance(form.get('password'), str):
            raise ValueError
        form['password'].encode()
    except (ValueError, RecursionError, OSError):
        return send(400, {'error':'输入无效'})
    remember = form.get('remember') is True
    addr = handler.headers.get('CF-Connecting-IP') or handler.client_address[0]
    status, value = auth.login(form['password'], remember, addr)
    if status != 200:
        return send(status, {'error':{401:'密码不正确',429:'尝试次数过多，五分钟后重试',503:'站主后台尚未配置'}[status]})
    return send(200, {'ok':True}, cookie=value + ('; Max-Age=' + str(MAX_AGE) if remember else ''))
