"""离线回归测试。所有外部请求及写入均隔离。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
from datetime import date, datetime, timedelta
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests
import archive_hourly
import daily_jobs
import rank_io
import refresh_once
import static_build
import updates_source as updates
import upload_snapshot

with patch.dict(os.environ, {'GACHARANK_OFFLINE': '1', 'PORT': ''}):
    import serve
    import cloud_refresh_loop as cloud
    import rank_list


GAME = '1467190251'
NOW = datetime(2026, 3, 1, 12, tzinfo=serve.TZ8)


def snapshot(stamp=None, rank=5):
    group = {'games': [{'name': '样例', 'id': GAME, 'appid': GAME, 'cols': ['游戏'], 'rank': [rank]}]}
    return {'ok': True, 'fetched_ts': stamp or time.time(), 'fetched_at': '2026-03-01 12:00:00',
            'devices': {'iphone': group}, 'countries': {'cn': group}, 'ok_rank': 1, 'need_rank': 1}


def complete_bundle(data):
    return bundle(data, [(name, {'ok':True, 'game_id':GAME, 'country':'cn',
                                 'range':name.split('_')[-1][:-5], 'series':[]})
                         for name in rank_io.expected_trends(data)])


def bundle(data, files=()):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as archive:
        for name, entry in [('data.json', data), *files]:
            raw = rank_io.json_bytes(entry)
            member = tarfile.TarInfo(name)
            member.size = len(raw)
            archive.addfile(member, io.BytesIO(raw))
    return buf.getvalue()


def ranks(*pairs):
    return {'code': 10000, 'data': {'table_header': {'36': '总榜'}, 'step': 3600,
            'table': [{'date': int(t.timestamp()*1000), '36': v} for t, v in pairs]}}


class Isolated(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.dict(os.environ, {'PORT': ''}))
        self.stack.enter_context(patch.multiple(
            serve, VERSION_CACHE_FILE=self.temp/'versions.json', DATA_CACHE_FILE=self.temp/'cache.json', STATIC_DIR=self.temp,
            META_CACHE_FILE=self.temp/'meta.json', LIVE_SNAPSHOT_FILE=self.temp/'snapshot.gz',
            LIVE_RANK_FILE=self.temp/'live_rank.json', LIVE_TREND_OVERRIDE_DIR=self.temp/'trend_overrides',
            LIVE_FILES={}, LIVE_META={}, _LIVE_API_CACHE={}, _STATIC_API_CACHE={},
            DAY_CACHE={}, TODAY_HIGH_CACHE={}, TREND_CACHE={}, PRE_TREND_CACHE={},
            HISTORY_LOCAL_DIR=self.temp/'history', HISTORY_DATA_BASE='https://history.invalid/',
            HISTORY_MANIFEST_CACHE={'ts':0, 'data':None}, HISTORY_FILE_CACHE={},
            OFFLINE=False, COOKIE='fixture', INGEST_KEY='fixture',
            sign=Mock(side_effect=AssertionError("不允许调用实际数据源"))))
        self.stack.enter_context(patch.object(
            requests.Session, 'request', side_effect=AssertionError("不允许外部请求")))


class DailyTests(Isolated):
    def test_daily_dispatch_once_and_delayed_cron(self):
        session = Mock()
        runs = []
        session.get.return_value.json.return_value = {'workflow_runs': runs}
        session.post.return_value.status_code = 204
        now = NOW.replace(hour=1, minute=10)
        self.assertEqual(daily_jobs.target(now, 'archive-hourly.yml'), now + timedelta(minutes=30))
        def check():
            return daily_jobs.ensure_run(session, 'a/b', 'pages.yml', now, now)
        self.assertEqual(check(),180)
        self.assertEqual(session.get.call_args.kwargs['params']['created'], '>=2026-02-28T17:10:00Z')
        runs.append({'conclusion':None,'status':'in_progress'})
        self.assertEqual(check(),180)
        runs[0].update(status='completed',conclusion='success')
        self.assertIsNone(check())
        session.post.assert_called_once()

    def test_retry_delay_and_cap(self):
        session = Mock()
        runs = [dict(conclusion='failure',status='completed',event='workflow_dispatch',
                     updated_at=NOW.isoformat())]
        session.get.return_value.json.return_value = {'workflow_runs':runs}
        args = (session,'a/b','pages.yml',NOW,NOW)
        self.assertEqual(daily_jobs.ensure_run(*args),300)
        runs.extend([runs[0]] * 2)
        self.assertIsNone(daily_jobs.ensure_run(*args))
        session.post.assert_not_called()

    def test_daily_archive_fallback_and_marker(self):
        with patch.object(daily_jobs, 'fresh_source', side_effect=[False,True]), patch.object(
                archive_hourly, 'run') as run:
            archive_hourly.run_daily(self.temp,NOW)
            archive_hourly.run_daily(self.temp,NOW)
        run.assert_called_once_with(daily_jobs.LIVE,self.temp,NOW.date(),workers=8,strict=True)

    def test_archive_waits_for_publish(self):
        with patch.object(daily_jobs, 'fresh_source', side_effect=[False,False,True]), patch.object(
                archive_hourly, 'run') as run, patch.object(time,'sleep') as sleep:
            archive_hourly.run_daily(self.temp, NOW, attempts=2)
        sleep.assert_called_once_with(20)
        self.assertEqual(run.call_args.args[0], daily_jobs.PAGES)

    def test_daily_rejects_stale_and_partial_data(self):
        with patch.object(requests,'get') as get:
            data = snapshot(NOW.timestamp())
            get.return_value.json.return_value = data
            data['full_ts'] = (NOW - timedelta(days=1)).timestamp()
            self.assertFalse(daily_jobs.fresh_source('mock',NOW))
            data['full_ts'] = NOW.timestamp()
            self.assertTrue(daily_jobs.fresh_source('mock',NOW))
        with patch.object(daily_jobs,'fresh_source',return_value=False), self.assertRaises(SystemExit):
            archive_hourly.run_daily(self.temp,NOW)
        self.assertFalse((self.temp/'.archived-through').exists())


class DataTests(Isolated):
    def test_regional_store_ids_used_for_daily_hourly_and_probes(self):
        stores = {
            '1143402987': {'jp':'1172809651', 'kr':'1286705196', 'tw':'1233055283', 'us':'1336342304'},
            '1522617722': {'tw':'1579631419', 'us':'1601586278'},
            '1611712418': {'tw':'6448025123', 'us':'1672933190'},
        }
        for gid, regions in stores.items():
            for country, appid in regions.items():
                with self.subTest(game=gid, country=country):
                    self.assertEqual(serve.trend_request_params(gid,'year',country)['appid'], appid)
                    self.assertEqual(serve.hourly_window_request_params(gid,country,6)['appid'], appid)
                    pairs = rank_list.pairs_from_maps({country:{'game':{appid:7}}})
                    self.assertEqual(pairs[country,appid], (None,7))

    def test_rank_normalization(self):
        raw = [None, True, -2, 0, 1.5, float('inf'), float('nan'), '#12', '²', '5', '8'*5000]
        self.assertEqual([serve._rank_val(v) for v in raw], [None]*7 + [12, None, 5, None])
        for response in [None, [], {'code': 10000, 'realTimeRank': 1},
                         {'code': 10000, 'realTimeRank': [['', {}], []]}]:
            self.assertEqual(serve.parse_rank(response), (None, None))
        j = {'code': 10000, 'realTimeRank': [['', '游戏', '总榜'], ['畅销', {'ranking': '#3'}]]}
        self.assertEqual(serve.parse_rank(j), (['游戏', '总榜'], [3, None]))

    def test_version_entry_requires_both_time_and_data(self):
        now = time.time()
        self.assertFalse(serve.version_is_current({'ts': now}, now))
        self.assertTrue(serve.version_is_current({'ts': now, 'data': []}, now))
        self.assertFalse(serve.version_is_current({'ts': 'bad', 'data': []}, now))

    def test_calendar(self):
        self.assertEqual(serve.parse_cn_date('2024年2月29日'), '2024-02-29')
        self.assertFalse(serve.parse_cn_date('2025年2月29日'))
        self.assertEqual(serve._month_bounds_for(date(2024, 2, 1), date(2024, 3, 1)),
                         (date(2024, 2, 1), date(2024, 2, 29)))
        previous = datetime(2025, 12, 31, 20, tzinfo=serve.TZ8)
        post = {'ct': int(previous.timestamp()*1000), 'title': '1月1日更新公告'}
        self.assertEqual(updates.parse_update_date(post), date(2026, 1, 1))
        self.assertIsNone(updates.parse_update_date(dict(post, ct='bad')))

    def test_uma_jp_new_year_banner(self):
        # https://umamusume.jp/steam-news/detail?id=3628
        gid = '1544031895'
        timelines = json.loads((rank_io.BASE / 'up_timeline.json').read_bytes())
        static_build.check_timelines(timelines,rank_io.BASE / 'up',date(2026,12,29))
        entry = next(row for row in timelines[gid]['jp'] if row[0]=='2026-12-28')
        self.assertEqual(entry[1:], ['维尔西纳 / 胜利变奏','uma_109002.png','uma_111702.png'])
        with patch.object(updates,'_UP_TIMELINES',timelines):
            for when, expected in [(27,'2026-11-30'), (28,'2026-12-28')]:
                with patch.object(updates,'now_bj',return_value=datetime(2026,12,when,14)):
                    self.assertEqual(updates.get_update(gid,'jp')['latest'],expected)
                    self.assertEqual(updates.get_update(gid,'cn')['latest'],'2026-12-23')

    def test_hololive_dreams_jp_pickup_dates(self):
        # https://spica.wiki/holodori/gachas (pickup only, not duplicate selection pools)
        # https://hololive-dreams.com/ (character thumbnails)
        gid = '6756641135'
        timelines = json.loads((rank_io.BASE / 'up_timeline.json').read_bytes())
        dates = ['2026-' + md for md in (
            '07-28 08-07 08-17 08-29 09-08 09-19 09-29 10-07 10-19 10-29 '
            '11-06 11-14 11-26 12-06 12-16 12-26').split()]
        with patch.object(updates, '_UP_TIMELINES', timelines), patch.object(
                updates, '_CACHE', {gid: {'dates':[{'date':'2026-12-25'}]}}):
            self.assertEqual([ds for ds in updates.get_update_dates(gid,'jp')
                              if ds <= dates[-1]], dates)
            self.assertEqual(updates.get_update_dates(gid,'cn'), ['2026-12-25'])
            for day, expected in [(25,'2026-12-16'), (26,'2026-12-26')]:
                with patch.object(updates,'now_bj',return_value=datetime(2026,12,day,14)):
                    self.assertEqual(updates.get_update(gid,'jp')['latest'],expected)

    def test_hololive_mahjong_jp_pickup_dates(self):
        # https://pamyun.com/holo-mahjong/gacha/
        # https://prtimes.com/main/html/rd/p/000001303.000030268.html
        # https://x.com/hololivemahjong/status/2137836475907740060
        gid = '6762111285'
        timelines = json.loads((rank_io.BASE / 'up_timeline.json').read_bytes())
        dates = ['2026-' + md for md in '11-25 12-01 12-08 12-13 12-15 12-22 12-29'.split()]
        with patch.object(updates, '_UP_TIMELINES', timelines), patch.object(
                updates, '_CACHE', {}), patch.object(updates,'now_bj',return_value=datetime(2026,12,30,12)):
            self.assertEqual([ds for ds in updates.get_update_dates(gid,'jp')
                              if ds <= '2026-12-30'], dates)
            self.assertEqual(updates.get_update(gid,'jp')['latest'],dates[-1])
            self.assertEqual(updates.get_update_dates(gid,'cn'), [])

    def test_timeline_validation(self):
        row = ['2026-12-28','A / B','a.png','b.png']
        (self.temp/'a.png').touch()
        with self.assertRaisesRegex(ValueError, 'b.png'):
            static_build.check_timelines({'1':[row]},self.temp,NOW.date())
        (self.temp/'b.png').touch()
        with self.assertRaisesRegex(ValueError, '日期'):
            static_build.check_timelines({'1':[row,row]},self.temp,NOW.date())

    def test_timeline_does_not_mark_future_as_latest(self):
        with patch.object(updates, '_UP_TIMELINES', {GAME: [['2099-01-01', '角色']]}):
            self.assertEqual(updates.get_update(GAME)['latest'], '')

    def test_failed_updates_keep_previous(self):
        old = {'latest': '2026-01-01', 'dates': []}
        with patch.object(updates, '_CACHE', {'123': old}), patch.object(updates, '_build_one', side_effect=OSError):
            result = updates.build_updates_cache([{'id': '123', 'name': '测试'}])
        self.assertEqual(result['games']['123'], old)

    def test_empty_rank_is_not_success(self):
        store = serve.Store()
        store.refresh = Mock(return_value=snapshot(rank=None))
        self.assertFalse(store.get()['ok'])
        self.assertIsNone(store.data)
        self.assertFalse(store.get(force=True)['ok'])
        store.refresh.assert_called_once()

    def test_failed_refresh_preserves_data_and_backs_off(self):
        original = snapshot(100)
        rank_io.atomic_write_json(serve.DATA_CACHE_FILE, original)
        store = serve.Store()
        store.refresh = Mock(return_value=dict(snapshot(), ok_rank=0))
        self.assertTrue(store.get(force=True)['stale'])
        self.assertEqual(store.get()['fetched_ts'], 100)
        self.assertEqual(json.loads(serve.DATA_CACHE_FILE.read_bytes()), original)
        store.refresh.assert_called_once()
        self.assertFalse(store.refreshing)

    def test_cached_snapshot_missing_time(self):
        rank_io.atomic_write_json(serve.DATA_CACHE_FILE, dict(snapshot(), fetched_ts='bad'))
        self.assertIsNone(serve.Store().data)

    def test_newest_valid_snapshot_wins_on_restart(self):
        rank_io.atomic_write_json(serve.DATA_CACHE_FILE, snapshot(100))
        rank_io.atomic_write_json(self.temp/'data.json', snapshot(200))
        self.assertEqual(serve.Store().data['fetched_ts'], 200)

    def test_retired_catalog_and_old_snapshots(self):
        active = {g['id'] for g in serve.GAMES}
        self.assertFalse(active & rank_io.RETIRED_IDS)
        self.assertTrue({'6443444750','1507863649','1514321617','6743102737','6753338465'} <= rank_io.RETIRED_IDS)
        old = snapshot(200)
        old['countries']['cn']['games'].append(dict(id='6443444750', appid='6443444750',
            name='白夜极光', cols=['游戏'], rank=[1]))
        old['countries']['jp'] = {'games':[dict(id='6443444750', appid='', name='白夜极光', cols=[], rank=[])]}
        old.update(total=2, need_rank=2, ok_rank=2)
        rank_io.atomic_write_json(serve.DATA_CACHE_FILE, old)
        with patch.object(serve.PUBLIC_SESSION, 'get', return_value=Mock(status_code=200, json=lambda:old)):
            fallback, _ = serve._live_snapshot_entry()
        for data in (serve.Store().data, fallback):
            self.assertEqual([g['id'] for g in data['devices']['iphone']['games']], [GAME])
            self.assertEqual(data['countries']['jp']['games'], [])
            self.assertEqual((data['total'], data['ok_rank'], data['need_rank']), (1,1,1))
            self.assertEqual(len(rank_io.expected_trends(data)), 5)
        self.assertEqual(json.loads(serve.DATA_CACHE_FILE.read_bytes()), old)
        with self.assertRaisesRegex(ValueError, '已移出'):
            serve._apply_live_bundle(bundle(old))

    def test_concurrent_cold_start(self):
        store = serve.Store()
        gate = threading.Event()
        def fetch():
            self.assertTrue(gate.wait(3))
            return snapshot()
        store.refresh = Mock(side_effect=fetch)
        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(store.get) for _ in range(10)]
            gate.set()
            results = [f.result(timeout=5) for f in futures]
        self.assertTrue(all(j['ok'] and not j['refreshing'] for j in results))
        store.refresh.assert_called_once()
        self.assertEqual(len({r['fetched_ts'] for r in results}), 1)

    def test_atomic_io_failure(self):
        path = self.temp / 'out.json'
        path.write_bytes(b'old')
        with patch.object(os, 'replace', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                rank_io.atomic_write_json(path, snapshot())
        self.assertEqual(path.read_bytes(), b'old')
        self.assertEqual(list(self.temp.glob('*.tmp')), [])

    def test_partial_refresh_does_not_copy_other_region(self):
        store = serve.Store()
        store.meta = {GAME: {}}
        store.meta_ts = time.time()
        store.data = snapshot(rank=9)
        def fetch(req, timeout=None):
            if req['params']['country'] == 'jp':
                return {'code':10000, 'realTimeRank':[['', '游戏'], ['畅销', {'ranking':7}]]}
            return {'code':-1}
        with patch.multiple(serve, GAMES=[{'id':GAME,'name':'样例'}], COUNTRIES=('cn', 'jp', 'us'),
                            sign=lambda items:items, http_get_json=fetch):
            result = store.refresh(update_dates=False)
        cn, jp, us = [result['countries'][c]['games'][0] for c in ('cn', 'jp', 'us')]
        self.assertEqual((cn['rank'],cn['rank_status']), ([9], 'cached'))
        self.assertEqual(jp['rank'], [7])
        self.assertEqual((us['rank'],us['rank_status']), ([], 'unavailable'))

    def test_request_error_no_sensitive_data(self):
        with patch.object(serve.SESSION, 'get', side_effect=requests.Timeout('private')):
            self.assertNotIn('private', str(serve.http_get_json('test')))

    def test_app_catalog_and_compact_data(self):
        apps = [g for g in serve.GAMES if g.get('kind') == 'app']
        self.assertEqual(len({g['id'] for g in apps}), 21)
        self.assertEqual([apps[0]['name'], apps[-1]['name']], ['抖音', '夸克'])
        self.assertNotIn('QQ', [g['name'] for g in apps])
        store = serve.Store()
        store.meta = {g['id']: {'version':'2026-12-22'} for g in apps}
        store.meta_ts = time.time()
        response = {'code':10000, 'realTimeRank':[['','应用','总榜(iOS10)'],
                    ['畅销',{'ranking':1},{'ranking':2}]]}
        with patch.multiple(serve, GAMES=apps, sign=lambda items:items), \
                patch.object(serve, 'http_get_json', return_value=response) as fetch:
            data = store.refresh(update_dates=False)
        self.assertEqual(fetch.call_count, 21)
        self.assertEqual(len(rank_io.expected_trends(data)), 105)
        self.assertTrue(all(not group['games'] for c,group in data['countries'].items() if c!='cn'))
        _, _, full, delta = serve._rank_packets(rank_io.json_bytes(data), 1)
        first = json.loads(full)['catalog']['cn'][0]
        self.assertEqual(first['kind'], 'app')
        self.assertEqual(first['update_date'], '2026-12-22')
        self.assertEqual(json.loads(delta)['ranks']['cn'][0][1], [1,2])
        self.assertEqual(rank_list.pairs_from_data(data)['cn',first['id']], (2,1))

    def test_slow_build_only_retries_failed_ranks(self):
        store = serve.Store()
        store.meta, store.meta_ts = {GAME: {}}, time.time()
        success = {'code': 10000, 'realTimeRank': [['', '游戏'], ['畅销', {'ranking': 7}]]}
        calls = []
        def fetch(req, timeout=None):
            country = req['params']['country']
            calls.append(country)
            if country == 'cn' or timeout:
                return success
            return {'code': -1} if country == 'jp' else {'code': 10000, 'realTimeRank': []}
        with patch.multiple(serve, GAMES=[{'id': GAME, 'name': '样例'}], COUNTRIES=('cn', 'jp', 'us'),
                            sign=lambda items: items, http_get_json=fetch), \
                patch.object(serve, 'time', wraps=time) as clock:
            clock.monotonic.side_effect = [0, 5, 10, 15, 20, 25]
            live = store.refresh(update_dates=False)
            self.assertEqual(live['ok_rank'], 1)
            self.assertCountEqual(calls, ['cn', 'jp', 'us'])
            calls.clear()
            built = store.refresh(update_dates=False, for_build=True)
        self.assertEqual(built['ok_rank'], 3)
        self.assertCountEqual(calls, ['cn', 'jp', 'us', 'jp', 'us'])

    def test_build_does_not_retry_rate_limited_requests(self):
        store = serve.Store()
        store.meta, store.meta_ts = {GAME: {}}, time.time()
        with patch.multiple(serve, GAMES=[{'id': GAME, 'name': '样例'}], COUNTRIES=('cn',),
                            sign=lambda items: items), \
                patch.object(serve, 'http_get_json', return_value={'code': 429}) as fetch:
            result = store.refresh(update_dates=False, for_build=True)
        fetch.assert_called_once()
        self.assertEqual(result['countries']['cn']['games'][0]['rank_status'], 'unavailable')


class TrendTests(Isolated):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(serve, 'now_bj', return_value=NOW))

    def test_hourly_update_dates_follow_beijing_window(self):
        dates = ['2026-02-27', '2026-02-28', '2026-03-01', '2026-03-01', '2026-03-02']
        by_ts = {bj_ms(2026, 2, 28, 23): {'36': 35}, bj_ms(2026, 3, 1, 0): {'36': 19}}
        with patch.object(serve.UPDATES, 'get_update_dates', return_value=dates) as read:
            payload = serve._build_hourly_payload_from_map(GAME, GAME, 'jp', [('36', '总榜')], by_ts, 3600)
        read.assert_called_once_with(GAME, 'jp')
        self.assertEqual(payload['update_dates'], ['2026-02-28', '2026-03-01'])
        selected = serve._hourly_slice(payload, '2026-03-01~2026-03-01')
        self.assertEqual(selected['update_dates'], ['2026-03-01'])
        self.assertEqual(len(selected['series'][0]['points']), 1)

    def test_beijing_buckets_and_hourly_cache(self):
        midnight = NOW.replace(hour=0)
        response = ranks((midnight-timedelta(minutes=1), 9), (midnight, 8), (NOW, 4))
        response['data']['table'] += [None, {'date': float('inf')}, {'date': 10**500}]
        with patch.object(serve, 'http_get_json', return_value=response) as http:
            a = serve.fetch_trend(GAME, pre_url='fixture')
            b = serve.fetch_trend(GAME, pre_url='fixture', include_hourly=True)
            c = serve.fetch_day_trend(GAME, '2026-03-01')
        self.assertEqual([p[1] for p in a['series'][0]['points']], [9, 4])
        self.assertEqual(len(b['hourly']['series'][0]['points']), 3)
        self.assertNotIn('hourly', a)
        self.assertTrue(c['cached'])
        self.assertEqual(len(c['series'][0]['points']), 2)
        self.assertEqual(http.call_count, 2)

    def test_year_with_daily_data_only(self):
        daily = ranks((NOW-timedelta(days=190), 10))
        with patch.object(serve, 'http_get_json', side_effect=[{'code': 20000}, daily]):
            result = serve.fetch_trend(GAME, 'year', pre_url='a', daily_pre_url='b')
        self.assertEqual(result['series'][0]['points'][0][1], 10)

    def test_international_high_for_missing_today(self):
        daily = ranks((NOW-timedelta(days=1), 45))
        with patch.object(serve, 'http_get_json', return_value=daily), patch.object(
                serve, 'fetch_today_high', return_value={'36': 21}):
            result = serve.fetch_trend(GAME, country='jp', pre_url='a')
        self.assertEqual([p[1] for p in result['series'][0]['points']], [45, 21])

    def test_date_validation_and_partial_cache(self):
        for day in ['2026-02-29', '2026-03-02', '2025-03-01', 'bad']:
            self.assertFalse(serve.fetch_day_trend(GAME, day)['ok'])
        serve.DAY_CACHE['fixture'] = {'ts': 100, 'data': {'_partial': 1}}
        self.assertIsNone(serve._get_day_cache('fixture', False, 101))

    def test_one_static_fetch_when_concurrent(self):
        def slow(*args, **kwargs):
            time.sleep(0.06)
            return Mock(status_code=200, json=lambda:snapshot())
        with patch.object(serve.PUBLIC_SESSION, 'get', side_effect=slow) as get:
            with ThreadPoolExecutor(max_workers=8) as pool:
                items = list(pool.map(lambda i:serve._live_snapshot_entry(), range(8)))
            get.assert_called_once()
        self.assertTrue(all(i[0]['source']=='static_fallback' for i in items))

    def test_hourly_fallback_cached_until_new_generation(self):
        fake = {'ok': True, 'game_id': GAME, 'country': 'cn', 'range': 'hourly', 'series': []}
        with patch.object(serve.PUBLIC_SESSION, 'get', return_value=Mock(status_code=404)) as get, \
                patch.object(serve, 'fetch_hourly_window_payload', return_value=fake) as fetch:
            self.assertEqual(serve.resolve_trend(GAME, 'hourly', 'cn')['source'], 'live_fallback')
            self.assertTrue(serve.resolve_trend(GAME, 'hourly', 'cn')['cached'])
            serve._apply_live_bundle(bundle(snapshot(), [('trends/'+GAME+'_cn_hourly.json',fake)]), persist=False)
            self.assertEqual(serve.resolve_trend(GAME, 'hourly', 'cn')['source'], 'snapshot')
        get.assert_called_once()
        fetch.assert_called_once()

    def test_inflight_exception_does_not_poison_cache(self):
        job = Mock(side_effect=[ValueError, 'ok'])
        @serve.share_inflight
        def get():
            return job()
        with self.assertRaises(ValueError):
            get()
        self.assertEqual(get(), 'ok')


class PublishingTests(Isolated):
    def test_pages_restore_requires_recent_complete_and_matching_bundle(self):
        stamp = time.time()
        current = dict(snapshot(stamp), full_ts=stamp)
        old = dict(snapshot(stamp-1800), full_ts=stamp-1800)
        with patch.multiple(serve, COUNTRIES=('cn',),GAMES=[{'id':GAME}]):
            for bad in (bundle(current),complete_bundle(old)):
                with self.assertRaises(ValueError):
                    serve._apply_live_bundle(bad,restore=True)
            with patch.object(serve,'appid_for',return_value='1'), self.assertRaises(ValueError):
                serve._apply_live_bundle(complete_bundle(current),restore=True)
            with patch.object(serve.PUBLIC_SESSION,'get') as get:
                response=get.return_value.__enter__.return_value
                response.status_code=200
                response.iter_content.return_value=[complete_bundle(current)]
                serve._restore_from_pages()
                serve._restore_from_pages()
                get.assert_called_once()
            self.assertTrue(serve.LIVE_META['restored_from_pages'])
            self.assertEqual(serve.LIVE_META['count'],6)
            serve._apply_live_bundle(complete_bundle(snapshot(stamp+1)))
            serve._apply_live_bundle(complete_bundle(current),restore=True)
            self.assertNotIn('restored_from_pages',serve.LIVE_META)
            self.assertEqual(serve.LIVE_META['fetched_ts'],stamp+1)

    def test_bundle_checks_and_order(self):
        serve._apply_live_bundle(bundle(snapshot(200)))
        saved = serve.LIVE_SNAPSHOT_FILE.read_bytes()
        for body in [bundle(snapshot(100)), bundle(snapshot(300, None)),
                     bundle(snapshot(300), [('data.json', snapshot())]),
                     bundle(snapshot(300), [('trends/123_cn_week.json', {'ok': True})])]:
            with self.assertRaises(ValueError):
                serve._apply_live_bundle(body)
        self.assertEqual(serve.LIVE_SNAPSHOT_FILE.read_bytes(), saved)
        self.assertEqual(serve._live_snapshot_entry()[0]['fetched_ts'], 200)
        with patch.object(serve, 'MAX_UNPACKED', 128), self.assertRaises(ValueError):
            serve._extract_live_bundle(saved)

    def test_reject_malformed_trend_points(self):
        name = 'trends/' + GAME + '_cn_week.json'
        data = {'ok':True, 'game_id':GAME, 'country':'cn', 'range':'week',
                'series':[{'id':'36', 'points':[[123, 'abc']]}]}
        with self.assertRaises(ValueError):
            serve._apply_live_bundle(bundle(snapshot(), [(name, data)]), persist=False)

    def test_failed_write_preserves_live(self):
        serve._apply_live_bundle(bundle(snapshot(100)), persist=False)
        with patch.object(serve, 'atomic_write_bytes', side_effect=OSError), self.assertRaises(OSError):
            serve._apply_live_bundle(bundle(snapshot(200)))
        self.assertEqual(serve.LIVE_META['fetched_ts'], 100)

    def test_failed_build_preserves_output(self):
        target = self.temp/'dist'
        target.mkdir()
        (target/'data.json').write_bytes(b'old')
        def fail(module, folder):
            (folder/'data.json').write_bytes(b'partial')
            raise SystemExit('failed')
        with patch.object(static_build, 'build_data', side_effect=fail), self.assertRaises(SystemExit):
            static_build.build_site(target)
        self.assertEqual((target/'data.json').read_bytes(), b'old')
        self.assertEqual(list(self.temp.glob('.rank-build-*')), [])
        self.assertTrue(serve.HOURLY_CACHE_ENABLED)

    def test_build_and_upload_round_trip(self):
        target = self.temp/'dist'
        game = {'name':'测试', 'id': GAME}
        response = ranks((serve.now_bj(), 1))
        with patch.multiple(serve, GAMES=[game], COUNTRIES=('cn', 'jp'),
                            VERSION_CACHE={GAME:{'ts':time.time()}},
                            sign=lambda items:['mock']*len(items),
                            http_get_json=lambda *a,**k:response), \
                patch.object(serve.STORE, 'refresh', return_value=snapshot()) as refresh, \
                patch.object(updates, 'updates_due', return_value=False), \
                patch.dict(os.environ, {'GITHUB_ACTIONS':'false'}):
            static_build.build_site(target)
        refresh.assert_called_once_with(update_dates=False, for_build=True)
        self.assertEqual(len(list((target/'trends').glob('*.json'))), 10)
        self.assertIn('const STATIC_SITE = true;', (target/'index.html').read_text(encoding='utf-8'))
        body = upload_snapshot.make_bundle(target)
        info = serve._apply_live_bundle(body)
        self.assertEqual(info['count'], 6)  # 快照只收录国服，旧的其他地区文件不能混入。
        self.assertEqual(serve.resolve_trend(GAME, 'hourly', 'cn')['series'][0]['points'][0][1], 1)

    def test_upload_rejects_invalid_success_and_no_redirects(self):
        with patch.object(upload_snapshot, 'load_cookie', return_value='test'), \
                patch.object(upload_snapshot, 'make_bundle', return_value=complete_bundle(snapshot())), \
                patch.object(requests, 'post', return_value=Mock(status_code=200, json=lambda:{'ok':False})) as post:
            with self.assertRaises(RuntimeError):
                upload_snapshot.upload('unused', retries=0)
        self.assertFalse(post.call_args.kwargs['allow_redirects'])

    def test_scheduler_timeout_never_uploads(self):
        with patch.object(refresh_once, 'DIST_DIR', self.temp), \
                patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('mock', 2)), \
                patch.object(upload_snapshot, 'upload') as send:
            log = Mock()
            self.assertEqual(refresh_once.run_cycle(log_event=log, timeout=2), 1)
            send.assert_not_called()
            log.assert_called_once_with('BUILD_TIMEOUT after 2s')

    def test_probe_and_snapshot_agree(self):
        maps = {'cn': {'total': {}, 'game': {GAME: 5}}}
        with patch.multiple(serve, GAMES=[{'id': GAME}], COUNTRIES=('cn',)), \
                patch.object(rank_list, 'fetch_rank_maps', return_value=(maps, '')):
            sig, got_maps, err = cloud.probe_rank_signature()
        self.assertFalse(err)
        self.assertEqual(got_maps, maps)
        self.assertEqual(sig, cloud.data_rank_sig(snapshot()))


def bj_ms(y, m, d, h=0, minute=0):
    return int(datetime(y, m, d, h, minute, tzinfo=serve.TZ8).timestamp() * 1000)


def archive_doc(gid, country, month, series):
    return {'ok': True, 'game_id': gid, 'country': country, 'range': 'hourly',
            'month': month, 'step': 3600, 'updated_ts': 1, 'series': series}


class IncrementTests(Isolated):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.multiple(serve, GAMES=[{'id': GAME}], COUNTRIES=('cn',)))
        self.stack.enter_context(patch.multiple(rank_list, PAGE_SIZE=2, MAX_PAGES=2))
        self.pages = {}
        for genre, field in [('36', 'rank_a'), ('6014', 'rank_b')]:
            for page in (1, 2):
                rows = [{'app_id': str(i + int(genre)), field: {'ranking': i}}
                        for i in (page * 2 - 1, page * 2)]
                self.pages['cn', genre, page] = {'code':10000, 'maxPage':2, 'rankInfo':rows}
        self.pages['cn', '36', 1]['rankInfo'][0]['rank_b'] = {'ranking': 1, 'genre':'应用'}
        self.pages['cn', '6014', 1]['rankInfo'][1]['app_id'] = GAME
        self.fetch = self.stack.enter_context(patch.object(rank_list, '_fetch_pages',
            side_effect=lambda keys, *_: ({k:self.pages[k] for k in keys}, '')))

    def test_game_rank_uses_only_game_list_and_clears_status(self):
        maps, err = rank_list.fetch_rank_maps()
        self.assertFalse(err)
        self.assertNotIn('37', maps['cn']['game'])
        old = snapshot(90, rank=2)
        old['countries']['cn']['games'][0]['rank_status'] = 'cached'
        new = rank_list.apply_rank_maps(old, maps, now_ts=100)
        self.assertNotEqual(rank_list.data_rank_sig(old), rank_list.data_rank_sig(new))
        self.assertEqual(rank_list.pairs_from_maps(maps), rank_list.pairs_from_data(new))
        self.assertEqual(new['need_rank'], 1)
        self.assertNotIn('rank_status', new['devices']['iphone']['games'][0])
        self.assertEqual(old['countries']['cn']['games'][0]['rank_status'], 'cached')
        del maps['cn']['total']['37']
        with self.assertRaises(ValueError):
            rank_list.apply_rank_maps(old, maps)

    def test_bad_pages_are_not_off_list(self):
        page = self.pages['cn', '6014', 2]
        a, b = page['rankInfo']
        for rows in ([], [a], [b,a], [a,dict(b, app_id=GAME)], [a,dict(b,rank_b='9'*5000)]):
            page['rankInfo'] = rows
            self.assertIsNone(rank_list.fetch_rank_maps()[0])
        self.pages['cn', '36', 1]['code'] = 429
        self.fetch.reset_mock()
        self.assertEqual(rank_list.fetch_rank_maps(), (None, 'rate limited'))
        self.assertEqual(self.fetch.call_count, 1)

    def test_untracked_app_in_game_page_only_counts_towards_coverage(self):
        rows = self.pages['cn','6014',1]['rankInfo']
        rows[0] = dict(app_id='888', index=1, genre_sub_id='6012',
                       rank_b={'genre':'应用', 'ranking':4})
        with patch.object(cloud, 'log') as logger:
            sig, maps, err = cloud.probe_rank_signature()
        self.assertFalse(err)
        logger.assert_called_once()
        self.assertNotIn('888', maps['cn']['game'])
        self.assertEqual(maps['cn']['game_excluded'], {'888':1})
        new = rank_list.apply_rank_maps(snapshot(), maps)
        self.assertEqual(rank_list.pairs_from_data(new), {('cn', GAME):(None,2)})
        self.assertEqual(rank_list.data_rank_sig(new), sig)
        del maps['cn']['game_excluded']['888']
        with self.assertRaises(ValueError):
            rank_list.apply_rank_maps(snapshot(), maps)

    def test_mixed_page_keeps_strict_validation(self):
        rows = self.pages['cn','6014',1]['rankInfo']
        app = dict(app_id='888', index='1', genre_sub_id='6012',
                   rank_b={'genre':'应用', 'ranking':4})
        for changes in [dict(index=2), dict(index=None), dict(genre_sub_id='7001'),
                        dict(rank_b={'genre':'应用','ranking':None}),
                        dict(app_id=self.pages['cn','6014',2]['rankInfo'][0]['app_id'])]:
            rows[0] = dict(app, **changes)
            self.assertIsNone(rank_list.fetch_rank_maps()[0])
        rows[0] = app
        serve.GAMES.append({'id':'888'})
        self.assertIsNone(rank_list.fetch_rank_maps()[0])

    def test_apps_reuse_existing_total_pages_and_keep_category_separate(self):
        app = {'id':'37','kind':'app','name':'应用样例'}
        serve.GAMES.append(app)
        old = snapshot(90)
        old['countries']['cn']['games'].append(dict(app, appid='37', cols=['应用','总榜'], rank=[2,4]))
        maps, err = rank_list.fetch_rank_maps()
        self.assertFalse(err)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(maps['cn']['app'], {'37':1})
        new = rank_list.apply_rank_maps(old, maps, now_ts=100)
        self.assertEqual(new['countries']['cn']['games'][1]['rank'], [1,1])
        self.assertEqual(rank_list.pairs_from_maps(maps), rank_list.pairs_from_data(new))
        self.assertEqual(serve._rank_state_by_country_id(new)['cn','37'], ('37',{'36':1,'5000':1}))
        self.pages['cn','36',1]['rankInfo'][0]['rank_b']['genre'] = '游戏'
        changed, _ = rank_list.fetch_rank_maps()
        updated = rank_list.apply_rank_maps(new, changed, now_ts=120)
        self.assertEqual(updated['countries']['cn']['games'][1]['rank'], [None,1])
        self.assertNotEqual(rank_list.data_rank_sig(new), rank_list.data_rank_sig(updated))

    def test_app_increment_reuses_total_and_both_categories_across_hours(self):
        app = {'id':'37', 'kind':'app', 'name':'应用样例'}
        serve.GAMES.append(app)
        item = self.pages['cn','36',1]['rankInfo'][0]
        item.update(genre_sub_id='6002', rank_c={'genre':'工具', 'ranking':1})
        before = NOW - timedelta(hours=1)
        old = snapshot(before.timestamp())
        old['countries']['cn']['games'].append(dict(app, appid='37',
            cols=['应用','工具','总榜'], rank=[3,2,4]))
        key = 'trends/37_cn_hourly.json'
        raw = dict(ok=True, game_id='37', country='cn', range='hourly',
                   series=[{'id':sid, 'points':[[int(before.timestamp()*1000), rank]]}
                           for sid, rank in [('36',4), ('5000',3), ('6002',2)]])
        serve._apply_live_bundle(bundle(old, [(key, raw)]))
        maps, err = rank_list.fetch_rank_maps()
        self.assertFalse(err)
        new = rank_list.apply_rank_maps(old, maps, now_ts=NOW.timestamp())
        self.assertEqual(new['countries']['cn']['games'][1]['rank'], [1,1,1])
        serve._apply_live_rank_data(new)
        self.assertEqual({s['id']: s['points'][-1] for s in json.loads(serve.LIVE_FILES[key])['series']},
                         {k:[int(NOW.timestamp()*1000),1] for k in ('36','5000','6002')})
        serve._repair_hourly(NOW + timedelta(minutes=7), {})
        serve.sign.assert_not_called()
        self.assertEqual(serve.LIVE_META['hourly_requested'], 0)
        # 下次整榜没有细分类时，不能复制上轮的名次；只为真实缺口发一次补抓。
        del item['rank_c']
        later = NOW + timedelta(hours=1)
        maps, _ = rank_list.fetch_rank_maps()
        missing = rank_list.apply_rank_maps(new, maps, now_ts=later.timestamp())
        self.assertNotIn('app_genre', missing['countries']['cn']['games'][1])
        self.assertEqual(missing['countries']['cn']['games'][1]['rank'], [1,None,1])
        serve._apply_live_rank_data(missing)
        fresh = dict(raw, fetched_at='2026-03-01 13:07:00', end='2026-03-01',
                     series=[{'id':'6002','points':[[int(later.timestamp()*1000),2]]}])
        with patch.object(serve,'sign',return_value=['url']), patch.object(
                serve,'fetch_hourly_window_payload',return_value=fresh) as fetch:
            serve._repair_hourly(later + timedelta(minutes=7), {})
            serve._repair_hourly(later + timedelta(minutes=12), {})
            fetch.assert_called_once()
        self.assertEqual(json.loads(serve.LIVE_FILES[key])['series'][2]['points'][-1][1], 2)

    def test_app_bad_genre_and_missing_total_do_not_fabricate_ranks(self):
        app = dict(id='37', appid='37', kind='app', cols=['应用','工具','总榜'], rank=[1,1,1])
        old = snapshot()
        old['countries']['cn']['games'].append(app)
        item = self.pages['cn','36',1]['rankInfo'][0]
        for sid, name, val in [('6014','工具',1),('6002','音乐',1),('6002','工具',2),
                               (None,'工具',1),('36','工具',1)]:
            item.update(genre_sub_id=sid, rank_c={'genre':name, 'ranking':val})
            maps, _ = rank_list.fetch_rank_maps()
            updated = rank_list.apply_rank_maps(old, maps)
            self.assertEqual(rank_list.trend_ranks(updated['countries']['cn']['games'][1]),
                             {'36':1,'5000':1})
        item['app_id'] = '99999'
        maps, _ = rank_list.fetch_rank_maps()
        updated = rank_list.apply_rank_maps(old, maps)
        self.assertEqual(rank_list.trend_ranks(updated['countries']['cn']['games'][1]), {'36':None})

    def test_increment_uses_observation_time_and_configured_host(self):
        maps, _ = rank_list.fetch_rank_maps()
        with patch.dict(os.environ, {'RENDER_BASE_URL':'https://fixture.invalid/'}), patch.object(
                requests, 'get') as get, patch.object(requests, 'post') as post:
            get.return_value.json.return_value = snapshot(120)
            with self.assertRaises(rank_list.StaleProbe):
                rank_list.refresh_render_data(maps, observed_at=100)
            post.assert_not_called()
            post.return_value.status_code = 200
            post.return_value.json.return_value = {'ok': True, 'files': 1}
            with self.assertRaisesRegex(RuntimeError, '趋势不完整'):
                rank_list.refresh_render_data(maps, observed_at=130)
            post.return_value.json.return_value = {'ok': True, 'files': 6}
            new, _ = rank_list.refresh_render_data(maps, observed_at=130)
            self.assertEqual(new['fetched_ts'], 130)
            self.assertEqual(post.call_args.args[0], 'https://fixture.invalid/api/ingest-data')
            self.assertFalse(post.call_args.kwargs['allow_redirects'])

    def test_reject_partial_increment(self):
        serve._apply_live_bundle(bundle(snapshot(100)))
        data = snapshot(200)
        data['countries']['cn']['games'][0]['appid'] = '123'
        with self.assertRaises(ValueError):
            serve._apply_live_rank_data(data)
        self.assertEqual(serve.LIVE_META['fetched_ts'], 100)

    def test_new_series_same_hour_and_new_day(self):
        first = bj_ms(2026, 2, 28, 23, 50) // 1000
        files = [('trends/' + GAME + '_cn_' + rng + '.json', {
            'ok':True, 'game_id':GAME, 'country':'cn', 'range':rng, 'series':[], 'empty_reason':'空'})
            for rng in ['hourly', 'week']]
        serve._apply_live_bundle(bundle(snapshot(first), files))
        for minute, rank in [(1,5), (5,2), (20,7)]:
            stamp = bj_ms(2026, 3, 1, 0, minute) // 1000
            serve._apply_live_rank_data(snapshot(stamp, rank))
        hourly, week = [json.loads(serve.LIVE_FILES[k]) for k, _ in files]
        self.assertEqual(hourly['series'][0]['points'], [[stamp * 1000, 7]])
        self.assertEqual(week['series'][0]['points'], [[bj_ms(2026, 3, 1), 2]])
        self.assertEqual((week['sdate'], week['edate']), ('2026-02-23', '2026-03-01'))
        self.assertEqual(hourly['empty_reason'], '')

    def test_increment_restart_and_failed_save(self):
        stamp = NOW.timestamp()
        name = 'trends/' + GAME + '_cn_week.json'
        raw = {'ok':True, 'game_id':GAME, 'country':'cn', 'range':'week', 'series':[]}
        serve._apply_live_bundle(bundle(snapshot(stamp), [(name, raw)]))
        serve._apply_live_rank_data(snapshot(stamp + 30, 4))
        with patch.object(serve, 'atomic_write_bytes', side_effect=OSError), self.assertRaises(OSError):
            serve._apply_live_rank_data(snapshot(stamp + 60, 2))
        self.assertEqual(serve.LIVE_META['fetched_ts'], stamp + 30)
        saved, data = serve._extract_live_bundle(serve.LIVE_SNAPSHOT_FILE.read_bytes())
        self.assertEqual(data['fetched_ts'], stamp + 30)
        self.assertEqual(saved, serve.LIVE_FILES)
        self.assertEqual(json.loads(saved[name])['series'][0]['points'][-1][1], 4)

    def simulate_cloud(self, minutes, results, *, latency=0, online=None, stale=False):
        clock = [0]
        starts, uploads = [], []
        def advance(seconds):
            clock[0] += seconds

        def probe():
            starts.append(clock[0])
            advance(latency)
            sig = next(results)
            return (sig, {'sample':sig}, '') if sig else ('', None, 'rate limited')

        def publish(maps, **kwargs):
            uploads.append((clock[0], maps['sample']))
            if stale:
                raise rank_list.StaleProbe
            return snapshot(), {}

        with patch.dict(os.environ, {'MAX_LOOP_MINUTES':str(minutes)}, clear=True), patch.multiple(
                cloud, fetch_status=lambda:dict(rank_sig=online() if online else 'old'),
                recovery_reason=lambda now,meta:'', fetch_current_signature=Mock(side_effect=AssertionError('重复下载榜单')),
                probe_rank_signature=probe,
                log=Mock(), now_bj=lambda:NOW + timedelta(seconds=clock[0])), patch.multiple(
                cloud.time, monotonic=lambda:clock[0], sleep=advance), patch.object(
                rank_list, 'refresh_render_data', side_effect=publish), patch.object(
                cloud, 'run_cycle') as build, patch.object(refresh_once, 'LOG_PATH', self.temp/'unused'):
            cloud.main()
        build.assert_not_called()
        return starts, uploads

    def test_recovery_conditions(self):
        now = NOW.replace(hour=1, minute=19)
        status = dict(ok=True, count=6, expected_count=6, complete=True,
                      fetched_ts=now.timestamp(), full_ts=(NOW - timedelta(days=1)).timestamp())
        with patch.object(cloud.HTTP, 'get', return_value=Mock(json=lambda:status)):
            self.assertEqual(cloud.recovery_reason(now), '')
            self.assertIn('daily', cloud.recovery_reason(now + timedelta(minutes=1)))
            status.update(full_ts=now.timestamp())
            self.assertIn('hourly', cloud.recovery_reason(now + timedelta(hours=2)))
            status.update(count=5)
            self.assertIn('missing', cloud.recovery_reason(now))
            status.update(count=6, complete=False)
            self.assertIn('incomplete', cloud.recovery_reason(now))

    def test_targeted_hourly_repair(self):
        now = NOW + timedelta(minutes=7)
        stamp = int(NOW.timestamp()*1000)
        key = 'trends/' + GAME + '_cn_hourly.json'
        serve._apply_live_bundle(complete_bundle(snapshot(now.timestamp())))
        obj = json.loads(serve.LIVE_FILES[key])
        obj['series'] = [{'id':'6014','points':[[stamp-7200000,9],[stamp-3600000,7]]}]
        serve.LIVE_FILES[key] = rank_io.json_bytes(obj)
        original = serve.LIVE_FILES['data.json']
        fresh = dict(obj, fetched_at='2026-03-01 12:07:00', end='2026-03-01',
                     series=[{'id':'6014','points':[[stamp-3600000,1],[stamp,5]]}])
        with patch.object(serve,'sign',return_value=['url']), patch.object(
                serve,'fetch_hourly_window_payload',return_value=fresh) as fetch:
            serve._repair_hourly(now,{})
            serve._repair_hourly(now,{})
            fetch.assert_called_once()
        self.assertEqual(json.loads(serve.LIVE_FILES[key])['series'][0]['points'][-2:],
                         [[stamp-3600000,7],[stamp,5]])
        self.assertEqual(original,serve.LIVE_FILES['data.json'])
        self.assertEqual(serve._extract_live_bundle(serve.LIVE_SNAPSHOT_FILE.read_bytes())[0],serve.LIVE_FILES)

    def test_empty_history_skipped_but_new_hour_fetches_late_point(self):
        now = NOW + timedelta(minutes=7)
        t = int(NOW.timestamp()*1000)
        key = 'trends/' + GAME + '_cn_hourly.json'
        serve._apply_live_bundle(complete_bundle(snapshot(now.timestamp())))
        obj = json.loads(serve.LIVE_FILES[key])
        obj['series'] = [{'id':'6014','points':[[t-7200000,9],[t,7]]}]
        serve.LIVE_FILES[key] = rank_io.json_bytes(obj)
        fresh = dict(obj, fetched_at='2026-03-01 13:07:00', end='2026-03-01',
                     series=[{'id':'6014','points':[[t-3600000,8],[t+3600000,5]]}])
        cache = {}
        with patch.object(serve,'sign',return_value=['url']), patch.object(
                serve,'fetch_hourly_window_payload',side_effect=[{'ok':False},obj,fresh]) as fetch:
            for minutes in (0,5,10,25,45):
                serve._repair_hourly(now + timedelta(minutes=minutes),cache)
            self.assertEqual(fetch.call_count,2)
            self.assertEqual(serve.LIVE_META['hourly_requested'],0)
            serve._repair_hourly(now + timedelta(hours=1),cache)
            self.assertEqual(fetch.call_count,3)
            self.assertEqual(len(json.loads(serve.LIVE_FILES[key])['series'][0]['points']),4)

    def test_no_rank_change_with_successful_hourly_checks(self):
        stamp = NOW.timestamp()
        serve._apply_live_bundle(complete_bundle(snapshot(stamp)))
        serve.LIVE_META['hourly_ok_ts'] = stamp + 10800
        with patch.object(cloud.HTTP, 'get', return_value=Mock(json=lambda:dict(
                serve.LIVE_META, ok=True, complete=True, full_ts=stamp))):
            self.assertEqual(cloud.recovery_reason(NOW + timedelta(hours=3)), '')
            self.assertIn('hourly',cloud.recovery_reason(NOW + timedelta(hours=5)))
        serve._apply_live_rank_data(snapshot(stamp+10900))
        self.assertFalse(json.loads(serve.LIVE_FILES['data.json']).get('hourly_gap'))

    def test_current_hour_backoff_and_new_hour(self):
        now = NOW + timedelta(minutes=6)
        key = 'trends/' + GAME + '_cn_hourly.json'
        serve._apply_live_bundle(complete_bundle(snapshot(now.timestamp())))
        empty = json.loads(serve.LIVE_FILES[key])
        cache = {}
        with patch.object(serve, 'sign', return_value=['url']), patch.object(
                serve, 'fetch_hourly_window_payload', return_value=empty) as fetch:
            for minute in range(0, 55, 5):
                serve._repair_hourly(now + timedelta(minutes=minute), cache)
                self.assertEqual(serve.LIVE_META['hourly_unresolved'], 1)
                self.assertEqual(serve.LIVE_META['hourly_requested'], int(minute in (0, 5, 15, 35)))
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(serve.LIVE_META['hourly_deferred'], 1)
            self.assertEqual(cache[key].after, now.timestamp() + 65 * 60)
            serve._repair_hourly(now + timedelta(minutes=60), cache)
            self.assertEqual(fetch.call_count, 5)
            self.assertEqual(cache[key].attempt, 1)

    def test_category_only_repair(self):
        now = NOW + timedelta(minutes=6)
        t = int(NOW.timestamp()*1000)
        key = 'trends/' + GAME + '_cn_hourly.json'
        serve._apply_live_bundle(complete_bundle(snapshot(now.timestamp())))
        obj = json.loads(serve.LIVE_FILES[key])
        obj['series'] = [{'id':'6014','points':[[t,5]]},
                         {'id':'7014','points':[[t-3600000,90]]}]
        serve.LIVE_FILES[key] = rank_io.json_bytes(obj)
        fresh = dict(obj, fetched_at='2026-03-01 12:06:00', end='2026-03-01',
                     series=[{'id':'7014','points':[[t,89]]}])
        cache = {}
        with patch.object(serve,'sign',return_value=['url']), patch.object(
                serve,'fetch_hourly_window_payload',return_value=fresh) as fetch:
            serve._repair_hourly(now,cache)
            serve._repair_hourly(now,cache)
            fetch.assert_called_once()
        self.assertEqual(json.loads(serve.LIVE_FILES[key])['series'][1]['points'][-1],[t,89])
        self.assertFalse(cache)

    def test_limit_does_not_advance_health(self):
        now = NOW + timedelta(minutes=7)
        serve._apply_live_bundle(complete_bundle(snapshot(now.timestamp())))
        with patch.object(serve,'sign',return_value=['url']), patch.object(
                serve,'fetch_hourly_window_payload',return_value={'ok':False,'error':'rate limited'}):
            self.assertTrue(serve._repair_hourly(now,{}))
        self.assertNotIn('hourly_verified_ts',serve.LIVE_META)
        self.assertEqual(serve.LIVE_META['hourly_unresolved'],1)

    def test_internal_hourly_gap(self):
        obj = {'series':[{'id':'36','points':[[3600000,1],[10800000,4]]}]}
        self.assertEqual(serve._missing_hours(obj,{'36':4,'6014':None},3),{2})
        self.assertEqual(serve._missing_hours({'series':[]},{'36':None,'6014':None},3),set())

    def test_gap_survives_increment_until_rebuild(self):
        stamp = NOW.timestamp()
        serve._apply_live_bundle(complete_bundle(snapshot(stamp)))
        for delta in (7200, 7500):
            serve._apply_live_rank_data(snapshot(stamp + delta))
            self.assertTrue(json.loads(serve.LIVE_FILES['data.json'])['hourly_gap'])
        serve._apply_live_bundle(complete_bundle(snapshot(stamp + 7600)))
        self.assertNotIn('hourly_gap', json.loads(serve.LIVE_FILES['data.json']))

    def test_push_waits_for_concurrent_pages_upload(self):
        clock = [0]
        def advance(seconds):
            clock[0] += seconds
        with patch.dict(os.environ, {'MAX_LOOP_MINUTES':'4','GITHUB_EVENT_NAME':'push'}, clear=True), patch.multiple(
                cloud, fetch_status=lambda:{}, recovery_reason=lambda now,meta:'missing' if clock[0]<45 else '',
                fetch_current_signature=lambda:'same',probe_rank_signature=lambda:('same', {}, ''),
                log=Mock()), patch.multiple(cloud.time, monotonic=lambda:clock[0], sleep=advance), patch.object(
                cloud,'run_cycle') as build, patch.object(refresh_once,'LOG_PATH', self.temp/'unused'):
            cloud.main()
        build.assert_not_called()

    def test_repair_unchanged_with_cooldown(self):
        clock = [0]
        def advance(seconds):
            clock[0] += seconds
        with patch.dict(os.environ, {'MAX_LOOP_MINUTES':'31'}, clear=True), patch.multiple(
                cloud, fetch_status=lambda:{}, recovery_reason=lambda now,meta:'missing', fetch_current_signature=lambda:'same',
                probe_rank_signature=lambda:('same', {}, ''), log=Mock(),
                read_local_snapshot_sig=lambda:'same', last_refresh_log=lambda:''), patch.multiple(
                cloud.time, monotonic=lambda:clock[0], sleep=advance), patch.object(
                cloud, 'run_cycle', side_effect=[False, True]) as build, patch.object(
                refresh_once, 'LOG_PATH', self.temp/'unused'):
            cloud.main()
        self.assertEqual(build.call_count, 2)

    def test_cloud_24_hours_no_drift(self):
        starts, uploads = self.simulate_cloud(1440, iter(['old'] * 288), latency=7)
        self.assertEqual(starts, list(range(0, 86400, 300)))
        self.assertEqual(uploads, [])

    def test_confirmation_keeps_regular_cadence(self):
        starts, uploads = self.simulate_cloud(11, iter(['a', 'a', 'old', 'old']))
        self.assertEqual(starts, [0, 120, 300, 600])
        self.assertEqual(uploads, [(120, 'a')])

    def test_new_change_needs_full_two_minutes(self):
        starts, uploads = self.simulate_cloud(7, iter(['a', 'b', 'c', 'c', 'c']))
        self.assertEqual(starts, [0, 120, 240, 300, 360])
        self.assertEqual(uploads, [(360, 'c')])

    def test_rate_limit_clears_pending_and_skips_missed_probes(self):
        starts, uploads = self.simulate_cloud(95, iter(['a', '', '', 'a', 'a']))
        self.assertEqual(starts, [0, 120, 1920, 5520, 5640])
        self.assertEqual(uploads, [(5640, 'a')])

    def test_cloud_recovers_if_render_reverts(self):
        online = Mock(side_effect=['same', 'old', 'old'])
        starts, uploads = self.simulate_cloud(8, iter(['same'] * 3), online=online, stale=True)
        self.assertEqual(starts, [0, 300, 420])
        self.assertEqual(uploads, [(420, 'same')])


class ArchiveTests(Isolated):
    def test_missing_source_or_corrupt_archive_cannot_erase_index(self):
        src = self.temp/'src'
        src.mkdir()
        (src/'data.json').write_bytes(rank_io.json_bytes(snapshot()))
        out = self.temp/'arc'
        archive_hourly.build_manifest(out)
        index = out/'index.json'
        before = index.read_bytes()
        with self.assertRaises(SystemExit):
            archive_hourly.run(str(src), out, date(2026,3,1))
        (out/(GAME + '_cn_2026-01.json')).write_text('{bad', 'utf-8')
        with self.assertRaises(ValueError):
            archive_hourly.build_manifest(out)
        self.assertEqual(index.read_bytes(), before)

    def test_archive_month_filter_merge_and_manifest(self):
        out = self.temp / 'arc'
        ts1 = bj_ms(2026, 1, 31, 23)
        ts2 = bj_ms(2026, 2, 1, 0)
        ts3 = bj_ms(2026, 2, 28, 10)
        ts_today = bj_ms(2026, 3, 1, 0)
        payload = {'ok': True, 'game_id': GAME, 'country': 'cn', 'range': 'hourly', 'step': 3600, 'series': [
            {'id': '7002', 'name': '游戏-冒险(畅销)', 'points': [[ts1, 3], [ts2, 2]]},
            {'id': '36', 'name': '总榜', 'points': [[ts1, 8], [ts2, None], [ts3, 7], [ts_today, 1]]},
            {'id': '6014', 'name': '游戏(总榜)', 'points': [[ts1, 20], [ts2, 21], [ts3, None]]},
        ]}
        changed = archive_hourly.merge_hourly_payload(payload, (GAME, 'cn'), date(2026, 3, 1), out)
        self.assertEqual(sorted(changed), [GAME + '_cn_2026-01.json', GAME + '_cn_2026-02.json'])
        jan = json.loads((out / (GAME + '_cn_2026-01.json')).read_text('utf-8'))
        feb = json.loads((out / (GAME + '_cn_2026-02.json')).read_text('utf-8'))
        self.assertEqual([s['id'] for s in jan['series']], ['36', '6014'])
        self.assertEqual([s['id'] for s in feb['series']], ['36', '6014'])
        self.assertNotIn(ts_today, [p[0] for s in feb['series'] for p in s['points']])
        fm = {s['id']: s['points'] for s in feb['series']}
        self.assertEqual(fm['36'], [[ts2, None], [ts3, 7]])
        self.assertEqual(fm['6014'], [[ts2, 21], [ts3, None]])
        manifest, mchanged = archive_hourly.build_manifest(out)
        self.assertTrue(mchanged)
        info = manifest['keys'][GAME + '_cn']
        self.assertEqual(info['months'], ['2026-01', '2026-02'])
        self.assertEqual(info['min'], '2026-01-31')
        self.assertEqual(manifest['min_date'], '2026-01-31')
        self.assertEqual(archive_hourly.merge_hourly_payload(payload, (GAME, 'cn'), date(2026, 3, 1), out), [])
        _, mchanged2 = archive_hourly.build_manifest(out)
        self.assertFalse(mchanged2)
        # 之后补到的同月旧时间点要并入原文件。
        ts4 = bj_ms(2026, 2, 2, 9)
        payload['series'][1]['points'].append([ts4, 9])
        changed2 = archive_hourly.merge_hourly_payload(payload, (GAME, 'cn'), date(2026, 3, 1), out)
        self.assertEqual(changed2, [GAME + '_cn_2026-02.json'])
        feb2 = json.loads((out / (GAME + '_cn_2026-02.json')).read_text('utf-8'))
        self.assertEqual(feb2['series'][0]['points'], [[ts2, None], [ts4, 9], [ts3, 7]])
        # 乱序到达的游戏榜补点不能用空值覆盖已归档的总榜。
        payload['series'][1]['points'] = [[ts3, None]]
        payload['series'][2]['points'] = [[ts3, 17]]
        archive_hourly.merge_hourly_payload(payload, (GAME, 'cn'), date(2026, 3, 1), out)
        updated = json.loads((out / (GAME + '_cn_2026-02.json')).read_bytes())
        self.assertEqual([s['points'][-1] for s in updated['series']], [[ts3, 7], [ts3, 17]])

    def test_archive_refuses_corrupt_month_file(self):
        out = self.temp / 'arc'
        out.mkdir()
        (out / (GAME + '_cn_2026-01.json')).write_text('{bad', 'utf-8')
        payload = {'ok': True, 'game_id': GAME, 'country': 'cn', 'series': [
            {'id': '36', 'name': '总榜', 'points': [[bj_ms(2026, 1, 5), 2]]}]}
        with self.assertRaises(ValueError):
            archive_hourly.merge_hourly_payload(payload, (GAME, 'cn'), date(2026, 3, 1), out)
        self.assertEqual((out / (GAME + '_cn_2026-01.json')).read_text('utf-8'), '{bad')

    def test_archive_run_local_source_tolerates_missing(self):
        src = self.temp / 'site'
        (src / 'trends').mkdir(parents=True)
        data = {'countries': {
            'cn': {'games': [{'id': GAME, 'appid': GAME}]},
            'jp': {'games': [{'id': '999', 'appid': '999'}]},
        }}
        (src / 'data.json').write_text(json.dumps(data), 'utf-8')
        hourly = {'ok': True, 'game_id': GAME, 'country': 'cn', 'range': 'hourly', 'series': [
            {'id': '36', 'name': '总榜', 'points': [[bj_ms(2026, 2, 20, 5), 4]]}]}
        (src / 'trends' / (GAME + '_cn_hourly.json')).write_text(json.dumps(hourly), 'utf-8')
        out = self.temp / 'arc'
        with redirect_stdout(io.StringIO()):
            archive_hourly.run(str(src), out, date(2026, 3, 1), workers=1)
        manifest = json.loads((out / 'index.json').read_text('utf-8'))
        self.assertEqual(manifest['keys'][GAME + '_cn']['min'], '2026-02-20')

    def test_resolve_hourly_range_merges_recent_and_archive(self):
        hist = self.temp / 'history'
        hist.mkdir()
        ts_jan = bj_ms(2026, 1, 31, 23)
        ts_feb = bj_ms(2026, 2, 28, 10)
        ts_mar = bj_ms(2026, 3, 1, 1)
        jan = archive_doc(GAME, 'cn', '2026-01', [
            {'id': '36', 'name': '总榜', 'points': [[ts_jan, 8]]},
            {'id': '6014', 'name': '游戏(总榜)', 'points': [[ts_jan, 20]]},
        ])
        (hist / (GAME + '_cn_2026-01.json')).write_text(json.dumps(jan), 'utf-8')
        manifest = {'ok': True, 'min_date': '2026-01-31', 'updated_at': '2026-03-01 00:10:00',
                    'keys': {GAME + '_cn': {'months': ['2026-01'], 'min': '2026-01-31'}}}
        (hist / 'index.json').write_text(json.dumps(manifest), 'utf-8')
        recent = {'ok': True, 'game_id': GAME, 'country': 'cn', 'range': 'hourly',
                  'update_dates': ['2026-02-28', '2026-03-01'],
                  'fetched_at': '2026-03-01 12:00:00', 'series': [
                      {'id': '7002', 'name': '游戏-冒险(畅销)', 'points': [[ts_feb, 1], [ts_mar, 1]]},
                      {'id': '36', 'name': '总榜', 'points': [[ts_jan, None], [ts_feb, 7], [ts_mar, 6]]},
                      {'id': '6014', 'name': '游戏(总榜)', 'points': [[ts_feb, 19], [ts_mar, 18]]},
                  ]}
        self.stack.enter_context(patch.multiple(
            serve, now_bj=lambda: NOW, appid_for=lambda gid, country: GAME,
            fetch_precomputed_trend=lambda gid, rng='week', country='cn', fresh=False: recent))
        with patch.object(serve.UPDATES, 'get_update_dates', return_value=['2026-01-31','2026-02-28']):
            res = serve.resolve_hourly_range(GAME, 'cn', '2026-01-31', '2026-02-28')
        self.assertEqual(res['update_dates'], ['2026-01-31', '2026-02-28'])
        self.assertTrue(res['ok'])
        self.assertEqual((res['start'], res['end'], res['source']), ('2026-01-31', '2026-02-28', 'history'))
        self.assertEqual(res['fetched_at'], '2026-03-01 12:00:00')
        self.assertEqual([s['id'] for s in res['series']], ['36', '6014'])
        fm = {s['id']: s['points'] for s in res['series']}
        self.assertEqual(fm['36'], [[ts_jan, 8], [ts_feb, 7]])
        self.assertEqual(fm['6014'], [[ts_jan, 20], [ts_feb, 19]])
        m = dict(serve.HISTORY_MANIFEST_CACHE, ts=0, data=None)
        serve.HISTORY_MANIFEST_CACHE.clear()
        serve.HISTORY_MANIFEST_CACHE.update(m)
        for bad in [('2026-02-02', '2026-02-01'), ('2026-02-01', '2026-03-02'),
                    ('2026-2-1', '2026-02-05'), ('1999-12-31', '2000-01-02')]:
            with self.assertRaises(ValueError, msg=str(bad)):
                serve.resolve_hourly_range(GAME, 'cn', *bad)


class HttpTests(Isolated):
    def setUp(self):
        super().setUp()
        store = serve.Store()
        store.data = snapshot()
        self.stack.enter_context(patch.multiple(serve, STORE=store, OFFLINE=True, COOKIE=''))
        self.server = serve.ThreadingHTTPServer(('127.0.0.1', 0), serve.Handler)
        self.stack.enter_context(self.server)
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval':0.01}, daemon=True).start()
        self.stack.callback(self.server.shutdown)

    def call(self, path, method='GET', headers=None, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=4)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def test_compression_head_and_offline(self):
        status, headers, body = self.call('/', headers={'Accept-Encoding':'gzip'})
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Encoding'],'gzip')
        self.assertEqual(gzip.decompress(body), serve.public_index_html())
        self.assertLess(len(body), len(serve.public_index_html())//2)
        _, headers, body = self.call('/', 'HEAD', {'Accept-Encoding':'gzip;q=0'})
        self.assertNotIn('Content-Encoding', headers)
        self.assertEqual(body, b'')
        self.assertEqual(int(headers['Content-Length']), len(serve.public_index_html()))
        self.assertTrue(json.loads(self.call('/api/data?fresh=1')[2])['offline'])

    def test_rank_version_and_catalog(self):
        path = '/api/data?compact=1'
        with patch.dict(os.environ, PORT='8000'), patch.object(serve, 'OFFLINE', False):
            serve._apply_live_bundle(complete_bundle(snapshot(100)), persist=False)
            first = json.loads(self.call(path)[2])
            self.assertEqual(first['catalog']['cn'][0]['id'], GAME)
            self.assertEqual(first['ranks']['cn'], [[GAME, [5], '']])
            check = path + '&base=' + first['rankBase'] + '&v=' + first['rankVersion']
            status, headers, body = self.call(check)
            self.assertEqual((status, body), (204, b''))
            self.assertEqual(headers['Access-Control-Allow-Origin'], '*')
            self.assertNotIn('Content-Length', headers)
            view = json.loads(self.call('/api/pickups')[2])
            self.assertEqual(headers['X-Pickup-Version'], view['version'])
            self.assertIn('X-Pickup-Version', headers['Access-Control-Expose-Headers'])
            self.assertNotIn('images', view)
            self.assertIn(view['version'].encode(), self.call('/')[2])
            serve._remember_probe(dict(ts=110, regions=rank_list.region_signatures(snapshot(100))), 115)
            status, headers, body = self.call(check)
            self.assertEqual((status, body), (204, b''))
            self.assertEqual(json.loads(headers['X-Rank-Checked']), {'cn':110})
            serve._remember_probe(dict(ts=120, regions=rank_list.region_signatures(snapshot(100, 2))), 125)
            self.assertEqual(json.loads(self.call(check)[1]['X-Rank-Checked']), {})
            self.assertIn('catalog', json.loads(self.call(path + '&v=' + first['rankVersion'])[2]))
            # 小时巡检仅修复曲线时，客户端仍应得到新的版本。
            serve.LIVE_META['ts'] += 1
            repaired = json.loads(self.call(check)[2])
            self.assertNotEqual(repaired['rankVersion'], first['rankVersion'])
            self.assertNotIn('catalog', repaired)
            update = snapshot(200, rank=4)
            update['countries']['cn']['games'][0]['rank_status'] = 'cached'
            serve._apply_live_rank_data(update, persist=False)
            delta = json.loads(self.call(check)[2])
            self.assertEqual(json.loads(self.call('/live/status')[2])['rank_sig'], rank_list.data_rank_sig(update))
            self.assertEqual(delta['rankBase'], first['rankBase'])
            self.assertEqual(delta['ranks']['cn'], [[GAME, [4], 'cached']])
            self.assertNotIn('catalog', delta)
            update['countries']['cn']['games'][0]['name'] = '新名称'
            serve._apply_live_bundle(complete_bundle(update), persist=False)
            revised = json.loads(self.call(check)[2])
            self.assertNotEqual(revised['rankBase'], first['rankBase'])
            self.assertEqual(revised['catalog']['cn'][0]['name'], '新名称')
            self.assertIn('devices', json.loads(self.call('/api/data')[2]))

    def test_revalidation_and_hourly_window(self):
        tag = self.call('/')[1]['ETag']
        status, headers, body = self.call('/', headers={'If-None-Match':tag, 'Accept-Encoding':'gzip'})
        self.assertEqual((status, body, headers['ETag']), (304, b'', tag))
        self.assertNotIn('Content-Length', headers)
        self.assertEqual(self.call('/', headers={'If-None-Match':'"old"'})[0], 200)
        start = int(datetime(2026, 3, 1, tzinfo=serve.TZ8).timestamp()*1000)
        pts = [[start-1, 1], [start, 2], [start+86399999, 3], [start+86400000, 4]]
        key = 'trends/' + GAME + '_cn_hourly.json'
        serve.LIVE_FILES[key] = rank_io.json_bytes(dict(ok=True, game_id=GAME, country='cn',
            range='hourly', series=[dict(id='36', points=pts)]))
        for path in ['/api/hourly?id=' + GAME + '&', '/live/' + key + '?']:
            url = path + 'window=2026-03-01~2026-03-01'
            status, headers, body = self.call(url)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['series'][0]['points'], pts[1:3])
            self.assertEqual(json.loads(self.call(path)[2])['series'][0]['points'], pts)
            self.assertEqual(self.call(path + 'window=bad')[0], 400)
            tag = self.call(url)[1]['ETag']
            self.assertEqual(self.call(url, headers={'If-None-Match':tag})[0], 304)

    def test_hourly_missing_offline(self):
        status, _, body = self.call('/api/hourly?id=' + GAME)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['series'], [])
        self.assertIn('未收录', json.loads(body)['empty_reason'])

    def test_history_endpoints_offline(self):
        status, _, body = self.call('/api/history')
        self.assertEqual(status, 200)
        j = json.loads(body)
        self.assertEqual((j['ok'], j['available'], j['keys']), (True, False, {}))
        hist = self.temp / 'history'
        hist.mkdir()
        manifest = {'ok': True, 'min_date': '2026-01-31', 'updated_at': '2026-03-01 00:10:00',
                    'keys': {GAME + '_cn': {'months': ['2026-01'], 'min': '2026-01-31'}}}
        (hist / 'index.json').write_text(json.dumps(manifest), 'utf-8')
        serve.HISTORY_MANIFEST_CACHE.update(ts=0, data=None)
        status, _, body = self.call('/api/history/bounds')
        self.assertEqual(status, 200)
        j = json.loads(body)
        self.assertTrue(j['available'])
        self.assertEqual(j['keys'][GAME + '_cn']['min'], '2026-01-31')
        status, _, body = self.call('/api/hourly?id=%s&country=cn&start=2026-01-31&end=2026-02-28' % GAME)
        self.assertEqual(status, 200)
        j = json.loads(body)
        self.assertEqual((j['ok'], j['source'], j['series']), (True, 'history', []))
        self.assertEqual(self.call('/api/hourly?id=%s&start=2026-01-31' % GAME)[0], 400)
        self.assertEqual(self.call('/api/hourly?id=%s&start=bad&end=2026-02-28' % GAME)[0], 400)

    def test_bad_parameters(self):
        for path in ['/api/day?id=1&date=2026-02-30','/api/trend?id=xyz','/api/trend?id=1&country=bad',
                     '/api/trend?id=1&range=bad', '/api/trend?id=123456789123456789']:
            self.assertEqual(self.call(path)[0], 400, path)
        for path in ['/cookie.txt', '/up/../cookie.txt','/live/trends/anything.json']:
            self.assertEqual(self.call(path)[0], 404)

    def test_ingest(self):
        path, key = '/api/ingest', {'X-Ingest-Key':'fixture'}
        self.assertEqual(self.call(path,'POST',{},b'x')[0], 403)
        self.assertEqual(self.call(path,'POST',key,b'xx')[0], 400)
        self.assertEqual(self.call(path,'POST',key,bundle(snapshot()))[0], 400)
        self.assertEqual(self.call(path,'POST',key,complete_bundle(snapshot()))[0], 200)
        self.assertEqual(self.call('/live/data.json')[0], 200)

    def test_reporting_and_export_require_runner_key(self):
        import crawl_health
        import owner_stats
        headers = {'X-Ingest-Key':'fixture'}
        for path in ('/api/ingest-health','/api/ingest-export'):
            self.assertEqual(self.call(path,'POST',{},b'{}')[0],403)
        day = owner_stats.date_key(time.time())
        msg = dict(counts={day:40}, probes={'cn':1,'us':0},
                   limit=dict(until=int(time.time())+1800, level=1))
        with patch.object(serve,'STATS',owner_stats.Traffic([])), patch.object(
                crawl_health,'gate',crawl_health.Gate()):
            status,_,body = self.call('/api/ingest-health','POST',headers,rank_io.json_bytes(msg))
            self.assertEqual(status,200)
            self.assertEqual(json.loads(body)['limit'],msg['limit'])
            self.assertTrue(crawl_health.gate.blocked())
            self.assertEqual(serve.STATS.report()['crawl']['requests'],40)
            self.assertNotIn('probes',json.loads(self.call('/live/status')[2]))
            serve._apply_live_bundle(complete_bundle(snapshot()),persist=False)
            status,_,body = self.call('/api/ingest-export','POST',headers,b'{}')
            self.assertEqual(status,200)
            self.assertEqual(serve._extract_live_bundle(body)[0],serve.LIVE_FILES)

    def test_ingest_rank_data(self):
        path, key = '/api/ingest-data', {'X-Ingest-Key':'fixture',
                                        'Content-Type': 'application/json'}
        self.assertEqual(self.call(path, 'POST', {}, b'{}')[0], 403)
        self.assertEqual(self.call('/api/ingest', 'POST',
                                   {'X-Ingest-Key': 'fixture'},
                                   complete_bundle(snapshot()))[0], 200)
        newer = snapshot(stamp=time.time() + 5, rank=3)
        body = json.dumps(newer).encode('utf-8')
        self.assertEqual(self.call(path, 'POST', key, body)[0], 200)
        live = json.loads(self.call('/live/data.json')[2])
        self.assertEqual(live['fetched_ts'], newer['fetched_ts'])
        self.assertEqual(live['countries']['cn']['games'][0]['rank'], [3])


if __name__ == '__main__':
    unittest.main()
