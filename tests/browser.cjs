// 启动 serve.py --offline --no-browser 后，使用 node tests/browser.cjs http://127.0.0.1:8788/。
const assert = require('node:assert/strict');
const {existsSync} = require('node:fs');
const {chromium} = require('playwright-core');
const url = process.argv[2] || 'http://127.0.0.1:8788/';
const origin = new URL(url).origin;
assert.equal(new URL(url).hostname, '127.0.0.1');

async function verifySharedPickups(browser,width){
  const page = await browser.newPage({viewport:{width,height:850}});
  page.setDefaultTimeout(5000);
  await page.route('**/*',route=>new URL(route.request().url()).origin===origin
    ? route.continue() : route.fulfill({status:204}));
  const row = id=>page.locator('.row[data-id="'+id+'"]');
  await page.clock.setFixedTime(new Date('2026-12-30T04:00:00Z'));
  await page.goto(url);
  for (const [id,title] of [['1467190251','安娜丝塔夏 / 达妮卡'],['1569029742','安娜丝塔夏 / 达妮卡'],
          ['1523037824','艾莲 / 耀嘉音'],['1606359076','挽昼 / 知更鸟'],['6450693428','安娜'],
          ['6467825646','白雪公主：重型武装'],
          ['6447541184','玲纱（魔法） / 铃美（魔法）'],['1544031895','鸣声雷动 / 生野狄杜斯']]){
    assert.equal(await row(id).locator('.cup-nm').textContent(),title);
    await row(id).scrollIntoViewIfNeeded();
    const imgs = row(id).locator('.cup-ic');
    assert.equal(await imgs.count(),title.split(' / ').length);
    await imgs.evaluateAll(list=>Promise.all(list.map(img=>img.decode())));
  }
  await row('6467825646').locator('a.gname').click();
  assert.equal(await page.locator('.stat.up strong').textContent(),'白雪公主：重型武装');
  assert.equal(await page.locator('.stat.up img').count(),1);
  await page.click('#dRange [data-range="custom"]');
  await page.click('#datePop [data-dp="pools"]');
  const pools = page.locator('#datePop .dp-pool');
  assert.deepEqual((await pools.evaluateAll(list=>list.map(p=>p.dataset.date))).slice(0,5),
    ['2026-12-30','2026-12-23','2026-12-16','2026-12-09','2026-12-02']);
  assert.equal(await pools.locator('small').count(),1);
  assert.equal(await pools.first().locator('small').textContent(),'当期');
  await page.goto(url);
  await row('1467190251').locator('a.gname').click();
  assert.equal(await page.locator('.stat.up strong').textContent(),'安娜丝塔夏 / 达妮卡');
  await page.clock.setFixedTime(new Date('2027-01-05T10:00:00Z'));
  await page.goto(url);
  await row('1467190251').waitFor();
  for (const id of ['1467190251','1569029742']) assert.equal(await row(id).locator('.cup').count(),0);
  assert.equal(await row('6450693428').locator('.cup-nm').textContent(),'安娜');
  await page.clock.setFixedTime(new Date('2027-01-05T20:00:00Z'));
  await page.reload();
  assert.equal(await row('6467825646').locator('.cup-nm').textContent(),'白雪公主：重型武装');
  await page.clock.setFixedTime(new Date('2026-12-30T04:00:00Z'));
  await page.reload();
  await page.click('#countrySeg [data-country="us"]');
  assert.equal(await row('6467825646').locator('.cup-nm').textContent(),'基里：眼花鲁道夫');
  assert.equal(await row('1454663939').locator('.cup-nm').textContent(),'谬因');
  assert.equal(await row('1143402987').locator('.recent-up .cup-nm').textContent(),'薇塔');
  await page.click('#countrySeg [data-country="cn"]');
  const ark = row('1454663939');
  await page.clock.setFixedTime(new Date('2026-12-15T19:59:59Z'));
  await page.reload();
  assert.equal(await ark.locator('.cup-nm').textContent(),'莫菲丝');
  await page.clock.setFixedTime(new Date('2026-12-15T20:00:00Z'));
  await page.reload();
  await ark.locator('.cup-gap').waitFor({state:'visible'});
  assert.equal(await ark.locator('.cup-gap').textContent(),'暂无新池');
  assert.equal(await ark.locator('.cup-ic').count(),0);
  await ark.locator('a.gname').click();
  assert.equal(await page.locator('.stat.up .cup-gap').textContent(),'暂无新池');
  assert.equal(await page.locator('.stat.up img').count(),0);
  await page.close();
  console.log('Shared pickup windows OK',width);
}

async function verifyDetailScroll(browser, width) {
  const page = await browser.newPage({viewport:{width, height:850}, hasTouch:width<600});
  page.setDefaultTimeout(5000);
  await page.route('**/*', route=>new URL(route.request().url()).origin === origin
    ? route.continue() : route.fulfill({status:204}));
  await page.goto(url);
  await page.waitForSelector('.row[data-id] a.gname');
  await page.mouse.move(120,440);
  await page.mouse.wheel(0,600);
  await page.waitForFunction(()=>scrollY > 300);
  const row = await page.locator('.row[data-id]').evaluateAll(rows=>
    rows.find(el=>el.getBoundingClientRect().top > 200).dataset.id);
  const offset = await page.evaluate(()=>scrollY);
  const checkTop = async ()=>{
    await page.waitForSelector('#chart svg, #chart .chempty');
    assert.equal(await page.evaluate(()=>scrollY), 0, 'detail scroll at width '+width);
    const bar = await page.locator('.dtop').boundingBox();
    assert.ok(bar.y >= 0 && bar.y + bar.height <= 850);
    await page.waitForSelector('#dCountry');
  };
  const checkList = async ()=>{
    await page.waitForSelector('#gameSearch:visible');
    await page.waitForFunction(y=>Math.abs(scrollY-y)<=1, offset);
  };
  for (const target of ['a.gname','.rkno']){
    await page.click('.row[data-id="'+row+'"] '+target);
    await checkTop();
    if (target === 'a.gname'){
      await page.goBack();
      await checkList();
      await page.goForward();
      await checkTop();
    }
    await page.click('a.back');
    await checkList();
  }
  await page.close();
  console.log('Detail scroll OK', width);
}

