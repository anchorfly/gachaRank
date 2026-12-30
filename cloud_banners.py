"""Other CN and overseas calendars. All external requests go through pickup_sources.download."""
from datetime import datetime, timedelta, timezone
import json
import os
import re
import shutil
import subprocess
import tempfile
from urllib.parse import unquote
from functools import lru_cache

from bs4 import BeautifulSoup

CN = timezone(timedelta(hours=8))
BH = 'https://bannerhistory.app'
END = '6753859465/all'
NTE = '6514281568'
ARK = '1454663939/default'
NIK = '6467825646'
BA = '6447541184'
UMA = '1544031895/cn'
PGR = '1461695441/all'
AZ = '1170457573/all'
HI = '1143402987'
GF = '1590274853'
WIKI = 'https://wiki.biligame.com'
CALENDARS = {
    END:'endfield', NTE+'/default':'nte', ARK:'arknights', NIK+'/default':'nikke',
    GF+'/cn':'gf2-cn', GF+'/default':'gf2', '1611712418/cn':'re1999-cn',
    '1611712418/default':'re1999', '6754017631/all':'azur', '6758292180/all':'silverpalace',
}
SOURCES = {k:f'{BH}/zh/{slug}-pickup-history' for k,slug in CALENDARS.items()}
SOURCES.update({
    NIK+'/cn':'https://comm.ams.game.qq.com/ide/',
    NTE+'/cn':'https://gachage.win/zh/nte/banners/',
    UMA:WIKI+'/umamusume/简中卡池',
    PGR:WIKI+'/zspms/首页',
    AZ:WIKI+'/blhx/首页',
    BA+'/cn':'https://bluearchive-cn.com/api/news/list?pageIndex=1&pageNum=60&type=',
    BA+'/default':'https://schaledb.com/data/config.json',
    HI+'/cn':'https://act-api-takumi-static.mihoyo.com/content_v2_user/app/b9d5f96cd69047eb/getContentList?iPage=1&iPageSize=100&iChanId=693&sLangKey=zh-cn',
    HI+'/default':'https://sg-public-api-static.hoyoverse.com/content_v2_user/app/5fcd2aa439ca4aea/getContentList?iPage=1&iPageSize=6&iChanId=514&sLangKey=en-us',
})
HOSTS = {'assets.bannerhistory.app','bannerhistory.app','img.gachage.win','fastcdn.mihoyo.com',
         'fastcdn.hoyoverse.com','webcnstatic.yostar.net'}


def page(html):
    return BeautifulSoup(html,'html.parser')


def embedded(html, field):
    # Read Next's serialized data only, without running any page scripts.
    pieces = []
    for script in page(html).find_all('script'):
        text = (script.string or '').strip()
        if text.startswith('self.__next_f.push([1,'):
            pieces.append(json.loads(text[text.index('['):text.rindex(']')+1])[1])
    value = ''.join(pieces).partition('"'+field+'":')[2]
    rows, _ = json.JSONDecoder().raw_decode(value)
    if not isinstance(rows,list) or not rows:
        raise ValueError('empty calendar')
    return rows


def period(group, now):
    start = group['startAt']
    if not start or start > now.timestamp()*1000 or group.get('estimated'):
        return None
    day = group['start']
    if day<'2026-11-01' or day>now.astimezone(CN).date().isoformat():
        return None
    end = group['endAt']
    if end is not None:
        if end<=start:
            raise ValueError('inverted period')
        end = end//1000
        end += 1 if end%60==59 else 60 if end%3600==3540 else 0
    return day,end


def history(slug, rows, now, endfield=None):
    for row in rows:
        for g in row['groups']:
            if 'new' not in g['kinds'] and not (slug=='endfield' and 'rerun' in g['kinds']):
                continue
            if slug=='arknights' and 'event' not in g['kinds']:
                continue
            span = period(g,now)
            if not span:
                continue
            for actor in g['members']:
                name = actor['name']['zh'] or actor['name']['en']
                if slug=='gf2':
                    name = actor['name']['en']
                end = span[1]
                if slug=='endfield' and end is None and endfield:
                    end = endfield().get((span[0],actor['name']['en']))
                yield span[0],name,actor['icon'],end


def endfield_times(html):
    js = page(html).select_one('script#banners-timeline-data')
    result = {}
    for row in json.loads(js.string)['rows']:
        if row['kind']!='char' or not row['time'].get('end'):
            continue
        start,end = (datetime.fromisoformat(row['time'][k][0]) for k in ('start','end'))
        for unit in row['units']:
            result[start.astimezone(CN).date().isoformat(),unit['name']] = int(end.timestamp())
    return result


