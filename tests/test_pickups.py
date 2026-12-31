from datetime import datetime, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

import pickup_sources as source
import pickups
import rank_io

NOW = datetime(2027,1,31,4,tzinfo=timezone.utc)
JONG = source.JONG
ICON = 'https://pamyun.com/avatar.jpg'


class PickupTests(unittest.TestCase):
    def test_frontend_rebuild_preserves_local_pickups(self):
        import static_build
        stamp = int(NOW.timestamp())
        days = {'2027-01-22':[['已归档角色','hj_su.png',stamp+86400]]}
        with tempfile.TemporaryDirectory() as folder, patch.object(pickups.time,'time',return_value=stamp), \
                patch.dict(static_build.os.environ,GITHUB_ACTIONS='false'), patch.object(source,'download') as get:
            path = Path(folder)/'pickups.json'
            path.write_bytes(rank_io.json_bytes({'feeds':{JONG:dict(checked=stamp,days=days)},'images':{}}))
            static_build.write_frontend(folder)
            self.assertIn('已归档角色',(Path(folder)/'index.html').read_text('utf-8'))
            self.assertIn('2027-01-22',json.loads(path.read_bytes())['feeds'][JONG]['days'])
            get.assert_not_called()

    def test_startup_retries_unavailable_backup_after_successful_poll(self):
        initial = {'feeds':{JONG:pickups.SEED[JONG]},'images':{}}
        current = {'feeds':{JONG:dict(pickups.SEED[JONG],checked=1)},'images':{}}
        with patch.object(pickups,'CURRENT',initial), \
                patch.object(pickups,'restore',side_effect=[initial,dict(current)]) as restore, \
                patch.object(pickups,'poll',return_value=current), \
                patch.object(pickups.time,'sleep',side_effect=[None,None,StopIteration]):
            with self.assertRaises(StopIteration):
                pickups.worker(lambda:None,'offline/')
            self.assertEqual(restore.call_count,2)

    def test_bad_portrait_isolated_and_older_mirror_fills_gaps(self):
        stamp = int(NOW.timestamp())
        bad = source.DREAMS
        state = {'feeds':{bad:pickups.SEED[bad],JONG:dict(pickups.SEED[JONG],checked=stamp)},'images':{}}
        valid = [['甲','hj_su.png',stamp+86400]]
        backup = {'feeds':{
            bad:dict(checked=stamp,days={'2027-01-22':valid,'2027-01-23':[['乙','bad.png',stamp]]}),
            JONG:dict(checked=stamp-1,days={'2027-01-22':valid})},'images':{}}
        with patch.object(source,'download',return_value=json.dumps(backup).encode()), \
                patch.object(pickups.time,'time',return_value=stamp):
            result = pickups.restore(state,'offline')
        self.assertEqual(result['feeds'][bad], state['feeds'][bad])
        self.assertEqual(result['feeds'][JONG]['days']['2027-01-22'],valid)
        self.assertEqual(result['feeds'][JONG]['checked'],stamp)
        self.assertNotIn('2027-01-22',state['feeds'][JONG]['days'])

    def test_hoyo_checks_character_history_date_and_debut(self):
        for game,_ in source.HOYO.values():
            heading,grade = ('S级代理人','S级代理人') if game=='zzz' else ('五星角色','5星角色')
            card = ('<div class="Gacha" data-upnum="1"><div class="Gacha-img">'
                    '<a title="角色甲"><img src="https://patchwiki.biligame.com/images/ys/thumb/a/b/a.png/45px-a.png"></a>'
                    '</div>UP版本：5.0上半 UP时间：2027/01/31</div>')
            timer = ('<div class="resp-tab-content">'+heading+card+card.replace('角色甲','角色乙')
                     +card.replace('角色甲','复刻').replace('upnum="1"','upnum="2"')
                     +'</div><div class="resp-tab-content">武器'+card.replace('角色甲','武器')+'</div>')
            table = ('<table><tr><th>时间</th><td>5.0版本更新后 ~ 2027/02/10 11:59</td></tr>'
                     '<tr><th>版本</th><td>5.0上半</td></tr><tr><th>'+grade+'</th>'
                     '<td><a title="角色甲"></a></td></tr></table>')
            history = table+table.replace('角色甲','角色乙')
            self.assertEqual(list(source.hoyo(timer,history,game,NOW.replace(hour=2))),[])
            rows = list(source.hoyo(timer,history,game,NOW))
            self.assertEqual([r[1] for r in rows],['角色甲','角色乙'])
            self.assertEqual(rows[0][2],'https://patchwiki.biligame.com/images/ys/a/b/a.png')
            self.assertEqual(rows[0][3],datetime(2027,2,10,4,tzinfo=timezone.utc).timestamp())
            with self.assertRaises(ValueError):
                list(source.hoyo(timer,history.replace('5.0版本更新后','2027/01/30 12:00'),game,NOW))

    def test_zenless_matches_first_s_agent_and_falls_back_to_bwiki(self):
        link = '<a href="/zzz-wiki/zh-cn/agents/alpha/">甲</a>'
        row = ('<tr><td>活动</td><td>'+link+'</td><td>乙</td>'
               '<td>3.4 版本更新后（2026-12-02）</td><td>2027-01-12 14:59（服务器时间）</td></tr>')
        html = ('<main><table><thead><tr><th>开启日期</th></tr></thead><tbody><tr><td>'+link+
                '</td><td>2</td><td>2026-12-02（3.4）、2027-01-20（3.5）</td></tr></tbody></table>'
                '<table><thead><tr><th>频段</th><th>S 级</th><th>A 级</th><th>开始</th><th>结束</th>'
                '</tr></thead><tbody>'+row+row.replace('/agents/','/w-engines/')+
                row.replace('2026-12-02','2027-01-20')+'</tbody></table></main>')
        catalog = '<img data-zzz-portrait="alpha" src="/media/zzz/live/alpha.webp">'
        self.assertEqual(list(source.zenless(html,catalog,NOW)),[
            ('2026-12-02','甲',source.ASTRA+'/media/zzz/live/alpha.webp',1799737200)])
        with patch.object(source,'download',side_effect=[ValueError('offline'),b'timer',b'history']), \
                patch.object(source,'hoyo',return_value=['backup']) as backup:
            self.assertEqual(source.reader(NOW,{})(source.ZZZ),['backup'])
            backup.assert_called_once_with('timer','history','zzz',NOW)

    def test_wuwa_roster_rerun_and_exact_start(self):
        def page(obj):
            text = '17:'+json.dumps(obj)+'\n'
            return ''.join('<script>self.__next_f.push('+json.dumps([1,s])+')</script>'
                           for s in [text[:24],text[24:]])
        char = dict(gid=1513,slug='lucielle',name='露希尔',rarity=5,
                    iconSrc={'url':'/api/character-icons/file/lucielle-icon.webp'})
        roster = page([char,dict(char,slug='denia',name='达妮娅',gid=1211)])
        event = dict(name='Aubade of Sands and Tears Lucielle Banner',startDate='2027-01-14 10:00',
                     endDate='2027-02-01 11:59:59',banner={'isBannerEvent':True})
        calendar = page({'banners':[event,dict(event,name='X Denia Banner',startDate='2027-01-01 11:00'),
                                     dict(event,name='X Lucielle Weapon Banner')]})
        start = datetime(2027,1,14,2,tzinfo=timezone.utc)
        self.assertEqual(list(source.wuwa(calendar,roster,start.replace(hour=1,minute=59))),[])
        rows = list(source.wuwa(calendar,roster,start))
        self.assertEqual(rows,[('2027-01-14','露希尔',source.TRACKER+char['iconSrc']['url'],
                                 datetime(2027,2,1,4,tzinfo=timezone.utc).timestamp())])
        key = source.WUWA
        state = {'feeds':{key:pickups.SEED[key]},'images':{}}
        with patch.object(source,'download',return_value=(Path(rank_io.BASE)/'up/hj_su.png').read_bytes()):
            updated = pickups.refresh(state,NOW,lambda _:rows)
        self.assertEqual(len(updated['images']),1)
        new = pickups.refresh(updated,NOW,lambda _:[('2027-01-31',*rows[0][1:])],force=True)
        self.assertEqual(updated,new)
        base = {'6450693428':[['2026-12-22','安娜','6450693428.png']]}
        merged, windows = pickups.timeline(base,new)
        self.assertEqual(merged['6450693428'][-1][1],'露希尔')
        self.assertEqual(windows[key][rows[0][0]],[rows[0][-1]])
        self.assertEqual(len(base['6450693428']),1)

    def test_arknights_excludes_reruns_and_normal_rotation(self):
        def row(banner):
            return (f'<tr><td>{banner}</td><td>2027-01-01 12:00~<br>2027-01-15 03:59</td>'
                    '<td><a title="角色"><img id="charicon" src="x"></a></td><td></td></tr>')
        html = ('<h2 id="限时寻访">限时寻访</h2><table class="wikitable"><tr><th>特定干员（6星）</th></tr>'
                +row('首发')+row('某池·复刻')+row('联合行动')+'</table><h2>常驻</h2>'+row('轮换'))
        self.assertEqual(list(source.arknights(html,NOW)),[('2027-01-01','角色','x',
                         int(datetime(2027,1,14,20,tzinfo=timezone.utc).timestamp()))])

    def test_blue_archive_jp_only(self):
        start = int(datetime(2027,1,2,16,tzinfo=timezone.utc).timestamp())
        config = {'Regions':[{'Name':'Global','CurrentGacha':[]},{'Name':'Jp','CurrentGacha':[
            {'start':start,'end':start+86400,'characters':[123]}]}]}
        students = {'123':{'Name':'测试','Id':123,'IsReleased':[True]}}
        items = list(source.blue_archive(config,lambda:students,NOW))
        self.assertEqual(items,[('2027-01-03','测试','https://schaledb.com/images/student/icon/123.webp',start+86400)])

    def test_mahjong_excludes_free_and_prediction_and_honors_official_time(self):
        def tr(title):
            return ('<tr><td>2026/12/29(火) 〜 2027/1/5(火)9:59</td>'
                    f'<td>{title}<img src="{ICON}"></td></tr>')
        html = ('<h2><span id="toc1">ガチャスケジュール</span></h2><table>'
                +tr('毎日無料ガチャ<br>PU：なし')+tr('ピックアップガチャ<br>PU：ラプラス・ダークネス')
                +tr('お正月ガチャ(響咲リオナ)<br>PU：初夢の続きを')
                +'</table><h2>予想</h2>'+tr('ピックアップガチャ<br>PU：予想外'))
        rows = list(source.mahjong(html,NOW))
        self.assertEqual([r[1] for r in rows],['ラプラス・ダークネス','響咲リオナ'])
        self.assertEqual(rows[0][-1],datetime(2027,1,5,3,tzinfo=timezone.utc).timestamp())

    def test_dreams_only_featured(self):
        row = ('<li><a href="/holodori/gachas#1270111">新ガチャ</a>（2027.01.11〜2027.01.21）'
               '<a href="/holodori/card/1">新衣装 AZKi</a></li>')
        rows = list(source.dreams(row+row.replace('#1','#2')+row.replace('新ガチャ','確定ガチャ'),
                                  NOW,{'AZKi':'holo_azki.png'}))
        self.assertEqual([r[:3] for r in rows],[('2027-01-11','AZKi','holo_azki.png')])

    def test_uma_uses_region_day_and_never_previews(self):
        banner = dict(start=int(datetime(2027,1,2,22,tzinfo=timezone.utc).timestamp()),
                      end=int(NOW.timestamp()),pickups=[[107102,7500,True],[109701,7500,False]])
        for region,expected in [('us','2027-01-02'),('kr','2027-01-03')]:
            rows = list(source.uma([banner,dict(banner,start=NOW.timestamp()+1)],
                                  {'107102':{}},region,NOW,{'1071':'目白雅丹'}))
            self.assertEqual([r[:2] for r in rows],[(expected,'目白雅丹')])

    def test_month_catchup_recovery_and_source_isolation(self):
        before = pickups.CURRENT
        dates = ['2027-01-05','2027-01-12','2027-01-19','2027-01-26']
        def read(key):
            if key != JONG:
                raise OSError('offline')
            return [(ds,'テスト',ICON,int(NOW.timestamp())+3600) for ds in dates]
        with patch.object(source,'download',return_value=(Path(rank_io.BASE)/'up/hj_su.png').read_bytes()):
            saved = pickups.refresh(before,NOW,read)
        self.assertEqual(len(saved['images']),1)
        self.assertEqual(saved['feeds'][source.DREAMS],before['feeds'][source.DREAMS])
        self.assertTrue(all(ds in saved['feeds'][JONG]['days'] for ds in dates))
        self.assertEqual(pickups.refresh(saved,NOW,lambda _:[],force=True),saved)
        self.assertNotIn(dates[0],before['feeds'][JONG]['days'])
        with patch.object(source,'download',return_value=json.dumps(saved).encode()), \
                patch.object(pickups.time,'time',return_value=NOW.timestamp()):
            restored = pickups.restore(before,'offline')
        self.assertEqual(restored,saved)
        for personal in (False,True):
            html = rank_io.render_index(personal=personal,pickup_state=restored)
            self.assertIn(next(iter(saved['images'])),html)
            self.assertIn('2027-01-26',html)
        with patch.object(source,'download',return_value=b'{}'):
            self.assertEqual(pickups.restore(saved,'offline'),saved)

    def test_active_portrait_replaced_at_same_url(self):
        state = {'feeds':{JONG:pickups.SEED[JONG]},'images':{}}
        stamp = int(NOW.timestamp())
        rows = [('2027-01-30','甲',ICON,stamp+86400)]
        def poll(old, hour, blob):
            with patch.object(source, 'download', return_value=blob) as download:
                new = pickups.refresh(old, NOW.replace(hour=hour), lambda _:rows)
                download.assert_called_once_with(ICON, 2_000_000)
                return new
        first = poll(state, 4, (rank_io.BASE/'up/hj_su.png').read_bytes())
        replacement = (rank_io.BASE/'up/hj_laplus.png').read_bytes()
        second = poll(first, 7, replacement)
        self.assertTrue(first['images'].keys().isdisjoint(second['images']))
        self.assertEqual(len(second['images']), 1)
        self.assertNotEqual(rank_io.pickup_view(first)['version'], rank_io.pickup_view(second)['version'])
        for hour, blob in [(10, replacement), (13, b'broken')]:
            checked = poll(second, hour, blob)
            self.assertEqual(checked['images'], second['images'])
            self.assertEqual(rank_io.pickup_view(checked), rank_io.pickup_view(second))
            self.assertGreater(checked['feeds'][JONG]['checked'], second['feeds'][JONG]['checked'])
            second = checked
        rows.append(('2027-01-29','乙',ICON,stamp-1))
        with patch.object(source, 'download', return_value=(rank_io.BASE/'up/hj_su.png').read_bytes()):
            shared = pickups.refresh(state, NOW, lambda _:rows)
        updated = poll(shared, 7, replacement)
        self.assertEqual(updated['images'], {**first['images'], **second['images']})
        self.assertEqual(updated['feeds'][JONG]['days']['2027-01-29'],
                         shared['feeds'][JONG]['days']['2027-01-29'])

    def test_image_failure_and_poll_interval(self):
        invalid = [('2027-01-07','A','https://invalid.example/x',int(NOW.timestamp()))]
        self.assertEqual(pickups.refresh(pickups.CURRENT,NOW,lambda _:invalid),pickups.CURRENT)
        state = {'feeds':{JONG:dict(pickups.SEED[JONG],checked=int(NOW.timestamp()))},'images':{}}
        with patch.object(source,'download') as get:
            self.assertEqual(pickups.refresh(state,NOW,source.reader(NOW,{})),state)
            get.assert_not_called()