async function verify(browser, width) {
  const page = await browser.newPage({viewport:{width, height:850}, hasTouch:width<600});
  page.setDefaultTimeout(5000);
  const errors = [];
  let hourlyRequests = 0, weeklyRequests = 0, windowKey = '';
  page.on('pageerror', error=> errors.push(error.message));
  page.on('console', message=>{ if (message.type()==='error') errors.push(message.text()); });
  await page.route('**/*', async route=>{
    const u = new URL(route.request().url());
    if (u.origin !== origin) return route.fulfill({status:204});
    if (u.pathname === '/api/trend' || u.pathname.endsWith('_week.json')) weeklyRequests++;
    if (u.pathname === '/api/hourly' || u.pathname.endsWith('_hourly.json')){
      hourlyRequests++;
      if (u.pathname === '/api/hourly') windowKey = u.searchParams.get('window');
      const id = u.searchParams.get('id') || u.pathname.split('/').pop().split('_')[0];
      const country = u.searchParams.get('country') || u.pathname.split('_').at(-2);
      const points = Array.from({length:36}, (_,i)=>[Date.now()-(36-i)*3600000, 10+i%6]);
      return route.fulfill({json:{ok:true, range:'hourly', game_id:id, country,
        series:[{id:'36',name:'总榜',points}]}});
    }
    return route.continue();
  });
  const checkLayout = async label=>{
    const overflow = await page.evaluate(()=> document.documentElement.scrollWidth - innerWidth);
    assert.ok(overflow <= 1, label + ' overflow ' + overflow);
    if (process.env.QA_DIR) await page.screenshot({path:process.env.QA_DIR+'/'+width+'-'+label+'.png'});
  };
  const chart = async ()=>{
    await page.waitForSelector('#chart svg path');
    assert.equal(await page.locator('#chart svg').count(),1);
    assert.doesNotMatch(await page.locator('#chart').innerHTML(),/NaN|undefined|Infinity/);
  };
  await page.goto(url);
  await page.waitForSelector('.row[data-id="1467190251"]');
  const total = await page.locator('.row[data-id]').count();
  assert.ok(total>5);
  await checkLayout('list');
  for (const code of ['jp','kr','tw','us','cn']){
    await page.click('#countrySeg [data-country="'+code+'"]');
    assert.equal(await page.locator('.row[data-id]').count(), total);
  }
  await page.click('[data-chart="game"]');
  await page.fill('#gameSearch','无匹配测试123');
  await page.waitForSelector('.empty');
  await page.fill('#gameSearch','原神');
  if (width === 1280){
    await page.hover('[data-id="1467190251"] a.gname');
    await page.waitForTimeout(250);
    assert.equal(weeklyRequests,0);
  }
  await page.click('[data-id="1467190251"] a.gname');
  await chart();
  assert.equal(hourlyRequests,0);
  await checkLayout('detail');
  await page.hover('#chHit');
  await page.waitForSelector('#chtip:visible');
  await page.click('#themeToggle');
  assert.equal(await page.locator('html').getAttribute('data-theme'),'dark');
  const marks = page.locator('#chart text.ptlab,#chart circle[fill]:not([fill="none"])');
  assert.ok(await marks.count() > 0);
  assert.ok(await marks.evaluateAll(nodes=>nodes.every(n=>getComputedStyle(n).stroke === 'none')));
  await page.click('#cmpBtn');
  await page.fill('#cmpSearch','星穹');
  await page.click('.cmp-opt[data-cmp-id="1523037824"]');
  await page.waitForFunction(()=>document.querySelectorAll('#chart svg path').length >= 2);
  await page.click('.cmp-remove');
  for (const range of ['month','3m','year','week']){
    await page.click('[data-range="'+range+'"]');
    await chart();
  }
  await page.click('[data-range="hourly"]');
  await page.waitForSelector('#chart svg, #chart .chempty');
  if (windowKey !== '') assert.match(windowKey,/^\d{4}-\d\d-\d\d~\d{4}-\d\d-\d\d$/);
  if (hourlyRequests) await chart();
  else assert.match(await page.locator('#chart').innerText(), /未收录小时排名/);
  await page.click('[data-range="hourly"]');
  await page.waitForSelector('#datePop');
  assert.equal(await page.locator('#datePop .dp-shortcuts').count(),0);
  await page.keyboard.press('Escape');
  await page.click('[data-range="custom"]');
  await page.waitForSelector('#datePop');
  assert.equal(await page.locator('[data-dp="launch"]').count(),0); // 原神已开服超过一年
  await checkLayout('calendar');
  await page.click('[data-dp="prev"]');
  const days = page.locator('[data-dp="day"]:enabled:visible');
  await days.first().click();
  await days.last().click();
  await page.click('.dp-apply');
  await page.waitForSelector('#chart svg, #chart .chempty');
  assert.equal(await page.locator('.chip.on').getAttribute('data-range'), 'custom');
  await page.click('[data-range="week"]');
  await chart();
  await page.click('#dCountry [data-country="all"]');
  await chart();
  await page.click('#dCountry [data-country="jp"]');
  await chart();
  await page.click('a.back');
  await page.waitForSelector('#gameSearch:visible');
  assert.equal(await page.inputValue('#gameSearch'), '原神');
  await page.fill('#gameSearch','');
  assert.equal(await page.locator('.row[data-id]').count(),total);
  await page.click('#refreshData');
  await page.waitForSelector('#refreshData:enabled');
  await page.evaluate(()=>localStorage.clear());
  await page.goto(url+'#/game/1467190251');
  await page.reload();
  await chart();
  await page.click('a.back');
  await page.waitForSelector('#gameSearch:visible');
  // 刷新后保留之前选择的区服。下方的模拟榜单只提供国服。
  await page.click('#countrySeg [data-country="cn"]');
  const now = Date.now();
  await page.clock.setFixedTime(new Date(now));
  const daysAgo = n=>new Date(now + (8 - n*24)*3600000).toISOString().slice(0,10);
  const group = {games:[
    {id:'1',name:'当前排名',cols:['总榜','游戏'],rank:[2,1],update_date:daysAgo(945)},
    {id:'2',name:'缓存排名',cols:['总榜','游戏'],rank:[4,3],rank_status:'cached'},
    {id:'3',name:'数据暂缺',cols:[],rank:[],rank_status:'unavailable'},
    {id:'4',name:'真实未上榜',cols:['总榜','游戏'],rank:[null,null]},
    {id:'5',name:'无海外版本',appid:'',cols:[],rank:[],update_date:daysAgo(800)},
    {id:'1606311056',name:'优先展示旧游戏',cols:['总榜','游戏'],rank:[null,null],update_date:daysAgo(429)},
    {id:'6',name:'旧游戏',cols:['总榜','游戏'],rank:[null,null],version:daysAgo(356)},
    {id:'7',name:'整月未更新',cols:['总榜','游戏'],rank:[null,null],update_date:daysAgo(30)},
    {id:'8',name:'云·近期',cols:['总榜','游戏'],rank:[null,null],update_date:daysAgo(29)},
    {id:'9',name:'今天更新',cols:['总榜','游戏'],rank:[null,null],update_date:daysAgo(0)},
    {id:'10',name:'其他无版本',appid:'',cols:[],rank:[]},
  ]};
  await page.route(/\/(?:api\/data|data\.json)(?:\?|$)/, route=>route.fulfill({json:{
    ok:true, fetched_ts:Date.now()/1000+1, need_rank:9, ok_rank:7,
    devices:{iphone:group}, countries:{cn:group}
  }}));
  await page.click('#refreshData');
  await page.waitForSelector('#syncStatus:text("2 条排名未更新")');
  assert.deepEqual(await page.locator('.sub-title').allTextContents(), ['未上榜','本次未取得排名','该地区暂无版本']);
  const order = ()=>page.locator('.row[data-id]').evaluateAll(rows=>rows.map(row=>row.dataset.id));
  const expected = ['1','2','4','9','8','7','6','1606311056','3','5','10'];
  assert.deepEqual(await order(),expected);
  await page.click('#chartSeg [data-chart="game"]');
  assert.deepEqual(await order(),expected);
  await page.fill('#gameSearch','旧游戏');
  assert.deepEqual(await order(),['6','1606311056']);
  await page.fill('#gameSearch','');
  assert.equal(await page.locator('[data-id="2"] .rkno').getAttribute('title'), '沿用上次排名');
  assert.equal(await page.locator('[data-id="3"] .rkno').getAttribute('title'), '本次未取得排名');
  await checkLayout('partial');
  await page.route(/\/(?:api\/data|data\.json)(?:\?|$)/, route=>route.fulfill({json:{
    ok:true, fetched_ts:Date.now()/1000-3600, devices:{iphone:{games:[group.games[0]]}}
  }}));
  await page.click('#refreshData');
  await page.waitForSelector('#refreshData:enabled');
  assert.deepEqual(await order(),expected);
  assert.deepEqual(errors, []);
  console.log(width+'px OK, '+total+' games');
  await page.close();
}

