"""离线模拟分区失败、源站限流及纯前端发布。"""
from datetime import timedelta
import json
from unittest.mock import patch, Mock
import time

import crawl_health as health
import owner_stats
import reuse_snapshot
from tests.test_rank import (Isolated, serve, static_build, cloud, rank_list, ranks,
                             GAME, NOW, snapshot, complete_bundle, bundle, rank_io)


class CrawlTests(Isolated):
    def test_one_bad_region_does_not_touch_its_data(self):
        def fetch(keys, *_):
            pages = {}
            for c,g,p in keys:
                field = 'rank_a' if g=='36' else 'rank_b'
                aid = GAME if c=='cn' else '456'
                pages[c,g,p] = dict(maxPage=1,code=10000,rankInfo=[
                    {'app_id':aid, field:2 if c=='us' and g=='6014' else 1}])
            return pages,''
        old = snapshot(3600)
        old['countries']['us'] = {'games':[dict(id=GAME,appid='456',name='test',cols=['游戏'],rank=[9])]}
        with patch.multiple(rank_list, PAGE_SIZE=1,MAX_PAGES=1,_fetch_pages=fetch), patch.multiple(
                serve,COUNTRIES=('cn','us'),GAMES=[dict(id=GAME)]):
            maps,err = rank_list.fetch_rank_maps()
            self.assertIn('us/6014',err)
            self.assertEqual(list(maps),['cn'])
            new = rank_list.apply_rank_maps(old,maps,now_ts=7200)
            self.assertEqual(new['region_ts'],{'cn':7200,'us':3600})
            self.assertEqual(new['countries']['us'],old['countries']['us'])
            self.assertEqual(new['countries']['cn']['games'][0]['rank'],[1,1])
            items = [(k,dict(ok=True,game_id=GAME,country=k.split('_')[1],
                            range=k.split('_')[2][:-5],series=[])) for k in rank_io.expected_trends(old)]
            serve._apply_live_bundle(bundle(old,items),persist=False)
            key='trends/'+GAME+'_us_hourly.json'
            prev=serve.LIVE_FILES[key]
            serve._apply_live_rank_data(new,persist=False)
            self.assertIs(serve.LIVE_FILES[key],prev)

    def test_region_confirmation_is_independent(self):
        pending={}
        base={'cn':'a','jp':'b'}
        check=cloud.select_updates
        self.assertFalse(check(pending,base,dict(cn='x',jp='y'),base,0,3))
        self.assertEqual(check(pending,base,dict(cn='x',jp='z'),base,123,124),{'cn'})
        self.assertEqual(pending,{'jp':('z',244)})
        self.assertFalse(check(pending,base,{},['jp'],244,245))
        self.assertFalse(pending)

    def test_cooldown_is_shared_and_does_not_count_skipped_requests(self):
        gate=health.Gate()
        stamp=[NOW.timestamp()]
        stats=owner_stats.Traffic([])
        gate.sink=stats.record_crawl
        with patch.object(time,'time',side_effect=lambda:stamp[0]),patch.object(health,'gate',gate), patch.object(
                serve.SESSION,'get',return_value=Mock(status_code=429)) as get:
            for seconds in (1800,3600,7200,7200):
                self.assertEqual(serve.http_get_json('fixture')['code'],429)
                self.assertEqual(gate.until,stamp[0]+seconds)
                mirror=health.Gate()
                mirror.adopt(gate.state())
                self.assertTrue(mirror.blocked())
                self.assertEqual(serve.http_get_json('fixture')['code'],429)
                stamp[0]+=seconds
            self.assertEqual(get.call_count,4)
            self.assertEqual(stats.report()['crawl']['requests'],4)

    def test_region_counts_survive_archive_merge(self):
        stats=owner_stats.Traffic([])
        with patch.object(time,'time',return_value=NOW.timestamp()):
            stats.record_crawl({owner_stats.date_key(time.time()):40},{'cn':2,'jp':1},{})
            archived=owner_stats.merge(owner_stats.empty(),next(iter(stats.current.values())))
            stats.history={owner_stats.date_key(time.time()):archived}
            stats.current.clear()
        with patch.object(time,'time',return_value=NOW.timestamp()+300):
            stats.record_crawl({}, {'cn':0,'jp':1}, {})
            view=stats.report()
            self.assertEqual(view['today'][3],0)
            cn=view['crawl']['probes']['cn']
            self.assertEqual(cn['failures'],1)
            self.assertEqual(cn['changed'],NOW.timestamp())
            self.assertEqual(cn['success'],NOW.timestamp())

    def test_bad_annual_response_cannot_publish_short_history(self):
        for daily in ({'code':429}, {'code':-1}, {'code':10000,'data':{}},None):
            with patch.object(serve,'http_get_json',side_effect=[ranks((serve.now_bj(),9)),daily]):
                out=serve.fetch_trend(GAME,'year',pre_url='a',daily_pre_url='b',fresh=True)
                self.assertFalse(out['ok'])

    def test_daily_slice_matches_dates_and_never_mutates_source(self):
        ts=int(NOW.timestamp()*1000)
        source=dict(range='year',edate='2026-03-01',series=[
            dict(id='36',points=[[ts-86400000*7,9],[ts-86400000*6,8],[ts,None]]),
            dict(id='6014',points=[[ts,None]])])
        out=static_build.clip_daily(source,'week',6)
        self.assertEqual(out['sdate'],'2026-02-23')
        self.assertEqual(out['series'],[dict(id='36',points=source['series'][0]['points'][1:])])
        self.assertEqual(len(source['series']),2)

    def test_private_snapshot_export_and_restore(self):
        stamp=time.time()-3600
        old=dict(snapshot(stamp),full_ts=stamp)
        with patch.multiple(serve,GAMES=[dict(id=GAME)],COUNTRIES=('cn',)),patch.object(static_build,'write_frontend'):
            reuse_snapshot.prepare(complete_bundle(old),self.temp)
            serve._apply_live_bundle((self.temp/'snapshot.tar.gz').read_bytes(),persist=False,restore=True)
            self.assertEqual(serve.LIVE_META['fetched_ts'],stamp)
            self.assertTrue(serve.LIVE_META['restored_from_pages'])
            old['full_ts']-=2*86400
            with self.assertRaises(ValueError):
                reuse_snapshot.prepare(complete_bundle(old),self.temp)

    def test_main_hourly_jobs_precede_deferred_minor_categories(self):
        stamp=int(NOW.timestamp()*1000)
        key='trends/'+GAME+'_cn_hourly.json'
        serve._apply_live_bundle(complete_bundle(snapshot(NOW.timestamp())),persist=False)
        raw=json.loads(serve.LIVE_FILES[key])
        raw['series']=[dict(id='6014',points=[[stamp+3600000,5]]),dict(id='7014',points=[[stamp,37]])]
        serve.LIVE_FILES[key]=json.dumps(raw).encode()
        serve._repair_hourly(NOW+timedelta(hours=1,minutes=6),{})
        self.assertEqual(serve.LIVE_META['hourly_low_priority'],1)
        self.assertEqual(serve.LIVE_META['hourly_requested'],0)