def nte_cn(html, overseas, now):
    # Never shift an overseas date by an assumed number of days. Only reuse matching portraits.
    portraits = {m['name']['zh']:m['icon'] for r in overseas for g in r['groups'] for m in g['members']}
    for article in page(html).select('.banner-card'):
        if '限定角色' not in article.get_text() or '预测' in article.get_text():
            continue
        match = re.search(r'(\d{4}-\d\d-\d\d) ~ (\d{4}-\d\d-\d\d)',article.get_text())
        if not match or match[1]<'2026-11-01':
            continue
        start = datetime.fromisoformat(match[1]).replace(hour=11,tzinfo=CN)
        if start>now:
            continue
        end = datetime.fromisoformat(match[2]).replace(hour=6,tzinfo=CN)
        members = {a.get_text(strip=True):a.img['src'] for a in article.select('a.member') if a.img}
        label = article.h3.get_text(strip=True)
        name = label.split('·')[-1].split('/')[0].strip() if '·' in label else next(iter(members),'')
        if not name or '复刻' in name or '返场' in name:
            continue
        yield match[1], name, members.get(name) or portraits.get(name), int(end.timestamp())


def nikke(rows, now):
    for i,row in enumerate(rows):
        for group in row['groups']:
            if group['runKind']!='original':
                continue
            span = period(group,now)
            if not span:
                continue
            for hero in group['characters']:
                if isinstance(hero,str):
                    ref = re.fullmatch(r'\$\w+:[\w:]+:pickups:(\d+):characters:(\d+)',hero)
                    if not ref or int(ref[1])!=i:
                        raise ValueError('unknown NIKKE character reference')
                    hero = row['characters'][int(ref[2])]
                url = hero['icon']
                name = NIK_NAMES.get(hero['id'],hero['zhName'] or hero['enName'])
                yield span[0],name,BH+url if url.startswith('/') else url,span[1]


NIK_NAMES = {'Snow_White_Heavy_Arms':'白雪公主：重型武装','Ade_Agent_Bunny':'爱德：特工兔女郎'}


def nikke_cn(articles, roster, now):
    icons = {}
    for item in roster:
        for hero in item['characters']:
            name = NIK_NAMES.get(hero['id'],hero['zhName'])
            url = hero['icon']
            icons[name] = BH+url if url.startswith('/') else url
    for post in articles:
        if '更新公告' not in post['title'] or post['published_datetime'][:10]<'2026-11-01':
            continue
        html = ''.join(child.get('text','') for block in post['content'] for child in block.get('children',[]))
        text = '\n'.join(re.sub(r'\s+','',p.text) for p in page(html).find_all('p'))
        maintenance = re.search(r'预计维护时间[：:].*?[~～至](?:\d+年)?\d+月\d+日(\d+:\d\d)',text)
        for section in re.split(r'(?m)^(?=\d+\.\d+SSR妮姬「)',text):
            hero = re.match(r'\d+\.\d+SSR妮姬「(.+?)」',section)
            if not hero or '复刻' in section[:105]:
                continue
            span = re.search(r'(?:特殊|限时)招募开放时间[：:](\d+年\d+月\d+日)(更新维护结束后|维护结束后|\d+:\d\d)[～~至](\d+年\d+月\d+日\d+:\d\d)',section)
            if not span:
                continue
            clock = span[2] if ':' in span[2] else maintenance[1]
            start,end = (datetime.strptime(t,'%Y年%m月%d日%H:%M').replace(tzinfo=CN)
                         for t in (span[1]+clock,span[3]))
            if start<=now:
                yield start.date().isoformat(),hero[1],icons.get(hero[1]),int(end.timestamp())+60


def local(value):
    return datetime.strptime(value,'%Y/%m/%d %H:%M').replace(tzinfo=CN)


def full_icon(url):
    return re.sub(r'/thumb/(.+?\.(?:png|jpg|webp))/[^/]+$',r'/\1',url)


def uma_cn(html, now):
    section = html.split('id="已实装卡池"',1)[1].split('<h2',1)[0]
    table = page(section).select_one('table.wikitable')
    for tr in table.select('tr'):
        cells = tr.find_all('td',recursive=False)
        if len(cells)!=4 or '赛马娘卡池' not in cells[1].text or '复刻' in cells[2].text:
            continue
        dates = re.findall(r'\d{4}/\d+/\d+ \d+:\d\d',cells[0].text)
        if len(dates)!=2 or dates[0]<'2026/11':
            continue
        start,end = sorted(map(local,dates))
        if start>now:
            continue
        for a in cells[3].select('a[title^="简/"]'):
            if a.img:
                yield start.date().isoformat(),a['title'].split('】')[-1],full_icon(a.img['src']),int(end.timestamp())+60