async function verifyApps(browser, width) {
  const page = await browser.newPage({viewport:{width,height:850},hasTouch:width<600});
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on('pageerror', e=>errors.push(e.message));
  const now = Date.now();
  const game = {name:'原神',id:'1467190251',appid:'1467190251',cols:['游戏','总榜'],rank:[3,9]};
  const app = (id,name,rank,total)=>({id,appid:id,name,kind:'app',cols:['应用','总榜'],rank:[rank,total],update_date:'2026-12-28'});
  const retired = {...game,id:'6443444750',appid:'6443444750',name:'白夜极光'};
  const cn = {games:[game,retired,app('1160172628','夸克',21,34),app('1142110895','抖音',1,2),app('887314963','BOSS直聘',12,17)]};
  const jp = {games:[game,{...retired,appid:'',cols:[],rank:[]}]};
  const html = await (await page.request.get(url)).text();
  let calls = 0;
  await page.route('**/*', route=>{
    const u = new URL(route.request().url());
    if (route.request().isNavigationRequest()) return route.fulfill({contentType:'text/html',body:html});
    if (u.pathname.endsWith('data.json') || u.pathname==='/api/data'){
      calls++;
      return route.fulfill({json:{ok:true,fetched_ts:now/1000,devices:{iphone:cn},countries:{cn,jp}}});
    }
    if (u.pathname.includes('/trends/') || u.pathname==='/api/trend'){
      const id = u.searchParams.get('id') || u.pathname.split('/').pop().split('_')[0];
      return route.fulfill({json:{ok:true,game_id:id,country:'cn',range:'week',
        series:[{id:'36',name:'总榜',points:[[now-86400000,19],[now,34]]}]}});
    }
    return route.fulfill({status:204});
  });
  await page.goto(url);
  const toggle = page.getByRole('switch',{name:'显示应用'});
  const names = ()=>page.locator('.row .gname .nm').allTextContents();
  await page.waitForSelector('.row');
  assert.deepEqual(await names(),['原神']);
  const before = calls;
  await toggle.click();
  assert.equal(calls,before);
  assert.equal(await toggle.getAttribute('aria-checked'),'true');
  assert.deepEqual(await names(),['抖音','原神','BOSS直聘','夸克']);
  assert.deepEqual(await page.locator('.row .rkno').allTextContents(),['2','9','17','34']);
  assert.equal(await page.locator('.row-app .tag').count(),3);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth+1));
  if (process.env.QA_DIR) await page.screenshot({path:process.env.QA_DIR+'/'+width+'-apps.png'});
  await page.reload();
  await page.waitForSelector('.row-app');
  await page.click('#chartSeg [data-chart="game"]');
  assert.deepEqual(await names(),['原神']);
  assert.equal(await toggle.count(),0);
  await page.click('#chartSeg [data-chart="ios"]');
  await page.click('#countrySeg [data-country="jp"]');
  assert.equal(await toggle.count(),0);
  assert.deepEqual(await names(),['原神']);
  await page.click('#countrySeg [data-country="cn"]');
  assert.equal(await toggle.getAttribute('aria-checked'),'true');
  await page.fill('#gameSearch','夸克');
  assert.deepEqual(await names(),['夸克']);
  await page.click('.row-app .gname');
  await page.waitForSelector('#chart svg path');
  assert.match(await page.locator('.dstats').innerText(), /应用总榜\s*#21/);
  assert.equal(await page.locator('#dCountry').count(),0);
  await page.click('#cmpBtn');
  assert.equal(await page.locator('.cmp-opt[data-cmp-id="6443444750"]').count(),0);
  await page.click('.cmp-opt[data-cmp-id="1467190251"]');
  await page.waitForFunction(()=>document.querySelectorAll('#chart svg path').length===2);
  await page.click('a.back');
  await page.fill('#gameSearch','');
  await toggle.click();
  await page.reload();
  await page.waitForSelector('.row');
  assert.deepEqual(await names(),['原神']);
  assert.equal(await toggle.getAttribute('aria-checked'),'false');
  assert.deepEqual(errors,[]);
  await page.close();
  console.log('App filter / persistence / comparison OK', width);
}

