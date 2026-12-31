# -*- coding: utf-8 -*-
"""把已发布的最近小时级排名按月份追加归档，供网站查询超过七麦保留期的历史。

用法：
    python archive_hourly.py [--source URL或本地目录] [--output 输出目录] [--today YYYY-MM-DD]

只归档北京时间今天之前已经结束的日期，因此同一天重复执行不会反复改文件。
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import time

import requests
from rank_io import ARCHIVE_NAME, atomic_write_json, json_bytes

BASE = Path(__file__).resolve().parent
DEFAULT_SOURCE = 'https://anchorfly.github.io/gachaRank/'
DEFAULT_OUTPUT = BASE / 'history' / 'hourly'
TZ8 = timezone(timedelta(hours=8))
KEEP_SERIES = {'36', '6014'}


def _series_id(series):
    if not isinstance(series, dict):
        return ''
    sid = str(series.get('id') or '').strip()
    if sid in KEEP_SERIES:
        return sid
    name = str(series.get('name') or '')
    if not sid and name.startswith('总榜'):
        return '36'
    if not sid and name.startswith('游戏('):
        return '6014'
    return ''


def _valid_point(point):
    return (isinstance(point, list) and len(point) == 2
            and type(point[0]) is int and 0 < point[0] < 253402214400000
            and (point[1] is None or (type(point[1]) is int and point[1] > 0)))


def _month_bounds_ms(month):
    y, m = map(int, month.split('-'))
    start = datetime(y, m, 1, tzinfo=TZ8)
    end = datetime(y + 1, 1, 1, tzinfo=TZ8) if m == 12 else datetime(y, m + 1, 1, tzinfo=TZ8)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _valid_month_archive(data, name):
    match = ARCHIVE_NAME.fullmatch(name)
    if not match or not isinstance(data, dict) or data.get('ok') is not True:
        return False
    gid, country, month = match.groups()
    if (str(data.get('game_id')), data.get('country'), data.get('month')) != (gid, country, month):
        return False
    series = data.get('series')
    if not isinstance(series, list):
        return False
    lo, hi = _month_bounds_ms(month)
    for s in series:
        if not isinstance(s, dict) or not isinstance(s.get('points'), list):
            return False
        for point in s['points']:
            if not _valid_point(point) or not (lo <= point[0] < hi):
                return False
    return True


def _extract_completed(payload, pair, today):
    """从一份小时级响应中只取出总榜和游戏总榜、且早于今天的数据。"""
    if not isinstance(payload, dict) or payload.get('ok') is not True:
        return None
    if (str(payload.get('game_id')), payload.get('country')) != pair:
        return None
    series = payload.get('series')
    if not isinstance(series, list):
        return None
    selected = {}
    names = {}
    for s in series:
        sid = _series_id(s)
        if not sid or sid in selected:
            continue
        selected[sid] = s
        names[sid] = str(s.get('name') or sid)
    if not selected:
        return {}, {}
    by_ts = {}
    for sid, s in selected.items():
        for point in s.get('points') or []:
            if not _valid_point(point):
                continue
            ts, val = point
            d = datetime.fromtimestamp(ts / 1000, TZ8).date()
            if d >= today:
                continue
            by_ts.setdefault(ts, {})[sid] = val
    # 一条曲线都没有有效排名的时刻不进入归档。
    by_ts = {ts: vals for ts, vals in by_ts.items() if any(v is not None for v in vals.values())}
    return by_ts, names


def merge_hourly_payload(payload, pair, today, out_dir):
    """把一份小时级响应合并到输出目录的月度文件中，返回更新过的文件名列表。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted = _extract_completed(payload, pair, today)
    if extracted is None:
        raise ValueError('invalid hourly payload')
    by_ts, names = extracted
    if not by_ts:
        return []

    months = {}
    for ts, vals in by_ts.items():
        month = datetime.fromtimestamp(ts / 1000, TZ8).strftime('%Y-%m')
        months.setdefault(month, {})[ts] = vals

    changed = []
    gid, country = pair
    step = payload.get('step') if type(payload.get('step')) is int and payload.get('step') > 0 else 3600
    for month, new_ts in sorted(months.items()):
        name = '%s_%s_%s.json' % (gid, country, month)
        path = out_dir / name
        existing = None
        if path.exists():
            try:
                existing = json.loads(path.read_bytes())
            except ValueError:
                raise ValueError('归档文件损坏: ' + name)
            if not _valid_month_archive(existing, name):
                raise ValueError('归档文件格式无效: ' + name)
        all_names = dict(names)
        merged = {}
        if existing:
            for s in existing.get('series', []):
                sid = str(s.get('id') or '')
                if sid not in KEEP_SERIES:
                    continue
                all_names[sid] = str(s.get('name') or all_names.get(sid) or sid)
                for point in s.get('points', []):
                    merged.setdefault(point[0], {})[sid] = point[1]
        old_signature = _series_signature(merged, all_names)
        for ts, vals in new_ts.items():
            row = merged.setdefault(ts, {})
            for sid, val in vals.items():
                # 一条曲线补到新值时，同一时间的另一条曲线可能暂缺。
                if val is not None or sid not in row:
                    row[sid] = val
        # 过滤掉两条曲线都为空的时刻。
        merged = {ts: vals for ts, vals in merged.items() if any(v is not None for v in vals.values())}
        if _series_signature(merged, all_names) == old_signature and existing is not None:
            continue
        ordered_ids = [sid for sid in ('36', '6014') if sid in all_names]
        series = []
        for sid in ordered_ids:
            points = []
            for ts in sorted(merged):
                val = merged[ts].get(sid)
                points.append([ts, val if isinstance(val, int) and val > 0 else None])
            if any(p[1] is not None for p in points):
                series.append({'id': sid, 'name': all_names[sid], 'points': points})
        doc = {
            'ok': True, 'game_id': gid, 'country': country, 'range': 'hourly',
            'month': month, 'step': step, 'updated_ts': int(time.time()), 'series': series,
        }
        if not _valid_month_archive(doc, name):
            raise ValueError('生成归档文件无效: ' + name)
        atomic_write_json(path, doc)
        changed.append(name)
    return changed