def pgr(html,now):
    for block in page(html).select('.hundredOut'):
        timer = block.select_one('.eventTimer[data-start][data-end]')
        if not timer:
            continue
        start,end = (local(timer['data-'+k]) for k in ('start','end'))
        if start>now:
            continue
        for img in block.select('img[alt*="立绘"]'):
            name = re.sub(r'^角色\s*|\s*立绘.*$','',img['alt']).strip().replace(' ','·')
            if '·' in name and len(set(name.split('·')))==1:
                name=name.split('·')[0]
            yield start.date().isoformat(),name,img['src'],int(end.timestamp())


def blue_cn(news, students, now):
    names = {s['Name']:s['Id'] for s in students.values()}
    for post in news['data']['rows']:
        if '招募：' not in post['title']:
            continue
        text = ''.join(page(post['content']).stripped_strings).replace(' ','')
        hero = re.search(r'全新3★(?:限定)?成员[“"「]([^”"」]+)',text)
        if not hero:
            continue
        dates = re.search(r'招募时间(\d+)月(\d+)日(维护结束后|\d+:\d\d)[~～](?:\d+年)?(\d+)月(\d+)日(\d+:\d\d)',text)
        if not dates:
            raise ValueError('unknown recruitment time')
        posted = datetime.fromtimestamp(post['publishTime']/1000,CN)
        year = posted.year + (posted.month==12 and dates[1]=='1')
        start = local(f'{year}/{dates[1]}/{dates[2]} '+dates[3].replace('维护结束后','14:00'))
        if start>now:
            continue
        end = local(f'{year+(int(dates[4])<start.month)}/{dates[4]}/{dates[5]} {dates[6]}')
        name = hero[1]
        cid = names[name]
        yield start.date().isoformat(),name,f'https://schaledb.com/images/student/icon/{cid}.webp',int(end.timestamp())+60


def azur_notice(html, now):
    body = page(html).select_one('#mw-content-text')
    text = re.sub(r'\s+','',body.get_text())
    if '◆限时建造◆' not in text or '海上传奇' not in text:
        return
    # Only the UR ship with an explicit construction rate, never the exchange/shop reward.
    before, after = text.split('◆限时建造◆',1)
    span = re.search(r'活动时间[：:]?(\d{4}年\d+月\d+日)维护后[~～](\d{4}年\d+月\d+日)维护',before)
    maintenance = re.search(r'(\d+):\d\d[~～](\d+):(\d\d)对以下港区',before)
    for p in body.select('p'):
        if not re.search(r'海上传奇\s*\d+\.?\d*%',p.get_text()):
            continue
        if not span or not maintenance:
            raise ValueError('missing construction window')
        start,end = (datetime.strptime(x,'%Y年%m月%d日').replace(tzinfo=CN) for x in span.groups())
        start = start.replace(hour=int(maintenance[2]),minute=int(maintenance[3]))
        end = end.replace(hour=int(maintenance[1]))
        if start<=now:
            a = p.select_one('a[title]')
            yield start.date().isoformat(),a['title'],full_icon(a.img['src']),int(end.timestamp())


def azur(index, get, now):
    links = {a['title']:unquote(a['href']) for a in page(index).select('#mw-content-text a[title$="港区改建"]')
             if a['href'].startswith('/blhx/') and re.fullmatch(r'\d{4}年\d+月\d+日\d+:\d\d港区改建',a['title'])}
    for title in sorted(links,key=lambda x:datetime.strptime(x[:x.index('日')+1],'%Y年%m月%d日'),reverse=True)[:4]:
        found = list(azur_notice(get(WIKI+links[title]),now))
        if found:
            return found
    if len(links)<2:
        raise ValueError('no maintenance archive')
    return None


