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
  ]};
  await page.route(/\/(?:api\/data|data\.json)(?:\?|$)/, route=>route.fulfill({json:{
    ok:true, fetched_ts:Date.now()/1000+1, need_rank:4, ok_rank:2,
    devices:{iphone:group}, countries:{cn:group}
  }}));
  await page.click('#refreshData');
  await page.waitForSelector('#syncStatus:text("2 条排名未更新")');
  assert.deepEqual(await page.locator('.sub-title').allTextContents(), ['未上榜','本次未取得排名']);
  assert.equal(await page.locator('[data-id="2"] .rkno').getAttribute('title'), '沿用上次排名');
  assert.equal(await page.locator('[data-id="3"] .rkno').getAttribute('title'), '本次未取得排名');
  await checkLayout('partial');
  assert.deepEqual(errors, []);
  console.log(width+'px OK, '+total+' games');
  await page.close();
}

(async()=>{
  const paths = [
    process.env.CHROME_BIN,
    process.env.ProgramFiles + '/Google/Chrome/Application/chrome.exe',
    process.env['ProgramFiles(x86)'] + '/Microsoft/Edge/Application/msedge.exe',
  ];
  const browser = await chromium.launch({executablePath:paths.find(p=>p && existsSync(p))});
  try {
    for (const width of [1280,390,320]) await verify(browser,width);
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
