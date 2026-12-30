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

    def test_dynamic_slots_all_offsets(self):
        for offset in (0, 79, 299):
            start = NOW.replace(hour=0) + timedelta(seconds=offset)
            ticks = [health.regular_regions(start+timedelta(minutes=i)) for i in range(0,1440,5)]
            self.assertTrue(all('cn' in t for t in ticks))
            self.assertEqual(sum(len(t)*8 for t in ticks),7424)
            for c in ('jp','kr','tw','us'):
                positions = [i for i,t in enumerate(ticks) if c in t]
                self.assertEqual(len(positions),160)
                self.assertLessEqual(max(b-a for a,b in zip(positions,positions[1:]+[positions[0]+288])),3)
        self.assertFalse(health.peak(NOW.replace(hour=0,minute=49)))
        self.assertTrue(health.peak(NOW.replace(hour=0,minute=50)))
        self.assertTrue(health.peak(NOW.replace(hour=1,minute=49)))
        self.assertFalse(health.peak(NOW.replace(hour=1,minute=50)))

    def test_off_peak_confirmation_and_no_duplicate(self):
        import os
        clock=[0]
        calls=[]
        def advance(s):
            clock[0]+=s
        def probe(attempted,confirming):
            calls.append((clock[0],set(attempted),set(confirming)))
            return 'ok',{c:{} for c in attempted},''
        sig=rank_list.pairs_signature({})
        baseline=dict.fromkeys(health.REGIONS,sig)
        baseline['jp']='old'
        with patch.dict(os.environ,{'MAX_LOOP_MINUTES':'11'},clear=True),patch.multiple(
                cloud, fetch_status=lambda:dict(regions=baseline), recovery_reason=lambda *a:'',
                now_bj=lambda:NOW.replace(hour=2,minute=5)+timedelta(seconds=clock[0]),
                probe_rank_signature=probe, log=Mock()),patch.multiple(
                cloud.time,monotonic=lambda:clock[0],sleep=advance),patch.multiple(
                rank_list,pairs_from_maps=lambda maps:{},refresh_render_data=Mock(return_value=(snapshot(),{}))), patch.object(
                cloud.refresh_once,'LOG_PATH',self.temp/'empty'):
            cloud.main()
            self.assertEqual(calls,[(0,set(health.REGIONS),set()),(120,{'jp'},{'jp'}),
                                    (300,{'cn'},set()),(600,{'cn'},set())])
            self.assertEqual(list(rank_list.refresh_render_data.call_args.args[0]),['jp'])

    def test_measured_hour_not_inferred_or_overwritten(self):
        data = snapshot(NOW.timestamp()-3600)
        serve._apply_live_bundle(complete_bundle(data),persist=False)
        ts = NOW.timestamp()+119
        signatures=rank_list.region_signatures(data)
        serve._remember_probe(dict(ts=ts,regions=signatures),ts+1)
        serve._repair_hourly(NOW+timedelta(minutes=6),{})
        self.assertEqual(serve.LIVE_META['hourly_reused'],1)
        self.assertEqual(serve.LIVE_META['hourly_requested'],0)
        key='trends/'+GAME+'_cn_hourly.json'
        obj=json.loads(serve.LIVE_FILES[key])
        self.assertEqual(obj['series'][0]['points'],[[int(ts*1000),5]])
        self.assertFalse(serve._reuse_hour(obj,{'6014':8,'7001':7},NOW+timedelta(minutes=7)))
        self.assertEqual(serve._observed_regions(data,{'cn':(ts,'invalid')},ts//3600),{})
        self.assertEqual(serve._observed_regions(data,{'cn':(ts,signatures['cn'])},ts//3600+1),{})
        self.assertEqual(serve._observed_regions(snapshot(ts+4),{'cn':(ts,signatures['cn'])},ts//3600),{})

    def test_foreign_current_gap_delays_but_history_immediate(self):
        data=snapshot(NOW.timestamp()-3600)
        data['countries']={'jp':data['countries']['cn']}
        key='trends/'+GAME+'_jp_hourly.json'
        file=dict(ok=True,game_id=GAME,country='jp',range='hourly',series=[])
        serve.LIVE_FILES.update({'data.json':json.dumps(data).encode(),key:json.dumps(file).encode()})
        with patch.object(serve,'appid_for',return_value=GAME),patch.object(
                serve,'sign',return_value=['test']),patch.object(
                serve,'fetch_hourly_window_payload',return_value=file) as get:
            serve._repair_hourly(NOW+timedelta(minutes=19),{})
            get.assert_not_called()
            self.assertEqual(serve.LIVE_META['hourly_delayed'],1)
            serve._repair_hourly(NOW+timedelta(minutes=20),{})
            get.assert_called_once()
            file['series']=[dict(id='6014',points=[[int(NOW.timestamp()*1000)-7200000,5]])]
            serve.LIVE_FILES[key]=json.dumps(file).encode()
            serve._repair_hourly(NOW+timedelta(minutes=6),{})
            self.assertEqual(get.call_count,2)

    def test_meter_resends_cumulative_without_double_count(self):
        import os
        gate=health.Gate()
        stats=owner_stats.Traffic([])
        def receive(*args,**kw):
            msg=kw['json']
            stats.record_crawl({},msg['probes'],{},meter=msg['meter'])
            return Mock(status_code=200,json=lambda:{'limit':{},'ack':gate.source})
        with patch.dict(os.environ,{'GITHUB_ACTIONS':'true','QIMAI_COOKIE':'fixture'}),patch.object(
                health.requests,'post',side_effect=health.requests.Timeout),self.assertLogs(level='WARNING'):
            health.call('probe','cn',gate.reserve)
            gate.sync()
        with patch.dict(os.environ,{'GITHUB_ACTIONS':'true','QIMAI_COOKIE':'fixture'}),patch.object(
                health.requests,'post',side_effect=receive):
            health.call('confirm','jp',gate.reserve)
            gate.sync()
            gate.sync()
            today=owner_stats.date_key(time.time())
            archived=owner_stats.merge(owner_stats.empty(),stats.current[today])
            stats.history={today:archived}
            stats.current.clear()
            health.call('retry','us',gate.reserve)
            gate.sync()
        view=stats.report()['crawl']
        self.assertEqual(view['requests'],3)
        self.assertEqual(view['by_kind'],{'probe':1,'confirm':1,'retry':1})
        self.assertEqual(view['by_region'],{'cn':1,'jp':1,'us':1})
        self.assertEqual(len(view['history']),7)
        self.assertEqual(view['history'][-1],[today,3])
        self.assertIsNone(view['history'][0][1])

    def test_off_peak_alert_and_legacy_traffic(self):
        stats=owner_stats.Traffic([])
        now=NOW.timestamp()
        with patch.object(time,'time',return_value=now):
            stats.record_crawl({owner_stats.date_key(now):5},{'jp':1,'cn':1},{})
        view=stats.report(now+15*60)['crawl']
        self.assertEqual(view['late'],{'jp':False,'cn':True})
        self.assertTrue(stats.report(now+23*60)['crawl']['late']['jp'])
        self.assertEqual(view['by_kind'],{'legacy':5})