async function verifyUma(browser, width) {
  const page = await browser.newPage({viewport:{width,height:850}});
  page.setDefaultTimeout(5000);
  await page.clock.setFixedTime(new Date('2026-12-29T04:00:00Z'));
  const gid = '1544031895';
  const title = '维尔西纳 / 胜利变奏';
  const icons = ['uma_109002.png', 'uma_111702.png'];
  const errors = [];
  page.on('pageerror', error=>errors.push(error.message));
  await page.route('**/*', route=>{
    const u = new URL(route.request().url());
    if (u.origin !== origin) return route.fulfill({status:204});
    if (u.pathname === '/api/hourly' || u.pathname.endsWith('_hourly.json')){
      const points = Array.from({length:48}, (_,i)=>[Date.UTC(2026,11,26,16+i),60-i]);
      return route.fulfill({json:{ok:true,game_id:gid,country:'jp',range:'hourly',
        update_dates:['2026-12-27'],series:[{id:'36',name:'总榜',points}]}});
    }
    if (u.pathname.includes('/trends/') || u.pathname.startsWith('/api/trend')){
      const points = Array.from({length:7}, (_,i)=>[Date.UTC(2026,11,23+i,4),30-i]);
      return route.fulfill({json:{ok:true,game_id:gid,country:'jp',range:'week',
        sdate:'2026-12-23',edate:'2026-12-29',series:[{id:'36',name:'总榜',points}]}});
    }
    return route.continue();
  });
  await page.goto(url);
  await page.click('#countrySeg [data-country="jp"]');
  const row = page.locator('.row[data-id="'+gid+'"]');
  await row.scrollIntoViewIfNeeded();
  assert.equal(await row.locator('.cup-nm').textContent(),title);
  assert.equal(await row.locator('.u-date').textContent(),'2026-12-28');
  const checkIcons = async selector=>{
    const loaded = page.locator(selector);
    await loaded.first().waitFor();
    assert.deepEqual(await loaded.evaluateAll(xs=>xs.map(x=>x.dataset.ic)),icons);
  };
  await checkIcons('.row[data-id="'+gid+'"] .cup-ic');
  await row.locator('.cup-ic').evaluateAll(imgs=>Promise.all(imgs.map(img=>img.decode())));
  if (process.env.QA_DIR) await row.screenshot({path:process.env.QA_DIR+'/'+width+'-uma-row.png'});
  await row.locator('a.gname').click();
  await page.click('#dRange [data-range="week"]');
  await checkIcons('.stat.up .up-ic');
  await checkIcons('#chart .updtag image');
  assert.equal(await page.locator('#chart .updname').textContent(),title);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth+1));
  if (process.env.QA_DIR) await page.screenshot({path:process.env.QA_DIR+'/'+width+'-uma-detail.png'});
  if (!(await page.request.get(url).then(r=>r.text())).includes('const STATIC_SITE = true;')){
    await page.click('#dRange [data-range="hourly"]');
    await page.waitForSelector('.hourly-update');
    assert.equal(await page.locator('.hourly-update').getAttribute('data-date'),'2026-12-28');
    await checkIcons('#chart .updtag image');
    assert.equal(await page.locator('#chart .updname').textContent(),title);
  }
  assert.deepEqual(errors,[]);
  await page.close();
  console.log('Uma JP OK',width);
}

async function holoPage(browser, width, gid){
  const page = await browser.newPage({viewport:{width,height:850},hasTouch:width<600});
  page.setDefaultTimeout(5000);
  await page.clock.setFixedTime(new Date('2026-12-30T04:00:00Z'));
  await page.route('**/*',route=>{
    const u = new URL(route.request().url());
    if (u.origin !== origin) return route.fulfill({status:204});
    if (u.pathname.includes('/trends/') || u.pathname === '/api/trend'){
      const points = Array.from({length:365},(_,i)=>[Date.UTC(2025,11,31+i,4),20+i%30]);
      return route.fulfill({json:{ok:true,game_id:gid,country:'jp',range:'year',
        sdate:'2025-12-31',edate:'2026-12-30',update_dates:['2026-12-25'],
        series:[{id:'36',name:'总榜',points}]}});
    }
    return route.continue();
  });
  await page.goto(url);
  await page.click('#countrySeg [data-country="jp"]');
  const row = page.locator('.row[data-id="'+gid+'"]');
  return {page,row};
}

