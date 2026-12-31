from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch, Mock

import discover_games as discovery
import launch_catalog as catalog
import pickups
import rank_io
import updates_source
import verify_launches

NOW = datetime(2027, 1, 15, 12, tzinfo=discovery.CN)
GID = '6761252217'
RULE = {'name':'无限大', 'aliases':['ANANTA'], 'not_before':'2027-01-15T00:00:00+08:00',
        'regions':{'cn':[GID,'com.netease.ananta'], 'jp':['6776533126','com.netease.anantana'],
                   'kr':['6776533126','com.netease.anantana'], 'us':['6776533126','com.netease.anantana'],
                   'tw':['6780335064','com.heartcore.ananta.tw']}}
WATCH = discovery.watchlist([RULE])


def game(country='cn', **changes):
    gid, bundle = RULE['regions'][country]
    data = dict(trackId=int(gid), bundleId=bundle, trackName='无限大', primaryGenreId=6014,
                userRatingCount=3, releaseDate='2027-01-15T02:00:00Z')
    return {**data, **changes}


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        for name, value in [('GAMES',catalog.read('games.json')),('STORES',catalog.read('country_appids.json'))]:
            actor=patch.object(catalog,name,value)
            actor.start()
            self.addCleanup(actor.stop)
        guard=patch('requests.sessions.Session.request',side_effect=AssertionError('unexpected network'))
        guard.start()
        self.addCleanup(guard.stop)

    def scan(self, previous=None, watch=WATCH, charts=None, index=None, unavailable=(), now=NOW):
        def listings(country, ids):
            return {} if country in unavailable else {i:game(country) for i in ids}
        with patch.object(discovery,'lookup',side_effect=listings):
            return discovery.scan(previous or {}, watch, charts or set(), index or {}, now)

    def test_watch_delayed_stores_and_idempotence(self):
        self.assertEqual(self.scan(now=NOW-timedelta(days=1)),{})
        first = self.scan(unavailable=('tw','kr'))
        self.assertEqual(set(first[GID]['regions']),{'cn','jp','us'})
        full = self.scan(first)
        self.assertEqual(full[GID]['regions'],{k:v[0] for k,v in RULE['regions'].items()})
        self.assertEqual(full[GID]['calendars'],{})
        games, stores, feeds = catalog.combine([],{},full)
        self.assertEqual(games,[dict(name='无限大',id=GID)])
        self.assertEqual(stores[GID]['tw'],'6780335064')
        self.assertFalse(feeds)
        self.assertEqual(self.scan(full,unavailable=catalog.REGIONS),full)
        with patch.object(catalog,'GAMES',games),patch.object(catalog,'STORES',stores):
            self.assertEqual(self.scan(full,charts={GID}),full)

    def test_apple_identity_genre_and_preorder(self):
        with patch.object(discovery,'get_json',return_value={'results':[game(primaryGenreId=6015),game(trackId=123)]}):
            self.assertEqual(discovery.lookup('cn',[GID]),{})
        with patch.object(discovery,'lookup',return_value={GID:game(bundleId='other')}):
            self.assertEqual(discovery.scan({},WATCH,{GID},{},NOW),{})
        self.assertFalse(discovery.released(game(releaseDate='2027-01-25T02:00:00Z'),'cn',NOW))
        x=game(userRatingCount=0)
        for ident,preorder,expected in [(GID,True,False),('123',False,False),(GID,False,True)]:
            offer=dict(adamId=ident,bundleId=x['bundleId'],isPreorder=preorder)
            payload={'data':[{'data':{'lockup':{'offerDisplayProperties':offer}}}]}
            html='<script id="serialized-server-data">'+json.dumps(payload)+'</script>'
            with patch.object(discovery.requests,'get',return_value=Mock(content=html.encode())):
                self.assertEqual(discovery.released(x,'cn',NOW),expected)

    def test_unlisted_discovery_skips_ordinary_games_and_duplicates(self):
        rows=[game(trackId=900000001,trackName='新星',description='二次元角色养成RPG'),
              game(trackId=900000002,trackName='消除游戏',description='休闲益智'),
              game(trackId=900000003,trackName='原神',description='二次元冒险'),
              game(trackId=900000004,trackName='新星测试服',description='二次元冒险'),
              game(trackId=900000005,trackName='旧游戏',description='二次元战斗',releaseDate='2020-01-01T00:00:00Z')]
        fixtures={str(x['trackId']):x for x in rows}
        with patch.object(discovery,'lookup',side_effect=lambda c,ids: fixtures if c=='cn' else {}):
            got=discovery.scan({}, {}, set(fixtures), {}, NOW)
        self.assertEqual(list(got),['900000001'])
        with self.assertRaises(ValueError):
            catalog.combine([{'id':'900000001'}],{},got)

    def test_later_calendar_requires_valid_source_and_preserves_region(self):
        def item(slug):
            return f'<li><a>无限大（国服）</a><ul><li><a href="/zh/{slug}-pickup-history">卡池</a></li></ul></li>'
        index=discovery.calendar_index(item('example-cn'))
        conflict=discovery.calendar_index(item('example-cn')+item('example-other'))
        self.assertFalse(discovery.candidates(['无限大'],conflict))
        first=self.scan()
        with patch.object(catalog,'GAMES',[{'id':GID,'name':'无限大'}]), \
                patch.object(discovery,'verified_calendar',side_effect=[False,True]):
            self.assertEqual(self.scan(first,index=index),first)
            later=self.scan(first,index=index)
        self.assertEqual(later[GID]['calendars'],{'cn':'example-cn'})
        self.assertEqual(self.scan(later,unavailable=catalog.REGIONS),later)

    def test_pending_rank_keeps_other_storefronts(self):
        all_ready=self.scan()
        with patch.object(verify_launches,'ready',side_effect=lambda gid,c,appid:c!='kr'):
            part=verify_launches.checked({},all_ready)
        self.assertEqual(set(part[GID]['regions']),{'cn','us','jp','tw'})
        with patch.object(verify_launches,'ready',return_value=False):
            self.assertEqual(verify_launches.checked({},all_ready),{})
            self.assertEqual(verify_launches.checked(part,all_ready),part)

    def test_preflight_rejects_missing_trend_and_accepts_valid_empty_series(self):
        import serve
        def trend(period):
            return dict(ok=True, game_id=GID, country='cn', range=period, series=[])
        rank=dict(code=10000, realTimeRank=[['榜单','游戏'],['畅销',{'ranking':None}]])
        meta=dict(code=10000, appInfo={'icon':'https://example.org/icon.png'})
        with patch.multiple(serve, COOKIE='test', sign=Mock(return_value=['rank','meta']),
                            http_get_json=Mock(side_effect=[rank,meta,rank,meta]),
                            fetch_trend=Mock(side_effect=[trend('3m'),
                                dict(trend('3m'),hourly=trend('hourly')),trend('year')])), \
                patch.object(serve.health.gate,'blocked',return_value=False):
            self.assertFalse(verify_launches.ready(GID,'cn',GID))
            self.assertTrue(verify_launches.ready(GID,'cn',GID))

    def test_first_real_pool_with_no_manual_seed_and_backup(self):
        key=GID+'/cn'
        feed={'checked':0,'days':{}}
        initial={'feeds':{key:feed},'images':{}}
        stamp=NOW.timestamp()
        rows=[('2027-01-15','样例角色','https://assets.bannerhistory.app/sample.png',stamp+86400)]
        with patch.dict(catalog.CALENDARS,{key:'example-cn'}),patch.dict(pickups.SEED,{key:feed}), \
                patch.object(pickups.src,'download',return_value=(catalog.ROOT/'up/hj_su.png').read_bytes()):
            self.assertEqual(pickups.refresh(initial,NOW,lambda _:[]),initial)
            new=pickups.refresh(initial,NOW,lambda _:rows)
            view=rank_io.pickup_view(new)
            self.assertNotEqual(view['version'],rank_io.pickup_view(initial)['version'])
            self.assertIn('样例角色',rank_io.render_index(personal=True,pickup_state=new))
            self.assertEqual(view['windows'][key]['2027-01-15'],[stamp+86400])
            self.assertEqual(updates_source._timeline_array(view['timelines'][GID],'jp'),[])
            with patch.object(pickups.src,'download',return_value=rank_io.json_bytes(new)), \
                    patch.object(pickups.time,'time',return_value=stamp):
                self.assertEqual(pickups.restore(initial,'offline'),new)
