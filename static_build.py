# -*- coding: utf-8 -*-
"""把当前服务端数据预先抓取成纯静态文件，供 GitHub Pages 免费托管。

用法：
    python static_build.py [输出目录]

生成：
    index.html（把 /api/data、/api/trend 改成静态文件路径）
    data.json（榜单快照）
    trends/<appid>_<range>.json（每款游戏 4 个时间范围的趋势）
"""
import json, os, re, shutil, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)


def main():
    out_dir = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.join(BASE, 'dist_static')
    os.makedirs(os.path.join(out_dir, 'trends'), exist_ok=True)

    import serve
    # 静态构建不需要维护按天小时级内存缓存，避免预抓取大量历史趋势时额外占内存
    serve.HOURLY_CACHE_ENABLED = False

    # 监视到快照变化触发全量构建时，强制刷新 appinfo，保证 data.json 的 snapshot 时间同步更新
    if os.environ.get('FORCE_META') == '1':
        serve.STORE.meta_ts = 0

    # 静态构建只使用已有更新缓存，不启动后台 TapTap 抓取线程
    serve.UPDATES.ensure_updates = lambda games=None: None

    games = json.load(open(os.path.join(BASE, 'games.json'), encoding='utf-8'))

    # 0) 版本历史缓存过期时同步刷新（供更新节点与更新时间使用）
    now = time.time()
    stale_versions = []
    for g in games:
        aid = g['id']
        c = serve.VERSION_CACHE.get(aid)
        if not c or now - c.get('ts', 0) > serve.VERSION_TTL:
            stale_versions.append(aid)
    if stale_versions:
        tv = time.time()
        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(serve.fetch_versions, stale_versions))
        print('versions refreshed=%d in %.1fs' % (len(stale_versions), time.time() - tv), flush=True)

    # 更新日期缓存过期或新增游戏缺缓存时同步刷新
    if (not serve.UPDATES._CACHE) or (now - serve.UPDATES._CACHE_TS > serve.UPDATES.TTL) or any(g['id'] not in serve.UPDATES._CACHE for g in games):
        tu = time.time()
        cache = serve.UPDATES.build_updates_cache(games)
        if cache.get('games'):
            tmp = serve.UPDATES.UPDATES_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(cache, f, ensure_ascii=False, separators=(',', ':'))
            os.replace(tmp, serve.UPDATES.UPDATES_FILE)
            serve.UPDATES._CACHE = cache['games']
            serve.UPDATES._CACHE_TS = float(cache.get('ts') or time.time())
            print('updates refreshed=%d in %.1fs' % (len(cache['games']), time.time() - tu), flush=True)

    # 1) 榜单数据
    t0 = time.time()
    data = serve.STORE.refresh()
    if not data or not data.get('ok'):
        raise SystemExit('rank data failed')
    ok_rank = data.get('ok_rank', 0) or 0
    need_rank = data.get('need_rank', 0) or 0
    if need_rank >= 20 and ok_rank < int(need_rank * 0.9):
        raise SystemExit('qimai rate limited: rank data incomplete ok_rank=%s need=%s' % (ok_rank, need_rank))
    with open(os.path.join(out_dir, 'data.json'), 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
    print('data.json games=%d ok_rank=%d in %.1fs' % (len(data['devices']['iphone']['games']), data.get('ok_rank', 0), time.time() - t0), flush=True)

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
        job_idx[job] = len(signed_inputs)
        signed_inputs.append({'path': '/app/rankMore', 'params': serve.trend_request_params(game_id, rng, country)})
        if country == 'cn' and rng == 'year':
            dp = dict(serve.trend_request_params(game_id, rng, country))
            dp['day'] = '1'
            dp['rankEchartType'] = '1'
            year_daily_idx[job] = len(signed_inputs)
            signed_inputs.append({'path': '/app/rankMore', 'params': dp})
    today_pairs = sorted(set((job[0], job[1]) for job in jobs))
    today_idx = {}
    for pair in today_pairs:
        params = serve.today_high_request_params(pair[0], pair[1])
        if params:
            today_idx[pair] = len(signed_inputs)
            signed_inputs.append({'path': '/app/rankMore', 'params': params})
    ts = time.time()
    signed_urls = serve.sign(signed_inputs) if signed_inputs else []
    job_urls = {job: signed_urls[i] for job, i in job_idx.items()}
    year_daily_urls = {job: signed_urls[i] for job, i in year_daily_idx.items()}
    today_urls = {pair: signed_urls[i] for pair, i in today_idx.items()}
    print('trends signed=%d today=%d year_daily=%d in %.1fs' % (len(jobs), len(today_urls), len(year_daily_urls), time.time() - ts), flush=True)

    # 预先抓取每款游戏每个地区的当日小时级曲线，算出真正的当日最高排名并写入内存缓存
    if today_urls:
        tt = time.time()
        with ThreadPoolExecutor(max_workers=12) as ex:
            futs = [ex.submit(serve.fetch_today_high, pair[0], pair[1], pre_url=url, fresh=True) for pair, url in today_urls.items()]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except Exception:
                    pass
        print('today high prewarmed=%d in %.1fs' % (len(today_urls), time.time() - tt), flush=True)

    def run_job(job, pre_url=None, daily_pre_url=None):
        game_id, country, rng = job
        try:
            r = serve.fetch_trend(game_id, rng, fresh=True, country=country, pre_url=pre_url, daily_pre_url=daily_pre_url)
        except Exception as e:
            r = {'ok': False, 'error': str(e)[:200]}
        return game_id, country, rng, r

    def write_trend(game_id, country, rng, r):
        with open(os.path.join(out_dir, 'trends', '%s_%s_%s.json' % (game_id, country, rng)), 'w', encoding='utf-8') as f:
            json.dump(r, f, ensure_ascii=False, separators=(',', ':'))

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
                retry_idx[j] = len(retry_in)
                retry_in.append({'path': '/app/rankMore', 'params': serve.trend_request_params(j[0], j[2], j[1])})
                if j[1] == 'cn' and j[2] == 'year':
                    dp = dict(serve.trend_request_params(j[0], j[2], j[1]))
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
        for job in failed:
            game_id, country, rng, r = run_job(job, retry_urls.get(job), retry_daily.get(job))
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

    # 3) 改写前端接口地址为静态相对路径
    html = open(os.path.join(BASE, 'index.html'), encoding='utf-8').read()
    html2 = html.replace(
        "fetch('/api/data' + (force ? '?fresh=1' : ''), {cache:'no-store'})",
        "fetch('data.json?ts=' + Date.now(), {cache:'no-store'})",
    )
    if "'/api/data'" in html2:
        print('WARN: api path replacement incomplete', flush=True)
    with open(os.path.join(out_dir, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(html2)
    open(os.path.join(out_dir, '.nojekyll'), 'w').write('')
    up_src = os.path.join(BASE, 'up')
    if os.path.isdir(up_src):
        shutil.copytree(up_src, os.path.join(out_dir, 'up'), dirs_exist_ok=True)
    print('done ->', out_dir, flush=True)


if __name__ == '__main__':
    main()