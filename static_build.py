# -*- coding: utf-8 -*-
"""把当前服务端数据预先抓取成纯静态文件，供 GitHub Pages 免费托管。

用法：
    python static_build.py [输出目录] [--frontend-only]

仅更新页面时不会请求网络或改写榜单和趋势快照。
"""
import argparse
import base64
import pickups
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
import crawl_health as health
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from rank_io import expected_trends, atomic_write_bytes, has_ranks, is_timestamp, json_bytes, render_index

BASE = os.path.dirname(os.path.abspath(__file__))
HOURLY_DAYS_AGO = 91


def _copy_if_changed(src, dst):
    try:
        ss, ds = os.stat(src), os.stat(dst)
        if ds.st_size == ss.st_size and ds.st_mtime_ns == ss.st_mtime_ns:
            return dst
    except OSError:
        pass
    return shutil.copy2(src, dst)


def check_timelines(timelines, icon_dir, today):
    # 对应前端按日期查找的有序数组。多角色同池共享日期，后面可列出多张图。
    for gid, raw in timelines.items():
        regions = raw if isinstance(raw, dict) else {'all':raw}
        for region, entries in regions.items():
            prev = date.min
            for ds, name, *icons in entries:
                current = date.fromisoformat(ds)
                if current <= prev or not name or not icons:
                    raise ValueError(f'卡池日期重复、乱序或缺少信息 {gid}/{region} {ds}')
                prev = current
                for icon in icons:
                    if not icon or Path(icon).name != icon or not (icon_dir / icon).is_file():
                        raise ValueError(f'缺少卡池图标 {gid}/{region} {ds} {icon}')
    uma = timelines.get('1544031895')
    if uma:
        if uma['jp'] != uma['default']:
            raise ValueError('赛马娘日服与默认卡池记录不一致')
        latest = max((row[0] for row in uma['jp'] if row[0] <= today.isoformat()), default='')
        if not latest or today - date.fromisoformat(latest) >= timedelta(days=14):
            print(f'::warning file=up_timeline.json::赛马娘日服卡池已两周未更新，请核对官方公告。最近记录 {latest}')


def write_frontend(out_dir, stage=None):
    out_dir = Path(out_dir)
    if out_dir.resolve() == Path(BASE).resolve():
        raise ValueError('输出目录不能是源码目录')
    out_dir.mkdir(exist_ok=True, parents=True)
    hourly = {p.name for p in (out_dir / 'trends').glob('*_hourly.json')}
    if stage:
        hourly.update(p.name for p in (stage / 'trends').glob('*_hourly.json'))
    cloud = os.getenv('GITHUB_ACTIONS') == 'true' and os.getenv('GITHUB_WORKFLOW') == 'Deploy static rank page'
    state = pickups.archive() if cloud else pickups.restore(pickups.CURRENT, out_dir/'pickups.json')
    html = render_index(static=True, hourly_files=hourly, pickup_state=state)
    up_src = Path(BASE) / 'up'
    if up_src.is_dir():
        shutil.copytree(up_src, out_dir / 'up', dirs_exist_ok=True, copy_function=_copy_if_changed)
    for name,encoded in state['images'].items():
        atomic_write_bytes(out_dir/'up'/name,base64.b64decode(encoded))
    merged, _ = pickups.timeline(json.loads((Path(BASE)/'up_timeline.json').read_bytes()),state)
    check_timelines(merged,out_dir/'up',datetime.now(timezone(timedelta(hours=8))).date())
    atomic_write_bytes(out_dir/'pickups.json',json_bytes(state))
    atomic_write_bytes(out_dir / 'index.html', html.encode('utf-8'))
    (out_dir / '.nojekyll').touch(exist_ok=True)


