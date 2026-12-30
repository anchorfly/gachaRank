"""Public banner schedules. Each row is (local day, name, icon, exclusive end in UTC seconds)."""
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
import re
import time
from urllib.parse import urlsplit

import requests
import cloud_banners
from bs4 import BeautifulSoup
from urllib3.util.retry import Retry

JST = timezone(timedelta(hours=9))
BEIJING = timezone(timedelta(hours=8))
HOYO = {'1467190251/all':('ys','往期祈愿'), '1523037824/all':('sr','历史跃迁'),
        '1606359076/all':('zzz','往期调频')}
BWIKI = 'https://wiki.biligame.com/'
ZZZ = '1606359076/all'
ZZZ_HISTORY = 'https://yuanaruru.com/zzz-wiki/zh-cn/banners/'
ASTRA = 'https://astravoy.net'
ZZZ_ICONS = ASTRA+'/zh-Hans/zzz/signal-search/history'
WUWA = '6450693428/all'
TRACKER = 'https://wuwatracker.com'
JONG = '6762111285/jp'
DREAMS = '6756641135/jp'
UMA = '1544031895'
ARK = '1454663939/cn'
BLUE = '6447541184/jp'
JONG_URL = 'https://pamyun.com/holo-mahjong/gacha/'
DREAMS_URL = 'https://spica.wiki/holodori/gachas'
TORA = 'https://gametora.com'
REGIONS = {'jp':'', 'kr':'ko/', 'us':'en/'}
SOURCES = {JONG: JONG_URL, DREAMS: DREAMS_URL, ARK:'https://prts.wiki/w/卡池一览',
           **cloud_banners.SOURCES,
           **{key: BWIKI+game+'/卡池计时器' for key,(game,_) in HOYO.items()},
           WUWA: TRACKER+'/zh-CN/timeline',
           BLUE:'https://schaledb.com/data/config.json',
           **{UMA+'/'+r: TORA+'/umamusume/gacha' for r in REGIONS}}


_next_wiki_request = 0


def download(url, limit=5_000_000, *, form=None):
    # One serial polling worker per process. Pace BWIKI even across games.
    global _next_wiki_request
    if url.startswith(BWIKI):
        time.sleep(max(0, _next_wiki_request-time.monotonic()))
        _next_wiki_request = time.monotonic()+3
    with requests.Session() as s:
        if urlsplit(url).hostname in ('bannerhistory.app','assets.bannerhistory.app'):
            s.headers['User-Agent'] = 'GachaRank/1.0 (+https://github.com/anchorfly/gachaRank)'
        retry = Retry(total=2, backoff_factor=1, status_forcelist=(502,503,504),
                      respect_retry_after_header=False)
        s.mount('https://', requests.adapters.HTTPAdapter(max_retries=retry))
        if form is not None:
            if url!=cloud_banners.SOURCES[cloud_banners.NIK+'/cn']:
                raise ValueError('unexpected news endpoint')
            s.headers['Referer']='https://nikke.qq.com/news-list.html'
        with s.request('GET' if form is None else 'POST',url,data=form,stream=True,allow_redirects=False,timeout=(5,15)) as response:
            if response.status_code in (403,429):
                raise PermissionError(f'{urlsplit(url).hostname} returned {response.status_code}')
            if response.status_code != 200:
                raise ValueError(f'{urlsplit(url).hostname} returned {response.status_code}')
            data = bytearray()
            for block in response.iter_content(65536):
                data.extend(block)
                if len(data) > limit:
                    raise ValueError('oversize response')
            return bytes(data)


def mahjong(html, now):
    page = BeautifulSoup(html, 'html.parser')
    section = page.find(id='toc1').find_parent('h2')
    if 'ガチャスケジュール' not in section.get_text():
        raise ValueError('unexpected schedule')
    for tr in section.find_all_next(['tr','h2']):
        if tr.name == 'h2':
            break  # The next section contains predictions.
        cells = tr.find_all('td')
        if len(cells) != 2:
            continue
        title = cells[1].get_text(' ', strip=True)
        if 'PU：' not in title or re.search(r'PU：\s*なし|予想', title):
            continue
        text = re.sub(r'\s+', '', cells[0].get_text())
        m = re.fullmatch(r'(\d{4}/\d+/\d+)\(.\)[〜～](?:(\d{4})/)?(\d+)/(\d+)\(.\)(\d+):(\d\d)', text)
        if not m:
            raise ValueError('unrecognized mahjong date')
        start = datetime.strptime(m[1], '%Y/%m/%d').date()
        month, day, hour, minute = map(int, m.groups()[2:])
        end = datetime(int(m[2] or start.year + (month < start.month)),month,day,hour,minute,tzinfo=JST)
        if start > now.astimezone(JST).date():
            continue
        special = re.search(r'ガチャ[（(]([^）)]+)[）)]', title)
        images = cells[1].find_all('img')
        if len(images) != 1:
            raise ValueError('ambiguous mahjong portrait')
        name = special[1] if special else title.split('PU：')[1].strip()
        # Official correction https://x.com/hololivemahjong/status/2137836475907740060
        if start == date(2026,12,29) and name == 'ラプラス・ダークネス':
            end = datetime(2027,1,5,11,59,tzinfo=JST)
        yield start.isoformat(), name, images[0]['src'], int(end.timestamp())+60


