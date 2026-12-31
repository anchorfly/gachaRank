import base64
import hashlib
import http.client
import json
import os
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import patch

import owner_stats as owner

with patch.dict(os.environ, GACHARANK_OFFLINE='1', PORT=''):
    import serve


class TestOwner(unittest.TestCase):
    def setUp(self):
        self.stats = owner.Traffic([{'id':'123', 'name':'样例'}])

    def test_timeline(self):
        now = 1798556000
        for i in [1, 1, 2]:
            self.stats.record('/api/data?region=jp&visit=%06x%s&open=1' % (i*16, 'a'*18), 200, 120, now)
        self.stats.record('/api/data?region=jp&visit=000010'+'a'*18, 204, 0, now)
        self.stats.record('/admin/stats', 200, 12345, now)
        self.stats.record('/live/trends/123_jp_week.json', 200, 20, now)
        self.stats.record('/api/hourly?id=123', 304, 0, now)
        self.stats.record('/bad', 404, 10, now)
        data = self.stats.report(now)
        self.assertEqual(data['today'], [3,390,2,7,1,1])
        self.assertEqual(data['regions'], {'jp':4})
        self.assertEqual(data['games'], [['样例',2]])
        self.assertEqual((data['visitors'],data['online']), (2,2))
        self.assertEqual(self.stats.report(now+120)['online'], 0)
        self.assertEqual(self.stats.report(now+86400)['today'], [0]*6)
        self.assertEqual(self.stats.report(now+86400)['peak'], 2)
        self.assertEqual(self.stats.report(now+4*86400)['month'], 0)

    def test_popularity_filters_old_ids_before_top_ten(self):
        now = 1798556000
        today = owner.date_key(now)
        stats = owner.Traffic([{'id':str(i), 'name':'游戏%d' % i} for i in range(1,12)])
        old = owner.empty()
        old['hours']['7'] = [3, 400, 2, 200, 0, 1]
        old['games'] = {'6443444750':50, '1507863649':45, '999999':40,
                        **{str(i):i for i in range(1,12)}}
        stats.history[today] = old
        stats.record('/api/trend?id=11', 200, 10, now)
        stats.record('/api/trend?id=6443444750', 200, 20, now)
        report = stats.report(now)
        self.assertEqual(report['games'], [['游戏11',12]] + [['游戏%d' % i,i] for i in range(10,1,-1)])
        self.assertEqual(report['today'], [3,430,2,202,0,1])
        self.assertEqual(stats.history[today]['games']['6443444750'], 50)
        stats.games.clear()
        self.assertEqual(stats.report(now)['games'], [])

    def test_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = owner.Archive(self.stats, tmp, 'YWJj')
            archive.repo.mkdir()
            self.stats.record('/api/data?open=1&region=us&visit='+'a'*24, 200, 20)
            with patch.object(owner.Archive, 'git', return_value=b''):
                archive.sync()
                files = list(archive.repo.glob('*.json'))
                self.assertEqual(len(files), 1)
                self.assertNotIn('a'*24, files[0].read_text())
                next_stats = owner.Traffic([])
                next_stats.record('/api/data?open=1&region=jp&visit='+'a'*24, 200, 10)
                another = owner.Archive(next_stats, tmp, 'YWJj')
                another.restore()
                another.sync()
                another.restore()
                self.assertEqual(next_stats.report()['visitors'], 1)
                self.assertEqual(next_stats.report()['today'][:2],[2,30])
                self.assertEqual(next_stats.report()['regions'], {'jp':1,'us':1})

    def test_personal_ranking_is_private_and_not_counted(self):
        auth = owner.Auth(base64.b64encode(os.urandom(84)))
        data = str(int(time.time()) + 3600) + '.' + secrets.token_hex(16)
        token = data + '.' + auth.sign(data)
        cookie = { 'Cookie': owner.COOKIE + '=' + token }
        game = dict(id='123', appid='123', name='样例', cols=['游戏'], rank=[3])
        group = dict(games=[game])
        snapshot = dict(ok=True, devices={'iphone':group}, countries={'cn':group}, fetched_ts=time.time())
        with patch.multiple(serve, OWNER=auth, STATS=self.stats, OFFLINE=True), ExitStack() as stack:
            stack.enter_context(patch.object(serve.STORE, 'get', return_value=snapshot))
            stack.enter_context(patch.object(serve, 'resolve_trend', return_value=dict(ok=True,series=[])))
            stack.enter_context(patch.object(serve, 'history_public_manifest', return_value=dict(ok=True,keys={})))
            srv = stack.enter_context(serve.ThreadingHTTPServer(('127.0.0.1',0),serve.Handler))
            threading.Thread(target=srv.serve_forever,kwargs={'poll_interval':0.02},daemon=True).start()
            stack.callback(srv.shutdown)
            conn = http.client.HTTPConnection('127.0.0.1',srv.server_port,timeout=6)
            stack.callback(conn.close)
            def get(path, expected=200, headers=cookie):
                conn.request('GET',path,headers=headers)
                res = conn.getresponse()
                body = res.read()
                self.assertEqual(res.status, expected, path)
                if path.startswith('/admin'):
                    self.assertNotIn('Access-Control-Allow-Origin',res.headers)
                    self.assertNotIn('public',res.headers['Cache-Control'])
                return body
            base = '/admin/test'
            self.assertIn(b'login.js', get(base+'/',headers={}))
            for path in ['/api/data','/api/hourly','/api/history','/api/pickups','/up/a.png']:
                get(base+path,401,headers={})
            self.assertIn(b"PERSONAL_BASE = '/admin/test'", get(base))
            self.assertEqual(get(base), get(base+'/'))
            ranks = '/api/data?visit='+'a'*24+'&open=1&region=cn'
            self.assertTrue(json.loads(get(base+ranks))['ok'])
            get(base+'/api/trend?id=123')
            get(base+'/api/hourly?id=123')
            get(base+'/api/history')
            self.assertIn('windows',json.loads(get(base+'/api/pickups')))
            get(base+'/api/trend?id=bad',400)
            get(base+'/up/missing.png',404)
            get(base+'/live/status',404)
            self.assertEqual(self.stats.version,0)
            # 相同连接和登录状态下，普通首页仍需计入流量和游戏热度。
            get(ranks)
            get('/api/trend?id=123')
            # 统计在写完响应后进行，使用同一连接的下一次请求读取结果。
            report = json.loads(get('/admin/stats'))
            self.assertEqual(report['today'][0],1)
            self.assertEqual(report['today'][3],2)
            self.assertEqual(report['games'],[['样例',1]])
            auth.logout(token)
            get(base+'/api/data',401)
            self.assertIn(b'login.js',get(base+'/'))

    def test_images_revalidate_with_304_without_redownload(self):
        auth = owner.Auth(base64.b64encode(os.urandom(84)))
        data = str(int(time.time()) + 3600) + '.' + secrets.token_hex(16)
        cookie = {'Cookie': owner.COOKIE + '=' + data + '.' + auth.sign(data)}
        name = '1467190251.png'
        raw = (Path(serve.BASE) / 'up' / name).read_bytes()
        inline = b'\x89PNG\r\n\x1a\nimg'
        with patch.multiple(serve, OWNER=auth, STATS=self.stats, OFFLINE=True), ExitStack() as stack:
            stack.enter_context(patch.dict(serve.pickups.CURRENT['images'], {'auto_test.png': base64.b64encode(inline).decode()}))
            srv = stack.enter_context(serve.ThreadingHTTPServer(('127.0.0.1',0),serve.Handler))
            threading.Thread(target=srv.serve_forever,kwargs={'poll_interval':0.02},daemon=True).start()
            stack.callback(srv.shutdown)
            def get(path, headers):
                conn = http.client.HTTPConnection('127.0.0.1',srv.server_port,timeout=6)
                try:
                    conn.request('GET', path, headers=headers)
                    res = conn.getresponse()
                    return res.status, res.headers, res.read()
                finally:
                    conn.close()
            cases = [
                ('/admin/test/up/' + name, cookie, 'private, no-cache', raw),
                ('/up/' + name, {}, 'public, no-cache', raw),
                ('/admin/test/up/auto_test.png', cookie, 'private, no-cache', inline),
                ('/up/auto_test.png', {}, 'public, no-cache', inline),
            ]
            for path, headers, cache, body in cases:
                status, res, got = get(path, headers)
                self.assertEqual((status, got), (200, body), path)
                self.assertEqual(res['Cache-Control'], cache, path)
                tag = res['ETag']
                # 地址带当前内容哈希时按不可变资源长期缓存。
                version = hashlib.sha256(body).hexdigest()[:24]
                scope = 'private' if path.startswith('/admin/') else 'public'
                status, res, got = get(path + '?v=' + version, headers)
                self.assertEqual((status, got), (200, body), path)
                self.assertEqual(res['Cache-Control'], scope + ', max-age=31536000, immutable', path)
                # 版本号过期时退回每次回源确认。
                status, res, got = get(path + '?v=stale', headers)
                self.assertEqual((status, got), (200, body), path)
                self.assertEqual(res['Cache-Control'], scope + ', no-cache', path)
                # 内容未变时回源只拿 304，不重传图片正文。
                status, res, got = get(path, dict(headers, **{'If-None-Match': tag}))
                self.assertEqual((status, got, res['ETag']), (304, b'', tag), path)
                # 内容变化（验证器不再匹配）时仍然返回新图片。
                status, res, got = get(path, dict(headers, **{'If-None-Match': 'W/"old"'}))
                self.assertEqual((status, got), (200, body), path)
                if path.startswith('/admin/'):
                    self.assertNotIn('Access-Control-Allow-Origin', res)
                else:
                    self.assertEqual(res['Access-Control-Allow-Origin'], '*')

    def test_replaced_image_returns_new_bytes_immediately(self):
        auth = owner.Auth(base64.b64encode(os.urandom(84)))
        data = str(int(time.time()) + 3600) + '.' + secrets.token_hex(16)
        cookie = {'Cookie': owner.COOKIE + '=' + data + '.' + auth.sign(data)}
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(serve, OWNER=auth, STATS=self.stats, OFFLINE=True, BASE=tmp), ExitStack() as stack:
            up = Path(tmp) / 'up'
            up.mkdir()
            fp = up / 'replace_me.png'
            srv = stack.enter_context(serve.ThreadingHTTPServer(('127.0.0.1',0),serve.Handler))
            threading.Thread(target=srv.serve_forever,kwargs={'poll_interval':0.02},daemon=True).start()
            stack.callback(srv.shutdown)
            def get(path, headers):
                conn = http.client.HTTPConnection('127.0.0.1',srv.server_port,timeout=6)
                try:
                    conn.request('GET', path, headers=headers)
                    res = conn.getresponse()
                    return res.status, res.headers, res.read()
                finally:
                    conn.close()
            old_ver = hashlib.sha256(b'old-image').hexdigest()[:24]
            new_ver = hashlib.sha256(b'new-image-bytes').hexdigest()[:24]
            fp.write_bytes(b'old-image')
            html_before = serve.public_index_html(personal=True)
            for prefix, headers in [('/admin/test', cookie), ('', {})]:
                scope = 'private' if prefix else 'public'
                fp.write_bytes(b'old-image')
                status, res, body = get(prefix + '/up/replace_me.png?v=' + old_ver, headers)
                self.assertEqual((status, body), (200, b'old-image'))
                self.assertEqual(res['Cache-Control'], scope + ', max-age=31536000, immutable')
                status, res, body = get(prefix + '/up/replace_me.png', headers)
                old_tag = res['ETag']
                self.assertEqual((status, body), (200, b'old-image'))
                fp.write_bytes(b'new-image-bytes')
                # 同名文件被替换后，旧版本号和旧 ETag 都不再命中，直接拿到最新内容和新验证器。
                status, res, body = get(prefix + '/up/replace_me.png?v=' + old_ver, headers)
                self.assertEqual((status, body), (200, b'new-image-bytes'))
                self.assertEqual(res['Cache-Control'], scope + ', no-cache')
                status, res, body = get(prefix + '/up/replace_me.png?v=' + new_ver, headers)
                self.assertEqual((status, body), (200, b'new-image-bytes'))
                self.assertEqual(res['Cache-Control'], scope + ', max-age=31536000, immutable')
                status, res, body = get(prefix + '/up/replace_me.png', dict(headers, **{'If-None-Match': old_tag}))
                self.assertEqual((status, body), (200, b'new-image-bytes'))
                new_tag = res['ETag']
                self.assertNotEqual(new_tag, old_tag)
                status, res, body = get(prefix + '/up/replace_me.png', dict(headers, **{'If-None-Match': new_tag}))
                self.assertEqual((status, body), (304, b''))
            # 页面内嵌的版本表随文件内容变化，用户刷新页面就会拿到新版本号的图片地址。
            html_after = serve.public_index_html(personal=True)
            self.assertIn(old_ver.encode(), html_before)
            self.assertNotIn(new_ver.encode(), html_before)
            self.assertIn(new_ver.encode(), html_after)
            self.assertNotEqual(html_before, html_after)

    def test_login_and_logout(self):
        password = secrets.token_hex()
        salt = os.urandom(20)
        cfg = base64.b64encode(salt + hashlib.pbkdf2_hmac('sha256',password.encode(),salt,600000)+os.urandom(32))
        auth = owner.Auth(cfg)
        with patch.multiple(serve, OWNER=auth, STATS=self.stats), ExitStack() as stack:
            srv = stack.enter_context(serve.ThreadingHTTPServer(('127.0.0.1',0),serve.Handler))
            threading.Thread(target=srv.serve_forever,kwargs={'poll_interval':0.02},daemon=True).start()
            stack.callback(srv.shutdown)
            def call(path, body=None, headers=None):
                conn = http.client.HTTPConnection('127.0.0.1',srv.server_port, timeout=5)
                try:
                    conn.request('POST' if body is not None else 'GET', '/admin'+path,
                                 body=json.dumps(body) if body is not None else None,headers=headers or {})
                    res = conn.getresponse()
                    self.assertNotIn('Access-Control-Allow-Origin',res.headers)
                    self.assertIn('no-store', res.headers['Cache-Control'])
                    return res.status,res.headers,res.read()
                finally:
                    conn.close()
            headers = {'Content-Type':'application/json','X-Owner-Request':'1',
                       'Origin':'http://127.0.0.1:%d'%srv.server_port}
            self.assertEqual(call('/stats')[0],401)
            self.assertEqual(call('/panel.js')[0],401)
            self.assertNotIn(b'panel.js',call('')[2])
            self.assertEqual(call('/login',{'password':password})[0],403)
            self.assertEqual(call('/login',{'password':'wrong'},headers)[0],401)
            for remember in (True,False):
                status,h,_=call('/login',dict(password=password,remember=remember),headers)
                self.assertEqual(status,200)
                raw=h['Set-Cookie']
                for flag in ['HttpOnly','Secure','SameSite=Strict','Path=/']:
                    self.assertIn(flag,raw)
                self.assertEqual('Max-Age=2592000' in raw,remember)
                cookie=raw.split(';')[0]
                session=dict(headers,Cookie=cookie)
                self.assertEqual(call('/stats',headers=session)[0],200)
                self.assertIn(b'panel.js',call('',headers=session)[2])
                self.assertFalse(owner.Auth(cfg).valid(cookie.split('=')[1]+'0'))
                self.assertTrue(owner.Auth(cfg).valid(cookie.split('=')[1]))
                with patch.object(time,'time',return_value=time.time()+owner.MAX_AGE+10):
                    self.assertFalse(auth.valid(cookie.split('=')[1]))
                self.assertEqual(call('/logout',{},session)[0],200)
                self.assertEqual(call('/stats',headers=session)[0],401)
            with patch.object(hashlib,'pbkdf2_hmac',return_value=b'bad'):
                for _ in range(5):
                    self.assertEqual(auth.login('bad',False,'rate')[0],401)
                self.assertEqual(auth.login('bad',False,'rate')[0],429)
            self.assertEqual(owner.Auth('').login('x',False,'')[0],503)
