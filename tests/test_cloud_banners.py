"""Regression fixtures for the independent regional pickup calendars."""
from datetime import datetime
import json
import unittest
from unittest.mock import Mock, patch

import cloud_banners as c
import pickup_sources as source
import pickups

NOW = datetime(2027,1,3,12,tzinfo=c.CN)
START = int(NOW.timestamp())
ICON = 'https://assets.bannerhistory.app/test.png'


def group(**overrides):
    return dict({'kinds':['new','event'], 'start':'2027-01-03', 'startAt':START*1000,
                 'endAt':(START+86400)*1000, 'members':[{'name':{'zh':'甲','en':'A'},'icon':ICON}]},
                **overrides)


class BannerTests(unittest.TestCase):
    @patch('pickup_sources.requests.Session')
    def test_calendar_client_identifies_itself_and_respects_throttling(self, session):
        client = session.return_value.__enter__.return_value
        client.headers = {}
        client.request.return_value.__enter__.return_value.status_code = 429
        with self.assertRaises(PermissionError):
            source.download(c.SOURCES[c.ARK])
        self.assertIn('github.com/anchorfly/gachaRank',client.headers['User-Agent'])
        client.request.assert_called_once()

    def test_declined_calendar_does_not_repeat_requests_across_games(self):
        download = Mock(side_effect=PermissionError('unavailable'))
        read = c.reader(NOW,download,None,None)
        for key in c.CALENDARS:
            with self.assertRaises(PermissionError):
                read(key)
        download.assert_called_once()

    def test_every_timeline_has_a_reader_seed_and_expiry_metadata(self):
        base = json.loads((pickups.ROOT/'up_timeline.json').read_bytes())
        expected = {gid+'/'+k for gid,rows in base.items()
                    for k in (rows if isinstance(rows,dict) else ['all'])}
        merged,windows = pickups.timeline(base,pickups.CURRENT)
        self.assertEqual(expected,set(windows))
        self.assertEqual((expected-{source.UMA+'/default'}) | set(c.launch_catalog.CALENDARS),set(source.SOURCES))
        self.assertEqual(set(source.SOURCES),set(pickups.SEED))
        for key, dates in windows.items():
            gid,region = key.split('/')
            line = merged[gid] if region=='all' else merged[gid][region]
            self.assertEqual(max(dates),line[-1][0],key)
            for day,label,*icons in line:
                if day in dates:
                    self.assertEqual(len(icons),len(dates[day]),key)
                    for icon in icons:
                        self.assertTrue((pickups.ROOT/'up'/icon).is_file(),icon)

    def test_serialized_history_excludes_previews_and_permanent_rotations(self):
        rows = [{'groups':[group(),group(estimated=True),group(startAt=START*1000+1),
                           group(kinds=['rerun','event']),group(kinds=['new','standard'])]}]
        content = json.dumps({'rows':rows},separators=(',',':'))
        html = ''.join('<script>self.__next_f.push('+json.dumps([1,piece])+')</script>'
                       for piece in (content[:20],content[20:]))
        result = list(c.history('arknights',c.embedded(html,'rows'),NOW))
        self.assertEqual(result,[('2027-01-03','甲',ICON,START+86400)])
        with self.assertRaises(ValueError):
            c.embedded('<script>unrelated()</script>','rows')

    def test_endfield_character_deadline(self):
        rows = [{'groups':[group(kinds=['rerun'],endAt=None)]}]
        lookup = Mock(return_value={('2027-01-03','A'):START+100})
        self.assertEqual(list(c.history('endfield',rows,NOW,lookup))[0][3],START+100)
        self.assertEqual(list(c.history('gf2',rows,NOW)),[])

    def test_china_uses_own_open_date_and_can_share_an_icon(self):
        html = '<div class="banner-card"><h3>限定角色·甲</h3>2027-01-02 ~ 2027-01-20</div>'
        rows = [{'groups':[group()]}]
        self.assertEqual(list(c.nte_cn(html,rows,NOW))[0][:3],('2027-01-02','甲',ICON))
        self.assertEqual(list(c.nte_cn(html.replace('限定','预测限定'),rows,NOW)),[])

    def test_nikke_original_and_cn_announcement(self):
        hero = {'id':'A','zhName':'甲','icon':'/a.png','enName':'A'}
        ref = '$8:2:props:data:pickups:0:characters:0'
        rows = [{'characters':[hero], 'groups':[group(runKind='original',characters=[ref]),
                                               group(runKind='rerun',characters=[hero])]}]
        self.assertEqual(list(c.nikke(rows,NOW)),[('2027-01-03','甲',c.BH+'/a.png',START+86400)])
        html = ('<p>预计维护时间：1月2日6:00~1月2日12:00</p><p>1.1 SSR妮姬「甲」</p>'
                '<p>特殊招募开放时间：2027年1月2日维护结束后～2027年1月11日03:59</p>'
                '<p>1.2 SSR妮姬「乙」复刻</p><p>限时招募开放时间：2027年1月2日12:00～2027年1月11日03:59</p>')
        news = [{'title':'更新公告','published_datetime':'2027-01-01','content':[{'children':[{'text':html}]}]}]
        end = int(datetime(2027,1,11,4,tzinfo=c.CN).timestamp())
        self.assertEqual(list(c.nikke_cn(news,rows,NOW)),[('2027-01-02','甲',c.BH+'/a.png',end)])

    def test_nikke_cn_matches_same_day_names_but_never_imports_global_dates(self):
        roster = [{'characters':[{'id':'one','zhName':'甲: 武装','icon':'/one.png'},
                                 {'id':'two','zhName':'乙','icon':'/two.png'},
                                 {'id':'three','zhName':'丙','icon':'/three.png'}]}]
        window = '<p>特殊招募开放时间：2027年1月3日04:00～2027年1月15日03:59</p>'
        html = ('<p>1．1 SSR妮姬“甲：武装”</p>'+window+
                '<p>1.2 SSR妮姬「乙」</p>'+window+
                '<p>1.3 SSR妮姬「丙」</p><p>加入普通招募</p><p>2.1 自选招募</p>'+window)
        news = [{'title':'更新公告','published_datetime':'2027-01-02','content':[{'children':[{'text':html}]}]}]
        self.assertEqual(list(c.nikke_cn(news,roster,NOW.replace(hour=3))),[])
        rows = list(c.nikke_cn(news,roster,NOW))
        self.assertEqual([row[:3] for row in rows],[('2027-01-03','甲：武装',c.BH+'/one.png'),
                                                  ('2027-01-03','乙',c.BH+'/two.png')])
        roster[0]['characters'].append({'id':'other','zhName':'乙','icon':'/other.png'})
        self.assertIsNone(list(c.nikke_cn(news,roster,NOW))[1][2])

    def test_blue_archive_cn_rollover_global_separate(self):
        students = {'1':{'Name':'甲','Id':1,'IsReleased':[True]}}
        post = {'title':'招募：甲','publishTime':(START-5*86400)*1000,
                'content':'<p>全新3★限定成员「甲」</p><p>招募时间12月31日维护结束后~1月10日13:59</p>'}
        rows = list(c.blue_cn({'data':{'rows':[post]}},students,NOW))
        self.assertEqual(rows[0][0],'2026-12-31')
        self.assertEqual(datetime.fromtimestamp(rows[0][3],c.CN).hour,14)
        cfg = {'Regions':[{'Name':'Global','CurrentGacha':[{'start':START,'end':START+60,'characters':[1]}]}]}
        self.assertEqual(list(source.blue_archive(cfg,lambda:students,NOW,'Global'))[0][0],'2027-01-03')

    def test_wiki_filters(self):
        html = ('<h2 id="已实装卡池">列表</h2><table class="wikitable"><tr>'
                '<td>2027/01/01 11:00~2027/01/19 11:59</td><td>赛马娘卡池</td><td>首发</td>'
                '<td><a title="简/【衣装】甲"><img src="a"></a></td></tr></table>')
        self.assertEqual(list(c.uma_cn(html,NOW))[0][1],'甲')
        self.assertFalse(list(c.uma_cn(html.replace('首发','复刻'),NOW)))
        timer = ('<div class="hundredOut"><span class="eventTimer" data-start="2027/01/01 09:00" '
                 'data-end="2027/01/08 09:00"></span><img alt="角色 甲 乙 立绘" src="a"></div>')
        self.assertEqual(list(c.pgr(timer,NOW))[0][1],'甲·乙')
        body = ('<div id="mw-content-text">10:00~15:00对以下港区 活动时间：2027年1月1日维护后~2027年1月8日维护'
                '◆限时建造◆<p><a title="甲"><img src="a"></a>海上传奇 1.2%</p><p>海上传奇 兑换</p></div>')
        self.assertEqual([r[1] for r in c.azur_notice(body,NOW)],['甲'])

    def test_honkai_versions_do_not_inherit_cn_deadline(self):
        cn = {'data':{'list':[{'sTitle':'10.0版本更新公告','sContent':'★全新协同者「甲」',
             'dtStartTime':'2026-12-01 11:00:00','sExt':json.dumps({'img_0':[{'url':ICON}]})},
             {'sTitle':'协同补给','sContent':'开放时间10.0版本更新后~2027年1月8日12:00','dtStartTime':'2026-12-01'}]}}
        international = {'data':{'list':[{'sTitle':'v10.0 Update Announcement','dtStartTime':'2027-01-02 11:00:00'}]}}
        self.assertIsNotNone(list(c.hi3(cn,None,NOW))[0][3])
        self.assertEqual(list(c.hi3(cn,international,NOW)),[('2027-01-02','甲',ICON,None)])

    def test_recover_new_pool_and_keep_it_when_source_is_stale(self):
        key = c.ARK
        current = {'feeds':{key:pickups.SEED[key]},'images':{}}
        icon = next(iter(pickups.SEED[key]['days'].values()))[0][1]
        with patch('builtins.print'), patch.object(pickups,'portrait',return_value=icon) as save:
            update = pickups.refresh(current,NOW,lambda _: c.history('arknights',[{'groups':[group()]}],NOW))
            self.assertEqual(update['feeds'][key]['days']['2027-01-03'],[['甲',icon,START+86400]])
            self.assertEqual(pickups.refresh(update,NOW,lambda _:[],force=True),update)
            save.assert_called_once()
            with patch.object(source,'download',return_value=json.dumps(update).encode()), patch('time.time',return_value=START):
                self.assertEqual(pickups.restore(current,'backup'),update)