def dreams(html, now, portraits):
    for link in BeautifulSoup(html,'html.parser').select('li a[href^="/holodori/gachas#1"]'):
        if not re.fullmatch(r'/holodori/gachas#1\d{6}', link['href']):
            continue
        if re.search('選べる|確定|無料',link.get_text()):
            continue
        li = link.find_parent('li')
        span = re.search(r'(\d{4}\.\d\d\.\d\d)〜(\d{4}\.\d\d\.\d\d)', li.get_text())
        start, end = [datetime.strptime(s,'%Y.%m.%d').replace(tzinfo=JST) for s in span.groups()]
        if start > now:
            continue
        for card in li.select('a[href^="/holodori/card/"]'):
            name = card.get_text(strip=True).rsplit(' ',1)[-1]
            # This calendar is day-precision. A new banner supersedes the old one.
            yield start.date().isoformat(), name, portraits.get(name), int((end+timedelta(days=1)).timestamp())


def uma(banners, cards, region, now, names):
    zone = timezone.utc if region == 'us' else JST
    for pool in banners:
        if pool['start'] > now.timestamp():
            continue
        day = datetime.fromtimestamp(pool['start'],zone).date().isoformat()
        for cid, rate, new in pool['pickups']:
            if not new or rate < 7500:
                continue
            cid = str(cid)
            if not re.fullmatch(r'\d{6}',cid):
                raise ValueError('invalid card')
            card = cards[cid]
            name = names.get(cid[:4]) or card.get('name_tw') or card['name_jp']
            yield day, name, f'{TORA}/images/umamusume/characters/thumb/chara_stand_{cid[:4]}_{cid}.png', pool['end']+1


def arknights(html, now):
    # Only the time-limited table. Other tables contain permanent double rate-ups.
    section = html.split('id="限时寻访"',1)[1].split('</h2>',1)[1].split('<h2',1)[0]
    table = BeautifulSoup(section,'html.parser').select_one('table.wikitable')
    if '特定干员（6星）' not in table.find('tr').get_text():
        raise ValueError('unexpected recruitment columns')
    bj = timezone(timedelta(hours=8))
    for row in table.find_all('tr'):
        cells = row.find_all('td',recursive=False)
        if len(cells)!=4 or re.search('复刻|联合行动|甄选|卫戍|跨年',cells[0].get_text()):
            continue
        dates = re.findall(r'\d{4}-\d\d-\d\d \d\d:\d\d',cells[1].get_text())
        if len(dates)!=2 or dates[0]<'2026-01-01':
            continue
        start,end = [datetime.fromisoformat(t).replace(tzinfo=bj) for t in dates]
        icons = cells[2].select('img[id="charicon"]')
        if start>now or not 1<=len(icons)<=2:
            continue
        for icon in icons:
            yield start.date().isoformat(),icon.find_parent('a')['title'],icon['src'],int(end.timestamp())+60


def blue_archive(config, students, now, region='Jp'):
    spec = next(r for r in config['Regions'] if r['Name']==region)
    for banner in spec['CurrentGacha']:
        if banner['start']>now.timestamp():
            continue
        day = datetime.fromtimestamp(banner['start'],JST if region=='Jp' else BEIJING).date().isoformat()
        for cid in banner['characters']:
            student = students()[str(cid)]
            if student['Id']!=cid or not student['IsReleased'][0]:
                raise ValueError('unknown student')
            url = f'https://schaledb.com/images/student/icon/{cid}.webp'
            yield day,student['Name'],url,banner['end']


