"""Public banner schedules. Each row is (local day, name, icon, exclusive end in UTC seconds)."""
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
import re
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from urllib3.util.retry import Retry

JST = timezone(timedelta(hours=9))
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
           BLUE:'https://schaledb.com/data/config.json',
           **{UMA+'/'+r: TORA+'/umamusume/gacha' for r in REGIONS}}


def download(url, limit=5_000_000):
    with requests.Session() as s:
        retry = Retry(total=2, backoff_factor=1, status_forcelist=(502,503,504),
                      respect_retry_after_header=False)
        s.mount('https://', requests.adapters.HTTPAdapter(max_retries=retry))
        with s.get(url, stream=True, allow_redirects=False, timeout=(5,15)) as response:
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


def blue_archive(config, students, now):
    jp = next(r for r in config['Regions'] if r['Name']=='Jp')
    for banner in jp['CurrentGacha']:
        if banner['start']>now.timestamp():
            continue
        day = datetime.fromtimestamp(banner['start'],JST).date().isoformat()
        for cid in banner['characters']:
            student = students()[str(cid)]
            if student['Id']!=cid or not student['IsReleased'][0]:
                raise ValueError('unknown student')
            url = f'https://schaledb.com/images/student/icon/{cid}.webp'
            yield day,student['Name'],url,banner['end']


def reader(now, timelines):
    # Share the catalog and manifest only within this poll.
    @lru_cache(None)
    def data(url):
        return json.loads(download(url))

    def game_file(key):
        version = data(TORA+'/data/manifests/umamusume.json')[key]
        if not re.fullmatch('[0-9a-f]{8,64}',version):
            raise ValueError('unexpected manifest')
        return data(f'{TORA}/data/umamusume/{key}.{version}.json')

    def read(key):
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
