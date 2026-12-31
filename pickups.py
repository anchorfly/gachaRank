"""Render polls sources off the request path. Pages stores a self-contained daily backup."""
import base64
import copy
from datetime import date, datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from PIL import Image
import pickup_sources as src
import cloud_banners
import launch_catalog

ROOT = Path(__file__).resolve().parent
SEED = json.loads((ROOT/'pickup_seed.json').read_bytes())
SEED.update({key: {'days': {}, 'checked': 0} for key in launch_catalog.CALENDARS})
CURRENT = {'feeds': SEED, 'images': {}}
INTERVAL = 3*3600
PAGES = 'https://anchorfly.github.io/gachaRank/pickups.json'
LIVE = 'https://gacharank.onrender.com/live/pickups.json'
LIMIT = 16_000_000


def icon_name(body):
    return 'auto_' + hashlib.sha256(body).hexdigest()[:24] + '.png'


def portrait(url, images):
    if not url:
        raise ValueError('missing portrait')
    if re.fullmatch(r'[a-zA-Z0-9_-]+\.png',url) and (ROOT/'up'/url).is_file():
        return url
    parts = urlsplit(url)
    hosts = {'pamyun.com','images.microcms-assets.io','gametora.com','media.prts.wiki','schaledb.com'}
    hosts.update({'patchwiki.biligame.com','wuwatracker.com','astravoy.net'})
    hosts.update(cloud_banners.HOSTS)
    if parts.scheme != 'https' or parts.netloc not in hosts:
        raise ValueError('unknown portrait host')
    with Image.open(io.BytesIO(src.download(url,2_000_000)),formats=['JPEG','WEBP','PNG']) as im:
        if min(im.size) < 32 or max(im.size)>2048:
            raise ValueError('invalid image dimensions')
        im.thumbnail((128,128))
        output = io.BytesIO()
        im.convert('RGBA').save(output,format='PNG')
    raw = output.getvalue()
    name = icon_name(raw)
    images[name] = base64.b64encode(raw).decode('ascii')
    return name


def validate(day, name, end):
    start = datetime.fromisoformat(day).replace(tzinfo=src.JST).timestamp()
    if date.fromisoformat(day).isoformat()!=day or (end is not None and not start < end <= start+100*86400):
        raise ValueError('invalid dates')
    if not isinstance(name,str) or not 1 <= len(name) <= 64 or re.search(r'[<>/\x00-\x1f]',name):
        raise ValueError('invalid name')


def referenced_images(feeds, images):
    """仅保留仍在时间线上的图，含其他区服或历史池共用的旧头像。"""
    used = {icon for feed in feeds.values() for group in feed['days'].values()
            for _, icon, _ in group}
    return {name: data for name, data in images.items() if name in used}


def refresh(state, now, read, *, force=False):
    result = copy.deepcopy(state)
    stamp = int(now.timestamp())
    for key, old in state['feeds'].items():
        if not force and stamp-old['checked'] < INTERVAL:
            continue
        try:
            images = {}
            days = copy.deepcopy(old['days'])
            cutoff = max(SEED[key]['days'], default='')
            latest = ''
            known = {item[0]:day for day,group in days.items() for item in group} if key==src.WUWA else {}
            schedule = read(key)
            if key in (src.WUWA,cloud_banners.AZ) and schedule is None:
                result['feeds'][key]['checked'] = stamp
                continue
            for day, name, url, end in schedule:
                latest = max(day,latest)
                if day <= cutoff or day > now.astimezone(src.JST).date().isoformat():
                    continue
                if name in known and known[name]!=day:
                    continue  # A later rerun can outlive the debut on a rolling calendar.
                validate(day,name,end)
                group = days.setdefault(day,[])
                hit = next((item for item in group if item[0]==name),None)
                if hit:
                    if end is not None:
                        hit[2] = end
                    # 上游可能在相同日期、角色名和网址下更正头像。只复查在用的自动图。
                    active = day == max(old['days'], default='') if hit[2] is None else hit[2] > stamp
                    if active and hit[1] in state['images']:
                        try:
                            hit[1] = portrait(url, images)
                        except Exception as exc:
                            print('[UP]', key, 'keeping previous portrait:', type(exc).__name__, flush=True)
                else:
                    if len(group)>=10 or len(images)>=64:
                        raise ValueError('unexpected number of portraits')
                    group.append([name,portrait(url,images),end])
            if not days or latest < max(old['days'], default=''):
                raise ValueError('empty or outdated schedule')
            feeds = {**result['feeds'], key: {'checked':stamp,'days':days}}
            merged = referenced_images(feeds, {**result['images'], **images})
            if sum(map(len,merged.values())) > LIMIT-1_000_000:
                raise ValueError('backup size limit')
            result = {'feeds': feeds, 'images': merged}
            print('[UP]',key,'latest',max(days),flush=True)
        except Exception as exc:
            print('[UP]',key,'keeping previous schedule:',type(exc).__name__,str(exc)[:120],flush=True)
    return result