def build_data(serve, out_dir):
    trends_dir = Path(out_dir) / 'trends'
    trends_dir.mkdir(parents=True, exist_ok=True)

    # 监视到快照变化触发全量构建时，强制刷新 appinfo，保证 data.json 的 snapshot 时间同步更新
    if os.environ.get('FORCE_META') == '1':
        serve.STORE.meta_ts = 0

    check_limit()
    games = serve.GAMES

    # 0) 版本历史缓存过期时批量签名并并发刷新（避免逐个拉起 node 与重复落盘）
    now = time.time()
    stale_versions = []
    for g in games:
        if g.get('kind') == 'app':  # 应用直接使用 appinfo 中的版本日期。
            continue
        aid = g['id']
        c = serve.VERSION_CACHE.get(aid)
        if not serve.version_is_current(c, now):
            stale_versions.append(aid)
    if stale_versions:
        tv = time.time()
        v_in = []
        for aid in stale_versions:
            vc = serve.PRIMARY_COUNTRY.get(str(aid), 'cn')
            v_in.append({'path': '/app/version', 'params': {'appid': serve.appid_for(aid, vc) or aid, 'country': vc}})
        v_urls = serve.sign(v_in)
        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(lambda pair: health.call('build', serve.PRIMARY_COUNTRY.get(pair[0], 'cn'),
                                                 serve.fetch_versions, pair[0], pre_url=pair[1], save=False),
                        zip(stale_versions, v_urls)))
        serve.save_versions_cache()
        print('versions refreshed=%d in %.1fs' % (len(stale_versions), time.time() - tv), flush=True)

    check_limit()
    # 更新日期缓存过期或新增游戏缺缓存时同步刷新
    if serve.UPDATES.updates_due(games):
        tu = time.time()
        count = serve.UPDATES.refresh_updates(games)
        print('updates refreshed=%d in %.1fs' % (count, time.time() - tu), flush=True)

    # 1) 榜单数据
    t0 = time.time()
    data = serve.STORE.refresh(update_dates=False, for_build=True)
    check_limit()
    if not has_ranks(data) or not is_timestamp(data.get('fetched_ts')):
        raise SystemExit('rank data failed')
    ok_rank = data.get('ok_rank', 0) or 0
    need_rank = data.get('need_rank', 0) or 0
    if not need_rank or ok_rank * 10 < need_rank * 9:
        raise SystemExit('qimai rate limited: rank data incomplete ok_rank=%s need=%s' % (ok_rank, need_rank))
    data = dict(data, full_ts=data['fetched_ts'])
    (Path(out_dir) / 'data.json').write_bytes(json_bytes(data))
    print('data.json games=%d ok_rank=%d need_rank=%d in %.1fs' % (
        len(data['devices']['iphone']['games']), ok_rank, need_rank, time.time() - t0), flush=True)

    # 国区三个月小时表同时供周/月使用。海外全年日表裁出较短周期。
    pairs = [(g['id'], c) for g in games for c in serve.COUNTRIES if serve.appid_for(g['id'], c)]
    jobs = [(gid, c, rng) for gid, c in pairs for rng in (('3m','year') if c == 'cn' else ('year',))]
    overseas = [(gid,c,'hourly') for gid,c in pairs if c != 'cn']

    def run(job, urls):
        gid,c,rng = job
        if rng == 'hourly':
            return serve.fetch_hourly_window_payload(gid,c,HOURLY_DAYS_AGO,urls[0])
        return serve.fetch_trend(gid,rng,fresh=True,country=c,pre_url=urls[0],
                                 daily_pre_url=urls[-1] if len(urls)>1 else None,
                                 include_hourly=(rng == '3m'))

    def write(job, result):
        gid,c,rng = job
        def save(name, obj):
            path = '%s_%s_%s.json' % (gid,c,name)
            if not serve._valid_trend(obj, path):
                raise ValueError('invalid trend ' + path)
            (trends_dir / path).write_bytes(json_bytes(obj))

        hourly = result.pop('hourly', None)
        save(rng, result)
        if rng == '3m':
            save('hourly', hourly)
        if rng == '3m' or (rng == 'year' and c != 'cn'):
            for short in ('week','month') if c == 'cn' else ('week','month','3m'):
                save(short, clip_daily(result, short, serve.TREND_DAYS_AGO[short]))

    def batch(tasks, workers, kind='build'):
        inputs, offsets = [], {}
        for job in tasks:
            gid,c,rng = job
            args = (serve.hourly_window_request_params(gid,c,HOURLY_DAYS_AGO) if rng == 'hourly'
                    else serve.trend_request_params(gid,rng,c))
            start = len(inputs)
            inputs.append({'path':'/app/rankMore','params':args})
            if c == 'cn' and rng == 'year':
                inputs.append({'path':'/app/rankMore','params':dict(args, day='1', rankEchartType='1')})
            offsets[job] = slice(start,len(inputs))
        urls = serve.sign(inputs) if inputs else []
        failed = []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # 每批最多一个工作池的请求在途。发现限流立即停止派发。
            for i in range(0,len(tasks),workers):
                check_limit()
                futures = {pool.submit(health.call, kind, job[1], run, job, urls[offsets[job]]):job for job in tasks[i:i+workers]}
                for future in as_completed(futures):
                    job = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = {'ok':False, 'error':str(exc)}
                    if health.limited(result) or health.gate.blocked():
                        raise SystemExit('qimai rate limited')
                    if not result or not result.get('ok'):
                        failed.append(job)
                    else:
                        write(job, result)
        return failed

    for title,tasks in [('hourly',overseas),('trends',jobs)]:
        health.gate.sync()
        check_limit()
        failed = batch(tasks, 12)
        if failed:
            print('retrying', title, len(failed), flush=True)
            failed = batch(failed, 6, 'retry')
        if failed:
            raise SystemExit('incomplete %s: %s' % (title,failed[:4]))
        print('%s jobs=%d failed=0' % (title,len(tasks)), flush=True)


