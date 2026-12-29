// 启动 serve.py --offline --no-browser 后，使用 node tests/browser.cjs http://127.0.0.1:8788/。
const assert = require('node:assert/strict');
const {existsSync} = require('node:fs');
const {chromium} = require('playwright-core');
const url = process.argv[2] || 'http://127.0.0.1:8788/';
const origin = new URL(url).origin;
assert.equal(new URL(url).hostname, '127.0.0.1');

async function verify(browser, width) {
  const page = await browser.newPage({viewport:{width, height:850}, hasTouch:width<600});
  page.setDefaultTimeout(5000);
  const errors = [];
  let hourlyRequests = 0;
  page.on('pageerror', error=> errors.push(error.message));
  page.on('console', message=>{ if (message.type()==='error') errors.push(message.text()); });
  await page.route('**/*', async route=>{
    const u = new URL(route.request().url());
    if (u.origin !== origin) return route.fulfill({status:204});
    if (u.pathname === '/api/hourly' || u.pathname.endsWith('_hourly.json')){
      hourlyRequests++;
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
  await page.click('[data-id="1467190251"] a.gname');
  await chart();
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
  if (hourlyRequests) await chart();
  else assert.match(await page.locator('#chart').innerText(), /未收录小时排名/);
  await page.click('[data-range="hourly"]');
  await page.waitForSelector('#datePop');
  await page.keyboard.press('Escape');
  await page.click('[data-range="custom"]');
  await page.waitForSelector('#datePop');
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
  const group = {games:[
    {id:'1',name:'当前排名',cols:['总榜','游戏'],rank:[2,1]},
    {id:'2',name:'缓存排名',cols:['总榜','游戏'],rank:[4,3],rank_status:'cached'},
    {id:'3',name:'数据暂缺',cols:[],rank:[],rank_status:'unavailable'},
    {id:'4',name:'真实未上榜',cols:['总榜','游戏'],rank:[null,null]},
    {id:'5',name:'无海外版本',appid:'',cols:[],rank:[]},
  ]};
  await page.route(/\/(?:api\/data|data\.json)(?:\?|$)/, route=>route.fulfill({json:{
    ok:true, fetched_ts:Date.now()/1000+1, need_rank:4, ok_rank:2,
    devices:{iphone:group}, countries:{cn:group}
  }}));
  await page.click('#refreshData');
  await page.waitForSelector('#syncStatus:text("2 条排名未更新")');
  assert.deepEqual(await page.locator('.sub-title').allTextContents(), ['未上榜','本次未取得排名','该地区暂无版本']);
  assert.equal(await page.locator('[data-id="2"] .rkno').getAttribute('title'), '沿用上次排名');
  assert.equal(await page.locator('[data-id="3"] .rkno').getAttribute('title'), '本次未取得排名');
  await checkLayout('partial');
  await page.route(/\/(?:api\/data|data\.json)(?:\?|$)/, route=>route.fulfill({json:{
    ok:true, fetched_ts:Date.now()/1000-3600, devices:{iphone:{games:[group.games[0]]}}
  }}));
  await page.click('#refreshData');
  await page.waitForSelector('#refreshData:enabled');
  assert.equal(await page.locator('.row[data-id]').count(),5);
  assert.deepEqual(errors, []);
  console.log(width+'px OK, '+total+' games');
  await page.close();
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
  assert.deepEqual(errors,[]);
  await page.close();
  console.log('Uma JP OK',width);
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
    for (const width of [1280,390,320]) await verifyUma(browser,width);
    for (const width of [1280,390,320]) await verify(browser,width);
    await verifyPages(browser);
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