def hoyo(timer, history, game, now):
    """Match first appearances against the character banner, not its paired weapon."""
    tab = BeautifulSoup(timer,'html.parser').select_one('.resp-tab-content')
    heading, grade = ('S级代理人','S级代理人') if game=='zzz' else ('五星角色','5星角色')
    if not tab or not tab.get_text(strip=True).startswith(heading):
        raise ValueError('missing character timer')
    periods = {}
    for th in BeautifulSoup(history,'html.parser').find_all('th',string=re.compile(r'^\s*'+grade+r'\s*$')):
        table = th.find_parent('table')
        fields = {row.th.get_text(strip=True):row.td.get_text(strip=True)
                  for row in table.find_all('tr') if row.th and row.td}
        if '版本' not in fields or '时间' not in fields:
            continue
        for link in th.find_parent('tr').select('td a[title]'):
            periods[fields['版本'],link['title']] = fields['时间']
    for card in tab.select('.Gacha[data-upnum="1"]'):
        link = card.select_one('.Gacha-img a[title]')
        info = card.get_text(' ',strip=True)
        match = re.search(r'UP版本：\s*(\S+)\s*UP时间：\s*(\d{4}/\d\d/\d\d)',info)
        if not match or not link or match[2]<'2026/12/01':
            continue
        version, day = match.groups()
        name = link['title']
        if day.replace('/','-') > now.astimezone(BEIJING).date().isoformat():
            continue
        period = periods.get((version,name),'')
        bounds = re.split(r'\s*[~～]\s*',period)
        if len(bounds)!=2:
            raise ValueError('missing banner period for '+name)
        start, end = bounds
        if start == version.removesuffix('上半')+'版本更新后' or start.startswith(day+' 06:00'):
            # A maintenance start isn't a playable banner. Wait for the normal reopening.
            start = day+' 11:00'
        if not start.startswith(day+' '):
            raise ValueError('conflicting banner dates for '+name)
        if datetime.fromisoformat(start.replace('/','-')).replace(tzinfo=BEIJING) > now:
            continue
        stop = datetime.fromisoformat(end.replace('/','-')).replace(tzinfo=BEIJING)
        extra = 1 if stop.second==59 else 60 if stop.minute==59 else 0
        url = re.sub(r'/thumb/(.+?\.png)/[^/]+$',r'/\1',link.img['src'])
        yield day.replace('/','-'),name,url,int(stop.timestamp())+extra


def zenless(history, catalog, now):
    """Match debut dates to S-rank agent channels. Engines use separate links."""
    tables = BeautifulSoup(history,'html.parser').select('main table')
    if not tables or '开启日期' not in tables[0].get_text():
        raise ValueError('missing agent debut table')
    debuts = {}
    for row in tables[0].select('tbody tr'):
        cells = row.find_all('td')
        agent = row.select_one('a[href^="/zzz-wiki/zh-cn/agents/"]')
        if agent and len(cells)==3:
            day = re.search(r'\d{4}-\d\d-\d\d',cells[2].get_text())
            if day:
                debuts[agent['href']] = day[0]
    images = {img['data-zzz-portrait']:img['src'] for img in
              BeautifulSoup(catalog,'html.parser').select('img[data-zzz-portrait][src]')}
    for table in tables[1:]:
        if [c.get_text(strip=True) for c in table.select('thead th')] != ['频段','S 级','A 级','开始','结束']:
            continue
        for row in table.select('tbody tr'):
            cells = row.find_all('td')
            if len(cells)!=5:
                continue
            agent = cells[1].select_one('a[href^="/zzz-wiki/zh-cn/agents/"]')
            if not agent:
                continue
            day = debuts[agent['href']]
            start = cells[3].get_text(strip=True)
            if day < '2026-12-02' or day not in start:
                continue
            def local(stamp):
                return datetime.fromisoformat(stamp.split('（')[0]).replace(tzinfo=BEIJING)
            if local(day+' 11:00' if '版本更新后' in start else start)>now:
                continue
            end = local(cells[4].get_text(strip=True))
            path = images[agent['href'].rstrip('/').split('/')[-1]]
            if not path.startswith('/media/zzz/'):
                raise ValueError('invalid agent portrait')
            yield day,agent.get_text(strip=True),ASTRA+path,int(end.timestamp())+60


# Five-star roster before the 4.0 debut. The tracker also lists reruns without a flag.
WUWA_PRIOR = {1104,1105,1107,1108,1109,1110,1203,1205,1206,1207,1208,1209,1210,1211,1212,
              1301,1302,1304,1305,1306,1308,1310,1311,1312,1404,1405,1406,1407,1409,1410,
              1411,1412,1413,1501,1503,1505,1506,1507,1508,1509,1510,1511,1512,1603,1604,
              1606,1607,1608,1610}