def check_limit():
    if health.gate.blocked():
        raise SystemExit('qimai rate limited')


def clip_daily(source, rng, days):
    start = date.fromisoformat(source['edate']) - timedelta(days=days)
    floor = int(datetime.combine(start, datetime.min.time(), health.TZ).timestamp()*1000)
    series = []
    for item in source['series']:
        points = [p for p in item['points'] if p[0] >= floor]
        if any(v is not None for t,v in points):
            series.append(dict(item, points=points))
    return dict(source, range=rng, sdate=start.isoformat(), series=series,
                empty_reason='' if series else '暂无排名趋势数据')


def build_site(out_dir):
    import serve

    if not serve.COOKIE:
        raise SystemExit('未配置数据源凭据，仅更新页面请使用 --frontend-only')
    out_dir = Path(out_dir).resolve()
    if out_dir == Path(BASE).resolve():
        raise ValueError('输出目录不能是源码目录')
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    # 抓取失败或被限流时，不发布构建了一半的文件。榜单最后替换。
    with tempfile.TemporaryDirectory(dir=out_dir.parent, prefix='.rank-build-') as tmp:
        stage = Path(tmp)
        old_setting = serve.HOURLY_CACHE_ENABLED
        try:
            serve.HOURLY_CACHE_ENABLED = False
            build_data(serve, stage)
            required = expected_trends(json.loads((stage / 'data.json').read_bytes()))
            missing = [name for name in required if not (stage / name).is_file()]
            if not required or missing:
                raise ValueError('本轮趋势不完整，取消发布 missing=%d' % len(missing))
        finally:
            serve.HOURLY_CACHE_ENABLED = old_setting
        target = out_dir / 'data.json'
        if target.exists():
            try:
                previous = json.loads(target.read_bytes())
            except ValueError:
                previous = {}
            new_time = json.loads((stage / 'data.json').read_bytes())['fetched_ts']
            if has_ranks(previous) and is_timestamp(previous.get('fetched_ts')) and previous['fetched_ts'] > new_time:
                raise ValueError('已存在更新时间更晚的榜单')
        write_frontend(out_dir, stage)
        (out_dir / 'trends').mkdir(exist_ok=True)
        for trend in (stage / 'trends').glob('*.json'):
            os.replace(trend, out_dir / 'trends' / trend.name)
        os.replace(stage / 'data.json', target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, nargs='?', default=Path(BASE) / 'dist_static')
    parser.add_argument('--frontend-only', action='store_true', help='只同步页面和本地图片')
    args = parser.parse_args()
    if args.frontend_only:
        write_frontend(args.output)
    else:
        health.gate.sync()
        try:
            build_site(args.output)
        finally:
            health.gate.sync(final=True)
    print('done ->', args.output, flush=True)


if __name__ == '__main__':
    main()