def restore(state, url):
    """Merge by service and day. A stale mirror must never erase more recent entries."""
    try:
        if isinstance(url, Path):
            if not url.is_file() or url.stat().st_size > LIMIT:
                return state
            payload = json.loads(url.read_bytes())
        else:
            payload = json.loads(src.download(url,LIMIT))
        feeds = payload['feeds']
        if not isinstance(feeds,dict):
            raise ValueError('invalid feeds')
    except Exception as exc:
        print('[UP] backup unavailable',type(exc).__name__,flush=True)
        return state
    result = copy.deepcopy(state)
    for key, previous in state['feeds'].items():
        try:
            feed = feeds.get(key)
            if not feed or not 0 < feed['checked'] <= time.time()+300:
                continue
            # 备份的巡检时间可能更早，但仍有主站重启后丢失的历史池。
            newer = feed['checked'] > previous['checked']
            days, images = {}, {}
            for day, group in feed['days'].items():
                if day <= max(SEED[key]['days'], default='') or (not newer and day in previous['days']):
                    continue
                if not 1 <= len(group) <= 10:
                    raise ValueError('empty or oversized day')
                for name,icon,end in group:
                    validate(day,name,end)
                    if re.fullmatch(r'auto_[a-f0-9]{24}\.png',icon):
                        encoded = payload['images'][icon]
                        raw = base64.b64decode(encoded,validate=True)
                        if icon_name(raw)!=icon or not raw.startswith(b'\x89PNG\r\n\x1a\n'):
                            raise ValueError('damaged backup image')
                        images[icon] = encoded
                    elif not re.fullmatch(r'[a-zA-Z0-9_-]+\.png',icon) or not (ROOT/'up'/icon).is_file():
                        raise ValueError('unknown image')
                days[day] = group
            # 同一分服验证完成后再提交，单张损坏的头像不能阻断其他游戏恢复。
            result['images'].update(images)
            result['feeds'][key]['days'].update(days)
            if newer:
                result['feeds'][key]['checked'] = feed['checked']
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError) as exc:
            print('[UP]',key,'backup skipped',type(exc).__name__,flush=True)
    result['images'] = referenced_images(result['feeds'], result['images'])
    return result


def timeline(base, state):
    timelines = copy.deepcopy(base)
    windows = {}
    for key, feed in state['feeds'].items():
        gid,region = key.split('/')
        if key in launch_catalog.CALENDARS:
            # Explicit empty scopes keep CN-only banners out of overseas storefronts.
            if region == 'all':
                timelines.setdefault(gid, [])
            else:
                timelines.setdefault(gid, {'cn': [], 'default': []}).setdefault(region, [])
            if not feed['days']:
                continue
        if gid not in timelines:
            continue
        base_rows = timelines[gid] if region=='all' else timelines[gid][region]
        rows = {row[0]:row for row in base_rows}
        windows[key] = {}
        for day, group in feed['days'].items():
            rows.setdefault(day,[day,' / '.join(x[0] for x in group),*[x[1] for x in group]])
            ends = {name:end for name,_,end in group}
            names = rows[day][1].split(' / ')
            if all(n in ends for n in names):
                windows[key][day] = [ends[n] for n in names]
        ordered = [rows[ds] for ds in sorted(rows)]
        if region=='all':
            timelines[gid] = ordered
        else:
            timelines[gid][region] = ordered
        if gid==src.UMA and region=='jp':
            timelines[gid]['default'] = timelines[gid]['jp']
            windows[gid+'/default'] = windows[key]
    return timelines, windows


def poll(state):
    now = datetime.now(timezone.utc)
    base = json.loads((ROOT/'up_timeline.json').read_bytes())
    return refresh(state,now,src.reader(now,base))


def worker(publish, pages):
    global CURRENT
    restored = False
    def install(new):
        global CURRENT
        if new != CURRENT:
            CURRENT = new
            publish()
    while True:
        try:
            # 首次启动时备份站可能暂不可用。即使当期抓取成功，也要重试恢复历史。
            if not restored or any(not item['checked'] for item in CURRENT['feeds'].values()):
                backup = restore(CURRENT,pages+'pickups.json')
                restored = backup is not CURRENT
                install(backup)
            install(poll(CURRENT))
        except Exception as exc:
            print('[UP] refresh failed',type(exc).__name__,flush=True)
        time.sleep(1800)


def archive():
    state = restore(CURRENT,PAGES)
    result = poll(restore(state,LIVE))
    stale = [key for key,feed in result['feeds'].items() if time.time()-feed['checked'] >= INTERVAL]
    print('[UP] archive',len(result['feeds']),'feeds; stale:',stale,flush=True)
    return result