def tracker_records(html):
    """Read the embedded JSON only. Next can split one record across several scripts."""
    parts = []
    for script in BeautifulSoup(html,'html.parser').find_all('script'):
        text = (script.string or '').strip()
        if text.startswith('self.__next_f.push([1,'):
            parts.append(json.loads(text[text.index('['):text.rindex(']')+1])[1])
    for line in ''.join(parts).splitlines():
        value = line.partition(':')[2]
        if (value.startswith('{') and '"banners":' in value) or (value.startswith('[{') and '"gid":' in value):
            yield json.loads(value)


def wuwa(calendar, catalog, now):
    banners = next(x['banners'] for x in tracker_records(calendar) if isinstance(x,dict))
    roster = next(x for x in tracker_records(catalog) if isinstance(x,list) and x and 'gid' in x[0])
    characters = {c['slug']:c for c in roster if c['rarity']==5}
    seen = set()
    matched = False
    for b in sorted(banners,key=lambda b:b['startDate']):
        if not b['banner']['isBannerEvent'] or b['name'].endswith(' Weapon Banner'):
            continue
        start, end = (datetime.fromisoformat(b[k]).replace(tzinfo=BEIJING) for k in ('startDate','endDate'))
        if start>now:
            continue
        title = b['name'].removesuffix(' Banner').lower().replace(' ','-')
        matches = [c for slug,c in characters.items() if title.endswith('-'+slug) or title==slug]
        if len(matches)!=1 or not b['name'].endswith(' Banner'):
            raise ValueError('unmatched resonator: '+b['name'])
        matched = True
        c = matches[0]
        if c['gid'] in WUWA_PRIOR or c['gid'] in seen:
            continue
        seen.add(c['gid'])
        path = c['iconSrc']['url']
        if not path.startswith('/api/character-icons/file/'):
            raise ValueError('unknown resonator image')
        yield start.date().isoformat(),c['name'],TRACKER+path,int(end.timestamp())+1
    if not matched:
        raise ValueError('no released character banners')


def reader(now, timelines):
    # Share the catalog and manifest only within this poll.
    @lru_cache(None)
    def data(url):
        return json.loads(download(url))

    additional = cloud_banners.reader(now,download,blue_archive,data)

    def game_file(key):
        version = data(TORA+'/data/manifests/umamusume.json')[key]
        if not re.fullmatch('[0-9a-f]{8,64}',version):
            raise ValueError('unexpected manifest')
        return data(f'{TORA}/data/umamusume/{key}.{version}.json')

    def read(key):
        if key in cloud_banners.SOURCES:
            return additional(key)
        if key == ZZZ:
            try:
                rows = list(zenless(download(ZZZ_HISTORY).decode(),download(ZZZ_ICONS).decode(),now))
                if rows:
                    return rows
            except (ValueError, KeyError, requests.RequestException) as exc:
                print('[UP] ZZZ switching to BWIKI:',type(exc).__name__,flush=True)
        if key in HOYO:
            game, page = HOYO[key]
            return hoyo(download(SOURCES[key]).decode(),download(BWIKI+game+'/'+page).decode(),game,now)
        if key == WUWA:
            # Only a validated calendar containing exclusively old characters may report no debut.
            return list(wuwa(download(SOURCES[key]).decode(),download(TRACKER+'/zh-CN/characters').decode(),now)) or None
        if key == ARK:
            return arknights(download(SOURCES[key]).decode(),now)
        if key == BLUE:
            return blue_archive(data(SOURCES[key]),lambda:data('https://schaledb.com/data/cn/students.min.json'),now)
        if key == JONG:
            return mahjong(download(JONG_URL).decode(),now)
        if key == DREAMS:
            icons = {name:icon for _,names,*files in timelines[DREAMS.split('/')[0]]['jp']
                     for name,icon in zip(names.split(' / '),files)}
            html = download(DREAMS_URL).decode()
            rows = list(dreams(html,now,icons))
            if any(not row[2] for row in rows):
                official = BeautifulSoup(download('https://hololive-dreams.com/').decode(),'html.parser')
                for img in official.select('img.Holomem__thumb[alt][src]'):
                    icons.setdefault(img['alt'],img['src'])
                rows = list(dreams(html,now,icons))
            return rows
        region = key.split('/')[1]
        names = {img[4:8]:names.split(' / ')[i] for rows in timelines[UMA].values()
                 for _,names,*files in rows for i,img in enumerate(files)
                 if img.startswith('uma_') and i < len(names.split(' / '))}
        cards = {str(c['card_id']):c for c in game_file('character-cards')}
        return uma(game_file(REGIONS[region]+'gacha/char-standard'),cards,region,now,names)
    return read