def _series_signature(merged, names):
    return json.dumps([sorted((sid, names.get(sid, sid)) for sid in KEEP_SERIES if sid in names),
                       sorted((ts, sorted(vals.items())) for ts, vals in merged.items())],
                      ensure_ascii=False, separators=(',', ':')) if merged else '[]'


def build_manifest(out_dir):
    """扫描归档目录生成清单；返回 (manifest, changed)。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    keys = {}
    global_min = ''
    if out_dir.is_dir():
        for path in sorted(out_dir.glob('*.json')):
            match = ARCHIVE_NAME.fullmatch(path.name)
            if not match:
                continue
            try:
                doc = json.loads(path.read_bytes())
            except (OSError, ValueError) as exc:
                raise ValueError('无法读取归档 ' + path.name) from exc
            if not _valid_month_archive(doc, path.name):
                raise ValueError('归档格式无效 ' + path.name)
            gid, country, month = match.groups()
            key = gid + '_' + country
            info = keys.setdefault(key, {'months': [], 'min': ''})
            info['months'].append(month)
            for s in doc.get('series', []):
                for ts, val in s.get('points', []):
                    if val is None:
                        continue
                    ds = datetime.fromtimestamp(ts / 1000, TZ8).strftime('%Y-%m-%d')
                    if not info['min'] or ds < info['min']:
                        info['min'] = ds
                    if not global_min or ds < global_min:
                        global_min = ds
    for info in keys.values():
        info['months'] = sorted(set(info['months']))
    manifest_path = out_dir / 'index.json'
    old = None
    if manifest_path.exists():
        try:
            old = json.loads(manifest_path.read_bytes())
        except ValueError:
            old = None
    core = {'ok': True, 'min_date': global_min, 'keys': dict(sorted(keys.items()))}
    if old and isinstance(old, dict) and all(old.get(k) == v for k, v in core.items()):
        return old, False
    manifest = dict(core, updated_ts=int(time.time()),
                    updated_at=datetime.now(TZ8).strftime('%Y-%m-%d %H:%M:%S'))
    # 首次没有任何归档时也写一份空清单，接口可以直接返回。
    atomic_write_json(manifest_path, manifest)
    return manifest, True


class Source:
    def __init__(self, source):
        self.raw = source
        self.is_http = source.startswith(('http://', 'https://'))
        self.base = source.rstrip('/') + '/' if self.is_http else Path(source)

    def read(self, rel, retries=2):
        if not self.is_http:
            return (self.base / rel).read_bytes()
        url = self.base + rel
        last = None
        for attempt in range(retries + 1):
            try:
                r = requests.get(url, timeout=(4, 25), headers={'Cache-Control': 'no-cache'})
                if r.status_code == 200:
                    return r.content
                last = 'HTTP %s' % r.status_code
                if r.status_code == 404:
                    raise FileNotFoundError(url)
                if r.status_code < 500:
                    break
            except FileNotFoundError:
                raise
            except requests.RequestException as exc:
                last = type(exc).__name__
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError('读取失败 %s (%s)' % (rel, last or 'unknown'))


def active_pairs(data):
    pairs = set()
    countries = data.get('countries') if isinstance(data, dict) else None
    if not isinstance(countries, dict):
        return []
    for country, group in countries.items():
        if country not in ('cn', 'jp', 'kr', 'tw', 'us') or not isinstance(group, dict):
            continue
        for game in group.get('games') or []:
            if isinstance(game, dict) and game.get('id') and game.get('appid'):
                pairs.add((str(game['id']), country))
    return sorted(pairs)


def run(source_url, out_dir, today, workers=8, *, strict=False):
    src = Source(source_url)
    data = json.loads(src.read('data.json'))
    pairs = active_pairs(data)
    if not pairs:
        raise SystemExit('未从数据源找到可归档的游戏')

    def fetch(pair):
        gid, country = pair
        rel = 'trends/%s_%s_hourly.json' % (gid, country)
        try:
            return pair, json.loads(src.read(rel)), None
        except FileNotFoundError:
            return pair, None, 'missing'
        except Exception as exc:
            return pair, None, str(exc)[:160]

    changed = set()
    failed = []
    missing = []
    with ThreadPoolExecutor(max_workers=max(1, min(12, workers))) as ex:
        futs = [ex.submit(fetch, pair) for pair in pairs]
        for fut in as_completed(futs):
            pair, payload, err = fut.result()
            if err:
                (missing if err == 'missing' else failed).append((pair, err))
                continue
            try:
                files = merge_hourly_payload(payload, pair, today, out_dir)
                changed.update(files)
            except Exception as exc:
                failed.append((pair, str(exc)[:160]))
    if strict and (missing or failed):
        raise SystemExit('归档未完成 failed=%d missing=%d' % (len(failed), len(missing)))
    if len(missing) + len(failed) == len(pairs) or len(missing) + len(failed) > max(3, int(len(pairs) * 0.05)):
        raise SystemExit('小时文件不完整 failed=%d missing=%d total=%d' % (len(failed), len(missing), len(pairs)))
    manifest, manifest_changed = build_manifest(out_dir)
    print('pairs=%d changed=%d manifest_changed=%s min_date=%s failed=%d missing=%d' % (
        len(pairs), len(changed), manifest_changed, manifest.get('min_date') or '-',
        len(failed), len(missing)), flush=True)
    if failed:
        print('failed sample:', failed[:5], flush=True)


def run_daily(out_dir, now, workers=8, *, attempts=1):
    from daily_jobs import PAGES, LIVE, fresh_source
    marker = out_dir / '.archived-through'
    today = now.date()
    through = (today - timedelta(days=1)).isoformat()
    if marker.exists() and marker.read_text('utf8').strip() == through:
        print('已完成归档', through)
        return
    for attempt in range(attempts):
        if attempt:
            print('等待当天快照发布，20 秒后复查', flush=True)
            time.sleep(20)
            now = datetime.now(TZ8)
        for base in (PAGES, LIVE):
            if not fresh_source(base, now):
                continue
            print('归档数据源', base, flush=True)
            run(base, out_dir, today, workers=workers, strict=True)
            marker.write_text(through + '\n', encoding='utf8')
            return
    raise SystemExit('等待今日完整快照，暂缓归档')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', default=DEFAULT_SOURCE, help='已发布站点地址或本地静态目录')
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--today', help='覆盖当天日期（北京时间），仅供测试')
    parser.add_argument('--workers', type=int, default=8)
    args = parser.parse_args()
    today = date.fromisoformat(args.today) if args.today else datetime.now(TZ8).date()
    if os.environ.get('DAILY_ARCHIVE') == 'true':
        run_daily(args.output, datetime.now(TZ8), workers=args.workers, attempts=13)
    else:
        run(args.source, args.output, today, workers=args.workers)


if __name__ == '__main__':
    main()