async function checkPortraitsOnly(page,row,icons){
  const check = async group=>{
    await group.waitFor();
    assert.equal(await group.textContent(),'');
    assert.equal(await group.getAttribute('title'),null);
    assert.deepEqual(await group.locator('img').evaluateAll(imgs=>imgs.map(i=>i.dataset.ic)),icons);
    assert.ok(await group.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  };
  await row.scrollIntoViewIfNeeded();
  await check(row.locator('.cup'));
  await row.locator('a.gname').click();
  await check(page.locator('.stat.up .up-char'));
}

async function verifyHolo(browser, width){
  const gid = '6756641135';
  const {page,row} = await holoPage(browser,width,gid);
  assert.equal(await row.locator('.u-date').textContent(),'2026-12-26');
  await checkPortraitsOnly(page,row,['holo_tokino_sora.png','holo_azki.png','holo_iroha.png']);
  await page.click('[data-range="year"]');
  const tags = page.locator('#chart .updtag[data-date]');
  await tags.first().waitFor();
  assert.equal(await tags.count(),16);
  assert.equal(await page.locator('#chart line[stroke-dasharray="4 4"]').count(),16);
  assert.equal(await tags.first().getAttribute('data-date'),'2026-07-28');
  assert.equal(await tags.last().getAttribute('data-date'),'2026-12-26');
  assert.equal(await tags.locator('image').count(),60);
  assert.equal(await page.locator('#chart .updname').count(),0);
  assert.ok(await tags.evaluateAll(cols=>cols.every((col,i)=>{
    const images = [...col.querySelectorAll('image')];
    const size = Number(images[0].getAttribute('width'));
    const x = Number(col.dataset.ux);
    return size >= 32 && (!i || x-Number(cols[i-1].dataset.ux) >= size) &&
      images.every((img,j)=>Math.abs(Number(img.getAttribute('x'))+size/2-x) < .1 &&
        (!j || Number(img.getAttribute('y'))-Number(images[j-1].getAttribute('y')) >= size));
  })));
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  assert.ok(await page.locator('.stat.up').evaluate(el=>el.getBoundingClientRect().right <= innerWidth));
  const avatar = tags.last().locator('image').first();
  if (width < 600) await avatar.tap();
  else await avatar.hover();
  assert.match(await page.locator('#chtip').textContent(),/2026-12-26.*UP 开池日/);
  assert.doesNotMatch(await page.locator('#chtip').textContent(),/AZKi/);
  const open = ()=>page.click('#dRange [data-range="custom"]');
  const pick = key=>page.click('#datePop [data-dp="'+key+'"]');
  const range = ()=>page.locator('#datePop .dp-field b').allTextContents();
  const month = ()=>page.locator('#datePop .dp-mtitle').first().textContent();
  await open();
  assert.equal(await page.locator('[data-dp="launch"]').textContent(),'开服日期');
  assert.equal(await page.locator('[data-dp="pools"]').textContent(),'当期UP');
  await pick('pools');
  const pools = page.locator('#datePop .dp-pool');
  assert.equal(await pools.count(),16);
  assert.equal(await pools.first().getAttribute('data-date'),'2026-12-26');
  assert.equal(await pools.locator('img').count(),60);
  assert.doesNotMatch(await page.locator('.dp-pool-list').textContent(),/AZKi/);
  assert.ok(await page.locator('.dp-pool-list').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  if (process.env.QA_DIR) await page.locator('#datePop').screenshot({path:process.env.QA_DIR+'/'+width+'-pools.png'});
  await pools.first().click();
  assert.deepEqual(await range(),['2026-12-26','2026-12-30']);
  await pick('pools');
  await pools.last().click();
  assert.deepEqual(await range(),['2026-07-28','2026-12-30']);
  assert.equal(await month(),'2026年12月');
  assert.equal(await page.locator('.dp-field.active').getAttribute('data-dp'),'end');
  await pick('pools');
  await page.keyboard.press('Escape');
  assert.deepEqual(await range(),['2026-07-28','2026-12-30']);
  await pick('launch');
  assert.deepEqual(await range(),['2026-07-23','2026-12-30']);
  assert.equal(await month(),'2026年12月');
  assert.equal(await page.locator('.dp-field.active').getAttribute('data-dp'),'end');
  assert.ok(await page.locator('#datePop').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  if (process.env.QA_DIR) await page.locator('#datePop').screenshot({path:process.env.QA_DIR+'/'+width+'-launch.png'});
  await pick('apply');
  await page.waitForSelector('#chart svg path');
  await page.reload({waitUntil:'domcontentloaded'});
  await page.waitForSelector('#chart svg path');
  assert.match(await page.locator('#dRange .chip.on').textContent(),/2026\.07\.23-12\.30/);
  await open();
  await pick('start');
  assert.equal(await month(),'2026年7月');
  await page.click('[data-date="2026-07-28"][data-dp="day"]');
  assert.equal(await month(),'2026年12月');
  await page.click('[data-date="2026-12-16"][data-dp="day"]');
  assert.deepEqual(await range(),['2026-07-28','2026-12-16']);
  await pick('end');
  await pick('today');
  assert.deepEqual(await range(),['2026-07-28','2026-12-30']);
  await page.keyboard.press('Escape');
  assert.match(await page.locator('#dRange .chip.on').textContent(),/2026\.07\.23-12\.30/);
  for (const [day,count] of [['2026-07-22',0],['2026-07-23',1],['2027-07-22',1],['2027-07-23',0]]){
    await page.clock.setFixedTime(new Date(day+'T04:00:00Z'));
    await open();
    assert.equal(await page.locator('[data-dp="launch"]').count(),count);
    await page.keyboard.press('Escape');
  }
  await page.close();
  console.log('Hololive JP OK',width);
}

async function verifyHoloJong(browser,width){
  const {page,row} = await holoPage(browser,width,'6762111285');
  assert.equal(await row.locator('.u-date').textContent(),'2026-12-29');
  await checkPortraitsOnly(page,row,['hj_riona.png','hj_su.png','hj_laplus.png']);
  await page.click('[data-range="year"]');
  const tags = page.locator('#chart .up-column');
  await tags.first().waitFor();
  assert.deepEqual(await tags.evaluateAll(xs=>xs.map(t=>t.querySelectorAll('image').length)),[4,3,1,1,3,1,3]);
  assert.equal(await page.locator('#chart .updname').count(),0);
  assert.ok(await tags.evaluateAll(xs=>xs.map(t=>t.querySelector('image').getBoundingClientRect())
    .every((box,i,boxes)=>!i || box.left >= boxes[i-1].right)));
  if (width === 1280){
    await page.click('a.back');
    for (const [when,expected] of [['2027-01-05T02:59:59Z',3],['2027-01-05T03:00:00Z',2],['2027-01-26T01:00:00Z',0]]){
      await page.clock.setFixedTime(new Date(when));
      await page.click('#countrySeg [data-country="cn"]');
      await page.click('#countrySeg [data-country="jp"]');
      await row.waitFor();
      const icons = await row.locator('.cup-ic').evaluateAll(xs=>xs.map(x=>x.dataset.ic));
      const dec29 = ['hj_riona.png','hj_su.png','hj_laplus.png'];
      assert.deepEqual(icons.filter(name=>dec29.includes(name)),dec29.slice(0,expected));
    }
  }
  await page.close();
  console.log('HoloJong JP OK',width);
}

async function verifyLaunchRegions(browser){
  const page = await browser.newPage({viewport:{width:390,height:850}});
  page.setDefaultTimeout(5000);
  await page.clock.setFixedTime(new Date('2026-12-30T04:00:00Z'));
  await page.route('**/*',route=>new URL(route.request().url()).origin === origin
    ? route.continue() : route.fulfill({status:204}));
  await page.goto(url);
  await page.click('.row[data-id="6514281568"] a.gname');
  for (const [code,expected] of [['cn','2026-04-23'],['jp','2026-04-29'],['tw','2026-04-29'],['all','2026-04-23']]){
    await page.click('#dCountry [data-country="'+code+'"]');
    await page.click('#dRange [data-range="custom"]');
    await page.click('#datePop [data-dp="pools"]');
    const latest = page.locator('.dp-pool').first();
    assert.equal(await latest.getAttribute('data-date'),code==='cn'?'2026-12-17':'2026-12-23');
    assert.ok((await latest.locator('b').textContent()).length);
    await latest.click();
    await page.click('#datePop [data-dp="launch"]');
    assert.equal(await page.locator('.dp-field b').first().textContent(),expected);
    await page.keyboard.press('Escape');
  }
  await page.click('#dCountry [data-country="cn"]');
  await page.click('#dRange [data-range="custom"]');
  await page.click('[data-dp="pools"]');
  await page.click('.dp-pool[data-date="2026-12-17"]');
  await page.click('[data-dp="day"][data-date="2026-12-24"]');
  await page.click('[data-dp="apply"]');
  assert.match(await page.locator('#dRange .chip.on').textContent(),/2026\.12\.17-12\.24/);
  await page.close();
  console.log('Launch dates by region OK');
}

async function verifyHourlyUpdates(browser, width){
  const page = await browser.newPage({viewport:{width,height:850}, timezoneId:'America/Los_Angeles'});
  page.setDefaultTimeout(5000);
  const gid = '1108397779', ds = '2026-12-29';
  const start = Date.parse('2026-12-28T00:00:00+08:00');
  const now = start + 48*3600000 + 17*60000;
  await page.clock.setFixedTime(new Date(now));
  const html = await (await page.request.get(url)).text();
  const base = html.includes('const STATIC_SITE = true;') ? 'https://anchorfly.github.io/gachaRank/' : url;
  const group = {games:[{id:gid,appid:gid,name:'命运-冠位指定',cols:['总榜','游戏'],rank:[21,6],update_date:ds}]};
  group.games.push({id:'2',appid:'2',name:'测试对比',cols:['总榜','游戏'],rank:[22,7],update_date:'2026-12-20'});
  const jp = {games:[{...group.games[0],update_date:'2026-12-28'}]};
  const calls = [];
  await page.route('**/*', route=>{
    const u = new URL(route.request().url());
    if (route.request().isNavigationRequest()) return route.fulfill({contentType:'text/html',body:html});
    if (u.pathname === '/api/data' || u.pathname.endsWith('data.json')){
      return route.fulfill({json:{ok:true,fetched_ts:now/1000,devices:{iphone:group},countries:{cn:group,jp}}});
    }
    if (u.pathname.includes('/trends/') || ['/api/trend','/api/hourly'].includes(u.pathname)){
      const hourly = u.pathname.includes('hourly');
      const range = hourly ? 'hourly' : 'week';
      const id = u.searchParams.get('id') || u.pathname.split('/').pop().split('_')[0];
      const country = u.searchParams.get('country') || u.pathname.split('_').at(-2);
      calls.push(range);
      const points = hourly ? Array.from({length:48},(_,i)=>[start+i*3600000,i<7 ? null : id==='2' ? 171 : 157])
        : [[start,173],[start+86400000,151],[start+172800000,21]];
      return route.fulfill({json:{ok:true,game_id:id,country,range,
        update_dates:hourly ? (id==='2' ? ['2026-12-28'] : undefined) : ['2026-12-27',ds,ds],
        series:[{id:'36',name:'总榜',points}]}});
    }
    return route.fulfill({status:204});
  });
  await page.goto(base+'#/game/'+gid);
  await page.waitForSelector('#chart .updlab');
  await page.click('#dRange [data-range="hourly"]');
  const mark = page.locator('#chart .hourly-update');
  await mark.waitFor();
  assert.equal(await mark.getAttribute('data-date'),ds);
  assert.equal(await page.locator('#chart .updlab').textContent(),'更新');
  assert.equal(await mark.locator('line').getAttribute('stroke-dasharray'),'4 4');
  const x = Number(await mark.locator('line').getAttribute('x1'));
  const hit = page.locator('#chHit');
  const left = Number(await hit.getAttribute('x'));
  assert.ok(Math.abs(x-left-Number(await hit.getAttribute('width'))*24/49)<0.1);
  assert.equal(Number(await mark.locator('circle').getAttribute('cx')),x);
  assert.equal(await page.locator('#chart .ptlab').first().textContent(),'21');
  await page.click('#themeToggle');
  assert.equal(await mark.count(),1);
  if (process.env.QA_DIR) await page.locator('#chart').screenshot({path:process.env.QA_DIR+'/'+width+'-hourly-update.png'});
  await page.click('#dRange [data-range="week"]');
  await page.waitForSelector('#chart .updlab');
  assert.equal(await mark.count(),0);
  assert.deepEqual(calls,['week','hourly']);
  await page.click('#dRange [data-range="hourly"]');
  await page.click('#cmpBtn');
  await page.click('.cmp-opt[data-cmp-id="2"]');
  // 没有零点排名时只剩一条竖线，SVG 的几何宽度为零。
  await page.waitForSelector('.hourly-update[data-date="2026-12-28"] line',{state:'attached'});
  assert.equal(await mark.count(),2);
  assert.equal(await mark.locator('circle').count(),1);
  for (const cmp of [false,true]){
    const labels = page.locator('#chart .ptlab'+(cmp ? '.cmp' : ':not(.cmp)'));
    await labels.first().waitFor();
    assert.deepEqual(await labels.allTextContents(),cmp ? ['22','171'] : ['21','157']);
    assert.ok(await labels.evaluateAll((nodes,below)=>nodes.every(el=>{
      const hit = document.getElementById('chHit');
      const y = Number(hit.getAttribute('y')) + Number(hit.getAttribute('height'))*(Number(el.textContent)-1)/199;
      return below ? Number(el.getAttribute('y')) > y : Number(el.getAttribute('y')) < y;
    }),cmp));
  }
  await page.click('.cmp-remove');
  await page.click('#dCountry [data-country="all"]');
  await page.waitForSelector('.hourly-update[data-date="2026-12-28"] line',{state:'attached'});
  assert.equal(await mark.count(),2);
  await page.click('#dCountry [data-country="jp"]');
  await page.waitForFunction(()=>document.querySelectorAll('.hourly-update').length===1);
  await page.reload({waitUntil:'domcontentloaded'});
  await page.waitForFunction(()=>document.querySelectorAll('.hourly-update').length===1);
  assert.equal(await page.locator('#dCountry .on').getAttribute('data-country'),'jp');
  assert.equal(await mark.getAttribute('data-date'),'2026-12-28');
  await page.close();
  console.log('FGO hourly date marker OK',width);
}

async function verifyDailyWidth(browser,width){
  const page=await browser.newPage({viewport:{width,height:900}});
  page.setDefaultTimeout(5000);
  const id='1467190251', end=Date.UTC(2026,11,30,4);
  await page.clock.setFixedTime(new Date(end));
  await page.route('**/*',route=>{
    const u=new URL(route.request().url());
    if (u.origin!==origin) return route.fulfill({status:204});
    if (u.pathname==='/api/trend' || u.pathname.includes('/trends/')){
      const range=u.searchParams.get('range') || u.pathname.split('_').at(-1).split('.')[0];
      const points=Array.from({length:range==='year'?365:7},(_,i)=>[end-i*86400000,10+i%6]).reverse();
      return route.fulfill({json:{ok:true,game_id:id,country:'cn',range,series:[{id:'36',name:'总榜',points}]}});
    }
    return route.continue();
  });
  await page.goto(url+'#/game/'+id);
  const chartWidth=async()=>page.locator('#chart svg').evaluate(svg=>svg.getBoundingClientRect().width);
  const chip=range=>page.click('#dRange [data-range="'+range+'"]');
  const week=await chartWidth();
  await chip('year');
  const year=await chartWidth();
  if (width>1180) assert.ok(year>week);
  await chip('week');
  await chip('custom');
  assert.equal(await chartWidth(),year);
  await page.keyboard.press('Escape');
  assert.equal(await chartWidth(),week);
  await chip('custom');
  for (const day of [24,30]) await page.click('#datePop [data-date="2026-12-'+day+'"]');
  await page.click('.dp-apply');
  assert.match(await page.locator('#dRange .on').innerText(),/2026\.12\.24-12\.30/);
  assert.equal(await chartWidth(),year);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  await page.reload();
  assert.equal(await chartWidth(),year);
  await chip('week');
  assert.equal(await chartWidth(),week);
  await page.close();
  console.log('Daily range width OK',width,week,year);
}

async function verifyDetailReload(browser){
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const id='6762111285', stamp=Date.UTC(2026,11,30,4);
  await page.clock.setFixedTime(new Date(stamp));
  let releaseImages, releaseTrend, started;
  const images = new Promise(resolve=>releaseImages=resolve);
  const pending = new Promise(resolve=>releaseTrend=resolve);
  const refreshing = new Promise(resolve=>started=resolve);
  let imageCount=0, revision=1, slow=false;
  const game={id,name:'日服游戏',cols:['总榜','游戏'],rank:[6,2],appid:id,icon:origin+'/test-icon.png'};
  const cn={games:[{...game,appid:'',cols:[],rank:[]}]};
  await page.route('**/*',async route=>{
    const req=route.request(), u=new URL(req.url());
    if (req.resourceType()==='image'){
      imageCount++;
      await images;
      return route.abort().catch(()=>{});
    }
    if (u.pathname.endsWith('/api/data') || u.pathname.endsWith('/data.json')){
      return route.fulfill({json:{ok:true,fetched_ts:stamp/1000+revision,devices:{iphone:cn},
        countries:{cn,jp:{games:[game]}}}});
    }
    if (u.pathname.endsWith('/api/trend') || u.pathname.includes('/trends/')){
      if (slow){
        started();
        await pending;
        return route.fulfill({status:503,json:{ok:false}});
      }
      const range=u.searchParams.get('range') || u.pathname.split('_').at(-1).split('.')[0];
      return route.fulfill({json:{ok:true,game_id:id,country:'jp',range,
        series:[{id:'36',name:'总榜',points:[[stamp-86400000,12],[stamp,6]]}]}});
    }
    return u.origin===origin ? route.continue() : route.fulfill({status:204});
  });
  try {
    const open={waitUntil:'domcontentloaded'};
    const check=async range=>{
      await page.waitForSelector('#chart svg');
      assert.equal(await page.locator('#dCountry .on').getAttribute('data-country'),'jp');
      assert.equal(await page.locator('#dRange .on').getAttribute('data-range'),range);
    };
    await page.goto(url,open);
    await page.click('#countrySeg [data-country="jp"]');
    await page.click('.row[data-id="'+id+'"] a.gname');
    await check('week');
    await page.click('#dRange [data-range="month"]');
    await check('month');
    assert.ok(imageCount>0);
    await page.waitForFunction(()=>Object.keys(localStorage).some(k=>k.startsWith('qimai-trends-') && localStorage[k].includes('|jp|month')));
    revision++;
    slow=true;
    await page.reload(open);
    await Promise.race([refreshing,page.waitForSelector('#chart .chempty').then(()=>{throw Error('lost region')})]);
    await check('month');
    releaseTrend();
    await page.waitForSelector('#dRetry');
    await check('month');
    slow=false;
    await page.click('#dRetry');
    await check('month');
    assert.equal(await page.locator('#dRetry').count(),0);
    // No saved selection on a new direct link.
    await page.evaluate(()=>history.replaceState(null,''));
    await page.reload(open);
    await check('week');
  } finally {
    releaseImages();
    releaseTrend();
    await page.close();
  }
  console.log('Detail refresh, delayed images and trend recovery OK');
}

async function verifyPolling(browser){
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const html = await (await page.request.get(url)).text();
  const pages = html.includes('const STATIC_SITE = true;');
  const stamp = Date.now()/1000;
  const calls = [];
  let backup = 0, version = 1;
  const game = {id:'1',name:'测试',appid:'1',cols:['总榜','游戏']};
  await page.clock.install();
  await page.route('**/*', route=>{
    const u = new URL(route.request().url());
    if (route.request().isNavigationRequest()) return route.fulfill({contentType:'text/html', body:html});
    if (u.pathname.endsWith('data.json')){
      backup++;
      const group = {games:[{...game,rank:[9,9]}]};
      return route.fulfill({json:{ok:true,fetched_ts:stamp-5,devices:{iphone:group},countries:{cn:group}}});
    }
    if (u.pathname !== '/api/data') return route.fulfill({status:204});
    const q = u.searchParams;
    calls.push(Object.fromEntries(q));
    if (q.get('v') === String(version)) return route.fulfill({status:204});
    if (!q.has('compact')){
      const group = {games:[{...game,rank:[4,4]}]};
      return route.fulfill({json:{ok:true,fetched_ts:stamp+1,devices:{iphone:group},countries:{cn:group}}});
    }
    return route.fulfill({json:{ok:true, fetched_ts:stamp,rankBase:'games',rankVersion:String(version),
      catalog:q.has('base') ? undefined : {cn:[game]},ranks:{cn:[[version === 3 ? 'wrong' : '1',[version,version],'']]}}});
  });
  await page.goto(pages ? 'https://anchorfly.github.io/gachaRank/' : url);
  const check = n=>page.waitForFunction(rank=>document.querySelector('.rkno')?.textContent === String(rank) &&
    !document.querySelector('#refreshData').disabled, n);
  await check(1);
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
  await page.clock.fastForward(61000);
  await page.waitForFunction(()=>!document.querySelector('#refreshData').disabled);
  assert.match(calls[0].visit,/^[0-9a-f]{24}$/);
  assert.deepEqual(calls,[{compact:'1',visit:calls[0].visit,region:'cn',open:'1'},
    {compact:'1',base:'games',v:'1',visit:calls[0].visit,region:'cn'}]);
  assert.equal(backup, pages ? 1 : 0);
  await check(1);
  version = 2;
  await page.clock.fastForward(61000);
  await check(2);
  await page.reload();
  await check(2);
  assert.equal(calls.at(-1).v,'2');
  version = 3;
  await page.clock.fastForward(61000);
  await check(4);
  assert.deepEqual(calls.at(-1),{});
  await page.close();
  console.log('Polling / delta / cache recovery OK',pages ? 'Pages' : 'Render');
}

async function verifyCalendarRefresh(browser){
  const page = await browser.newPage({viewport:{width:390,height:850}});
  page.setDefaultTimeout(5000);
  const html = await (await page.request.get(url)).text();
  const pages = html.includes('const STATIC_SITE = true;');
  const stamp = Date.parse('2026-12-31T15:57:10Z')/1000;
  const id = '1611712418', day = '2026-12-31', icon = 'auto_123456789012345678901234.png';
  const game = {id,appid:id,name:'重返未来',cols:['总榜','游戏']};
  let checks=0, downloads=0;
  const windows=[], errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.clock.install({time:new Date(stamp*1000)});
  await page.route('**/*',route=>{
    const req=route.request(),u=new URL(req.url());
    if(req.isNavigationRequest())return route.fulfill({contentType:'text/html',body:html});
    if(u.pathname.endsWith('/data.json'))return route.fulfill({status:503});
    if(u.pathname==='/api/data'){
      checks++;
      if(checks>1)return route.fulfill({status:204,headers:{
        'X-Pickup-Version':'changed','X-Rank-Checked':JSON.stringify({cn:stamp+60}),
        'Access-Control-Expose-Headers':'X-Pickup-Version, X-Rank-Checked'}});
      return route.fulfill({json:{ok:true,fetched_ts:stamp-7200,rankVersion:'v',rankBase:'b',
        catalog:{cn:[game]},ranks:{cn:[[id,[3,1],'']]}}});
    }
    if(u.pathname==='/api/pickups'){
      downloads++;
      return route.fulfill({json:{ok:true,version:'changed',timelines:{[id]:{cn:[[day,'新角色',icon]]}},
        windows:{[id+'/cn']:{[day]:[stamp+100]}}}});
    }
    if(req.resourceType()==='image')return route.fulfill({contentType:'image/svg+xml',
      body:'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"></svg>'});
    const hourly=u.pathname.includes('hourly');
    if(hourly)windows.push(u.searchParams.get('window'));
    return route.fulfill({json:{ok:true,range:hourly?'hourly':'week',game_id:id,country:'cn',
      series:[{id:'36',name:'总榜',points:[[(stamp-3600)*1000,4],[stamp*1000,3]]}]}});
  });
  try {
    await page.goto(pages?'https://anchorfly.github.io/gachaRank/':url);
    await page.waitForSelector('.row a.gname');
    await page.clock.fastForward(61000);
    await page.waitForSelector('.cup-nm');
    assert.equal(await page.innerText('.cup-nm'),'新角色');
    assert.match(await page.innerText('#syncStatus'),/上次核对 2026-12-31 23:58:10/);
    if(pages)assert.equal(await page.getAttribute('.cup-ic','src'),'https://gacharank.onrender.com/up/'+icon);
    await page.click('.row a.gname');
    await page.waitForSelector('.stat.up strong');
    await page.waitForSelector('#chart svg path');
    await page.clock.fastForward(61000);
    await page.waitForSelector('.stat.up',{state:'detached'});
    await page.click('[data-range="hourly"]');
    await page.waitForSelector('#chart svg path');
    await page.clock.fastForward(61000);
    await page.waitForFunction(()=>history.state.detail.hourly.end==='2027-01-01');
    await page.waitForSelector('#chart svg path');
    assert.deepEqual(windows,['2026-12-29~2026-12-31','2026-12-30~2027-01-01']);
    assert.equal(downloads,1);
    assert.deepEqual(errors,[]);
    console.log('Live pickups / verified time / expiry / midnight OK',pages?'Pages':'Render');
  } finally {await page.close()}
}

// 用本地生成的页面模拟 Pages 域名，拦截全部请求，不访问线上服务。
async function verifyPages(browser) {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const response = await page.request.get(url);
  const html = await response.text();
  if (!html.includes('const STATIC_SITE = true;')) return page.close();
  const stamp = Date.now()/1000;
  let live = 3, backup = 1;
  await page.route('**/*', route=>{
    const u = new URL(route.request().url());
    if (route.request().isNavigationRequest()) return route.fulfill({contentType:'text/html', body:html});
    if (u.pathname.endsWith('data.json') || u.pathname === '/api/data'){
      const n = u.pathname === '/api/data' ? live : backup;
      if (!n) return route.fulfill({json:{ok:true, fetched_ts:stamp+100}});
      const group = {games:[{id:'1',name:'模拟排名',cols:['总榜','游戏'],rank:[n,n]}]};
      return route.fulfill({json:{ok:true, fetched_ts:stamp+n, devices:{iphone:group}, countries:{cn:group}}});
    }
    return route.fulfill({status:204});
  });
  await page.goto('https://anchorfly.github.io/gachaRank/');
  const check = n=>page.waitForFunction(rank=>document.querySelector('.rkno')?.textContent === String(rank), n);
  await check(3);
  backup = 6;
  await page.click('#refreshData');
  await check(6);
  live = 0;
  backup = 9;
  await page.click('#refreshData');
  await check(9);
  await page.close();
  console.log('Pages live/backup OK');
}

(async()=>{
  const paths = [
    process.env.CHROME_BIN,
    process.env.ProgramFiles + '/Google/Chrome/Application/chrome.exe',
    process.env['ProgramFiles(x86)'] + '/Microsoft/Edge/Application/msedge.exe',
  ];
  const browser = await chromium.launch({executablePath:paths.find(p=>p && existsSync(p))});
  try {
    await verifyCalendarRefresh(browser);
    for (const width of [1280,390]) await verifySharedPickups(browser,width);
    for (const width of [1280,390,320]) await verifyDetailScroll(browser,width);
    for (const width of [1280,390,320]) await verifyApps(browser,width);
    for (const width of [1280,390,320]) await verifyHourlyUpdates(browser,width);
    for (const width of [1920,390]) await verifyDailyWidth(browser,width);
    await verifyDetailReload(browser);
    await verifyPolling(browser);
    for (const width of [1280,390,320]) await verifyUma(browser,width);
    for (const width of [1280,390,320]) await verifyHolo(browser,width);
    for (const width of [1280,390,320]) await verifyHoloJong(browser,width);
    await verifyLaunchRegions(browser);
    for (const width of [1280,390,320]) await verify(browser,width);
    await verifyPages(browser);
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
