# -*- coding: utf-8 -*-
"""把当前服务端数据预先抓取成纯静态文件，供 GitHub Pages 免费托管。

用法：
    python static_build.py [输出目录] [--frontend-only]

仅更新页面时不会请求网络或改写榜单和趋势快照。
"""
import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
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
    html = render_index(static=True, hourly_files=hourly)
    up_src = Path(BASE) / 'up'
    check_timelines(json.loads((Path(BASE) / 'up_timeline.json').read_bytes()), up_src,
                    datetime.now(timezone(timedelta(hours=8))).date())
    if up_src.is_dir():
        shutil.copytree(up_src, out_dir / 'up', dirs_exist_ok=True, copy_function=_copy_if_changed)
    atomic_write_bytes(out_dir / 'index.html', html.encode('utf-8'))
    (out_dir / '.nojekyll').touch(exist_ok=True)


def build_data(serve, out_dir):
    trends_dir = Path(out_dir) / 'trends'
    trends_dir.mkdir(parents=True, exist_ok=True)

    # 监视到快照变化触发全量构建时，强制刷新 appinfo，保证 data.json 的 snapshot 时间同步更新
    if os.environ.get('FORCE_META') == '1':
        serve.STORE.meta_ts = 0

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
            list(ex.map(lambda pair: serve.fetch_versions(pair[0], pre_url=pair[1], save=False), zip(stale_versions, v_urls)))
        serve.save_versions_cache()
        print('versions refreshed=%d in %.1fs' % (len(stale_versions), time.time() - tv), flush=True)

    # 更新日期缓存过期或新增游戏缺缓存时同步刷新
    if serve.UPDATES.updates_due(games):
        tu = time.time()
        count = serve.UPDATES.refresh_updates(games)
        print('updates refreshed=%d in %.1fs' % (count, time.time() - tu), flush=True)

    # 1) 榜单数据
    t0 = time.time()
    data = serve.STORE.refresh(update_dates=False, for_build=True)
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

    # 2) 全部游戏 × 全部国家/地区 × 全部时间范围的趋势（无海外版本的游戏跳过）
    jobs = []
    for g in games:
        for country in serve.COUNTRIES:
            if not serve.appid_for(g['id'], country):
                continue
            for rng in serve.TREND_RANGES:
                jobs.append((g['id'], country, rng))
    t1 = time.time()
    failed = []
    fail_errs = {}

    # 一次性为全部趋势请求签名，避免几百次拉起 node 进程
    signed_inputs = []
    job_idx = {}
    year_daily_idx = {}
    for job in jobs:
        game_id, country, rng = job
        tp = serve.trend_request_params(game_id, rng, country)
        job_idx[job] = len(signed_inputs)
        signed_inputs.append({'path': '/app/rankMore', 'params': tp})
        if country == 'cn' and rng == 'year':
            dp = dict(tp)
            dp['day'] = '1'
            dp['rankEchartType'] = '1'
            year_daily_idx[job] = len(signed_inputs)
            signed_inputs.append({'path': '/app/rankMore', 'params': dp})
    # 国服小时级数据直接复用近三个月趋势响应里的 day=0 小时表；
    # 海外地区趋势是日级数据，额外请求与前端可选范围一致的小时表，既生成小时级静态文件，也预热当日最高排名。
    hourly_pairs = sorted(set((job[0], job[1]) for job in jobs if job[1] != 'cn'))
    hourly_idx = {}
    for pair in hourly_pairs:
        params = serve.hourly_window_request_params(pair[0], pair[1], days=HOURLY_DAYS_AGO)
        if params:
            hourly_idx[pair] = len(signed_inputs)
            signed_inputs.append({'path': '/app/rankMore', 'params': params})
    ts = time.time()
    signed_urls = serve.sign(signed_inputs) if signed_inputs else []
    job_urls = {job: signed_urls[i] for job, i in job_idx.items()}
    year_daily_urls = {job: signed_urls[i] for job, i in year_daily_idx.items()}
    hourly_urls = {pair: signed_urls[i] for pair, i in hourly_idx.items()}
    print('trends signed=%d hourly=%d year_daily=%d in %.1fs' % (len(jobs), len(hourly_urls), len(year_daily_urls), time.time() - ts), flush=True)

    def write_hourly(game_id, country, payload):
        (trends_dir / ('%s_%s_hourly.json' % (game_id, country))).write_bytes(json_bytes(payload))

    # 预先生成非国服最近几天的多日小时级静态文件，同时预热当日最高排名缓存
    hourly_failed = []
    if hourly_urls:
        th = time.time()
        with ThreadPoolExecutor(max_workers=12) as ex:
            futs = {ex.submit(serve.fetch_hourly_window_payload, pair[0], pair[1], HOURLY_DAYS_AGO, url): pair for pair, url in hourly_urls.items()}
            for fut in as_completed(futs):
                pair = futs[fut]
                try:
                    payload = fut.result()
                except Exception as e:
                    payload = {'ok': False, 'error': str(e)[:200]}
                if payload and payload.get('ok'):
                    write_hourly(pair[0], pair[1], payload)
                else:
                    hourly_failed.append((pair, str((payload or {}).get('error') or 'hourly payload failed')))
        print('hourly window fetched=%d failed=%d in %.1fs' % (len(hourly_urls) - len(hourly_failed), len(hourly_failed), time.time() - th), flush=True)
    if hourly_failed:
        rate_limited_h = [pair for pair, err in hourly_failed if '账号异常' in err or '半小时后重试' in err]
        if rate_limited_h:
            print('rate limited on hourly windows, abort:', rate_limited_h[:5], flush=True)
            raise SystemExit('qimai rate limited')
        print('retrying failed hourly windows:', [pair for pair, _ in hourly_failed], flush=True)
        try:
            rh_in = []
            rh_idx = {}
            for pair, _ in hourly_failed:
                rh_idx[pair] = len(rh_in)
                rh_in.append({'path': '/app/rankMore', 'params': serve.hourly_window_request_params(pair[0], pair[1], days=HOURLY_DAYS_AGO)})
            rh_signed = serve.sign(rh_in)
            rh_urls = {pair: rh_signed[i] for pair, i in rh_idx.items()}
        except Exception:
            rh_urls = {}
        still_h = []
        with ThreadPoolExecutor(max_workers=6) as ex:
            rfuts = {
                ex.submit(serve.fetch_hourly_window_payload, pair[0], pair[1], HOURLY_DAYS_AGO, rh_urls.get(pair)): pair
                for pair, _ in hourly_failed
            }
            for fut in as_completed(rfuts):
                pair = rfuts[fut]
                try:
                    payload = fut.result()
                except Exception as e:
                    payload = {'ok': False, 'error': str(e)[:200]}
                if payload and payload.get('ok'):
                    write_hourly(pair[0], pair[1], payload)
                else:
                    still_h.append((pair, str((payload or {}).get('error') or 'hourly payload failed')))
        if still_h:
            print('hourly still failed:', still_h[:10], flush=True)
            if len(still_h) > max(5, int(len(hourly_pairs) * 0.05)):
                raise SystemExit('too many hourly failures %d/%d' % (len(still_h), len(hourly_pairs)))

    def run_job(job, pre_url=None, daily_pre_url=None):
        game_id, country, rng = job
        try:
            r = serve.fetch_trend(game_id, rng, fresh=True, country=country, pre_url=pre_url,
                                 daily_pre_url=daily_pre_url, include_hourly=(country == 'cn' and rng == '3m'))
        except Exception as e:
            r = {'ok': False, 'error': str(e)[:200]}
        return game_id, country, rng, r

    def write_trend(game_id, country, rng, r):
        hourly_payload = r.pop('hourly', None)
        (trends_dir / ('%s_%s_%s.json' % (game_id, country, rng))).write_bytes(json_bytes(r))
        if country == 'cn' and rng == '3m' and hourly_payload is not None:
            write_hourly(game_id, country, hourly_payload)

    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = [ex.submit(run_job, j, job_urls.get(j), year_daily_urls.get(j)) for j in jobs]
        for fut in as_completed(futs):
            game_id, country, rng, r = fut.result()
            if r.get('ok'):
                write_trend(game_id, country, rng, r)
            else:
                job = (game_id, country, rng)
                failed.append(job)
                fail_errs[job] = str(r.get('error') or '')
    if failed:
        rate_limited = [j for j in failed if '账号异常' in fail_errs.get(j, '') or '半小时后重试' in fail_errs.get(j, '')]
        if rate_limited:
            print('rate limited on trends first pass, abort:', rate_limited[:5], flush=True)
            raise SystemExit('qimai rate limited')
        print('retrying failed trends:', failed, flush=True)
        try:
            retry_in = []
            retry_idx = {}
            retry_daily_idx = {}
            for j in failed:
                tp = serve.trend_request_params(j[0], j[2], j[1])
                retry_idx[j] = len(retry_in)
                retry_in.append({'path': '/app/rankMore', 'params': tp})
                if j[1] == 'cn' and j[2] == 'year':
                    dp = dict(tp)
                    dp['day'] = '1'
                    dp['rankEchartType'] = '1'
                    retry_daily_idx[j] = len(retry_in)
                    retry_in.append({'path': '/app/rankMore', 'params': dp})
            retry_signed = serve.sign(retry_in)
            retry_urls = {j: retry_signed[i] for j, i in retry_idx.items()}
            retry_daily = {j: retry_signed[i] for j, i in retry_daily_idx.items()}
        except Exception:
            retry_urls = {}
            retry_daily = {}
        still = []
        with ThreadPoolExecutor(max_workers=6) as ex:
            rfuts = [ex.submit(run_job, j, retry_urls.get(j), retry_daily.get(j)) for j in failed]
            for fut in as_completed(rfuts):
                game_id, country, rng, r = fut.result()
                if r.get('ok'):
                    write_trend(game_id, country, rng, r)
                else:
                    still.append((game_id, country, rng, r.get('error')))
        if still:
            print('still failed:', still[:10], flush=True)
            if len(still) > max(5, int(len(jobs) * 0.05)):
                raise SystemExit('too many trend failures %d/%d' % (len(still), len(jobs)))
        failed = still
    print('trends total=%d failed=%d in %.1fs' % (len(jobs), len(failed), time.time() - t1), flush=True)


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
        build_site(args.output)
    print('done ->', args.output, flush=True)


if __name__ == '__main__':
    main()