def hi3(cn, global_updates, now):
    # Both editions announce the same new battlesuit / AstralOp, but release on different dates.
    versions = {}
    stops = {}
    for item in cn['data']['list']:
        title = item['sTitle']
        text = re.sub(r'\s+','',page(item['sContent']).get_text())
        release = re.search(r'(\d+\.\d+)版本更新公告',title)
        if release:
            role = re.search(r'★全新(?:协同者|[^★「]{0,12}S级角色)[—：:]*「([^」]+)」',text)
            if not role:
                continue
            ext = json.loads(item['sExt'])
            icon = next(v[0]['url'] for k,v in ext.items() if k.endswith('_0') and v)
            versions[release[1]] = (role[1],icon,item['dtStartTime'])
        elif title.startswith(('协同补给','角色补给')):
            # Do not use a training event's deadline for the supply.
            window = re.search(r'开放时间(\d+\.\d+)版本更新后[~～](?:([0-9]{4})年)?(\d+)月(\d+)日(\d+:\d\d)',text.split('补给规则')[0])
            if window:
                year = int(window[2] or item['dtStartTime'][:4])
                stops[window[1]] = int(local(f'{year}/{window[3]}/{window[4]} {window[5]}').timestamp())
    if global_updates is None:
        launches = [(v,meta[2]) for v,meta in versions.items()]
    else:
        launches = []
        for item in global_updates['data']['list']:
            release = re.match(r'v(\d+\.\d+)\b.*Update Announcement',item['sTitle'])
            if release and item['dtStartTime']>='2026-11-01':
                launches.append((release[1],item['dtStartTime']))
    for v, stamp in launches:
        start = datetime.fromisoformat(stamp).replace(tzinfo=CN)
        if start<=now and v in versions:
            name,icon,_ = versions[v]
            yield stamp[:10], name, icon, stops.get(v) if global_updates is None else None


def render_calendar(browser, url):
    """Read the public Next.js calendar in the Pages runner's installed browser."""
    if url not in (SOURCES[k] for k in CALENDARS):
        raise ValueError('unexpected calendar')
    with tempfile.TemporaryDirectory() as home:
        child = subprocess.run([browser,'--headless','--disable-background-networking',
                                '--blink-settings=imagesEnabled=false','--dump-dom',url],
                               env={'HOME':home,'PATH':os.environ['PATH'],'LANG':'C.UTF-8'},
                               capture_output=True,timeout=25,cwd=home)
    if child.returncode:
        raise RuntimeError('calendar browser unavailable')
    if len(child.stdout)>10_000_000:
        raise ValueError('oversize calendar')
    html = child.stdout.decode('utf-8')
    if 'self.__next_f.push([1,' not in html:
        raise PermissionError('public calendar not available in browser')
    return html


def reader(now, download, blue_archive, data):
    def get(url):
        return download(url).decode('utf-8')

    blocked = False
    browser = shutil.which('google-chrome') if os.getenv('GITHUB_WORKFLOW')=='Deploy static rank page' else None

    @lru_cache(None)
    def banners(key):
        nonlocal blocked
        if blocked:
            raise PermissionError('calendar unavailable, waiting for next poll')
        try:
            html = render_calendar(browser,SOURCES[key]) if browser else get(SOURCES[key])
        except (PermissionError,subprocess.SubprocessError,RuntimeError):
            blocked = True
            raise
        return embedded(html,'pickups' if key==NIK+'/default' else 'rows')

    @lru_cache(None)
    def endfield():
        return endfield_times(get('https://endfieldtools.dev/banners/'))

    def read(key):
        url = SOURCES[key]
        if key==NIK+'/cn':
            # The public news list embeds full announcements. No login or per-post calls.
            query = ('sort[0]=is_sticky:desc&sort[1]=published_datetime:desc&sort[2]=updatedAt:desc'
                     '&populate[category][fields]=name&pagination[pageSize]=10&pagination[page]=1')
            news = json.loads(download(url,form={'iChartId':374932,'iSubChartId':374932,
                              'sIdeToken':'S1C4aL','paramsStr':query}))
            return nikke_cn(news['jData']['news']['data'],banners(NIK+'/default'),now)
        if key==NIK+'/default':
            return nikke(banners(key),now)
        if key in CALENDARS:
            return history(CALENDARS[key],banners(key),now,endfield)
        if key==NTE+'/cn':
            return nte_cn(get(url),banners(NTE+'/default'),now)
        if key==UMA:
            return uma_cn(get(url),now)
        if key==PGR:
            return pgr(get(url),now)
        if key==AZ:
            return azur(get(url),get,now)
        if key.startswith(HI+'/'):
            return hi3(data(SOURCES[HI+'/cn']),data(url) if key.endswith('/default') else None,now)
        def students():
            return data('https://schaledb.com/data/cn/students.min.json')
        if key==BA+'/cn':
            return blue_cn(data(url),students(),now)
        if key==BA+'/default':
            return blue_archive(data(url),students,now,'Global')
        raise KeyError(key)
    return read
