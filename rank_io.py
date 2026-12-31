"""榜单服务和静态构建共用的文件读写与校验。"""
import base64
import hashlib
import json
import re
import os
from pathlib import Path
import tempfile


BASE = Path(__file__).resolve().parent
STATIC_DIR = BASE / 'dist_static'
# 这些条目已从整个在榜目录移出。单个地区关服的跨区游戏仍应保留其他版本。
RETIRED_IDS = frozenset(item['id'] for item in json.loads((BASE / 'retired_games.json').read_bytes()))
MAX_UPLOAD = 12 * 1024 * 1024
TREND_NAME = re.compile(r'([0-9]{1,12})_(cn|jp|kr|tw|us)_(week|month|3m|year|hourly)\.json')
ARCHIVE_NAME = re.compile(r'([0-9]{1,12})_(cn|jp|kr|tw|us)_(\d{4}-(?:0[1-9]|1[0-2]))\.json')


def expected_trends(data):
    return {'trends/%s_%s_%s.json' % (g['id'], country, rng)
            for country, group in data.get('countries', {}).items()
            for g in group['games'] if g.get('appid')
            for rng in ('week', 'month', '3m', 'year', 'hourly')}


def load_cookie():
    value = (os.getenv('QIMAI_COOKIE') or '').strip()
    if value:
        return value
    try:
        return (BASE / 'cookie.txt').read_text(encoding='utf-8-sig').strip()
    except FileNotFoundError:
        return ''


def json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def atomic_write_bytes(path, data):
    """先在目标目录写完，再替换文件。失败时清理临时文件，保留原件。"""
    path = Path(path)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', suffix='.tmp', delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def atomic_write_json(path, obj):
    atomic_write_bytes(path, json_bytes(obj))


def is_timestamp(value):
    # 以秒为单位，避免误把毫秒数或无穷大用作缓存时间。
    return type(value) in (int, float) and 0 < value < 253402300800


def has_ranks(data):
    """允许某个地区全部未上榜，但禁止空快照覆盖有排名的快照。"""
    if not isinstance(data, dict) or data.get('ok') is not True:
        return False
    devices = data.get('devices')
    iphone = devices.get('iphone') if isinstance(devices, dict) else None
    if not isinstance(iphone, dict) or not iphone.get('games'):
        return False
    countries = data.get('countries', {})
    if not isinstance(countries, dict):
        return False
    found = False
    for group in [iphone, *countries.values()]:
        if not isinstance(group, dict) or not isinstance(group.get('games'), list):
            return False
        for game in group['games']:
            if not isinstance(game, dict) or not game.get('id') or not isinstance(game.get('name'), str):
                return False
            ranks, cols = game.get('rank'), game.get('cols')
            if not isinstance(ranks, list) or not isinstance(cols, list) or len(ranks) != len(cols):
                return False
            for rank in ranks:
                if rank is not None:
                    if type(rank) is not int or rank < 1:
                        return False
                    found = True
    return found


def pickup_view(pickup_state=None):
    """页面与增量同步共享同一版本。单纯的来源巡检不改变版本。"""
    import pickups
    timeline = json.loads((BASE / 'up_timeline.json').read_text(encoding='utf-8'))
    timeline, windows = pickups.timeline(timeline,pickup_state or pickups.CURRENT)
    version = hashlib.sha256(json_bytes([timeline, windows])).hexdigest()[:20]
    return dict(ok=True, version=version, timelines=timeline, windows=windows)


def _asset_digest(body):
    return hashlib.sha256(body).hexdigest()[:24]


def image_versions(pickup_state=None):
    """up 目录与内嵌头像的内容摘要，作为图片地址的版本参数。"""
    import pickups
    state = pickup_state or pickups.CURRENT
    versions = {}
    up_dir = BASE / 'up'
    if up_dir.is_dir():
        for entry in sorted(up_dir.iterdir()):
            if entry.is_file() and entry.name.endswith('.png'):
                versions[entry.name] = _asset_digest(entry.read_bytes())
    for name, encoded in (state.get('images') or {}).items():
        versions[name] = _asset_digest(base64.b64decode(encoded))
    return versions


def render_index(static=False, hourly_files=(), *, personal=False, pickup_state=None, versions=None):
    """运行时页面和静态页面使用同一个模板和 UP 时间线。"""
    html = (BASE / 'index.html').read_text(encoding='utf-8')
    view = pickup_view(pickup_state)
    if versions is None:
        versions = image_versions(pickup_state)
    encoded = json_bytes(view['timelines']).decode('utf-8').replace('<', r'\u003c')
    placeholders = {
        'const STATIC_SITE = false;': 'const STATIC_SITE = %s;' % ('true' if static else 'false'),
        'const RETIRED_IDS = new Set();': 'const RETIRED_IDS = new Set(%s);' % json.dumps(sorted(RETIRED_IDS)),
        'const STATIC_HOURLY = [];': 'const STATIC_HOURLY = %s;' % json.dumps(sorted(
            name for name in hourly_files if TREND_NAME.fullmatch(name) and name.endswith('_hourly.json')
            and name.split('_', 1)[0] not in RETIRED_IDS)),
        'const UP_TIMELINES = {};': 'const UP_TIMELINES = %s;' % encoded,
        'const UP_WINDOWS = {};': 'const UP_WINDOWS = %s;' % json.dumps(view['windows'],separators=(',',':')),
        'const UP_ASSET_VERSIONS = {};': 'const UP_ASSET_VERSIONS = %s;' % json.dumps(versions, separators=(',', ':'), sort_keys=True),
        "let pickupVersion = '';": "let pickupVersion = '%s';" % view['version'],
    }
    if personal:
        placeholders['<head>'] = '<head>\n<link rel="icon" href="data:,">'
        placeholders["const PERSONAL_BASE = '';"] = "const PERSONAL_BASE = '/admin/test';"
    for marker, replacement in placeholders.items():
        if html.count(marker) != 1:
            raise ValueError('index.html 模板缺少唯一标记 ' + marker)
        html = html.replace(marker, replacement)
    return html
