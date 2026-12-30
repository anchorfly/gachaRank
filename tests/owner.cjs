// Only connects to a test instance on loopback with a temporary test password.
const assert=require('node:assert/strict');
const {chromium}=require('playwright-core');
const {existsSync}=require('node:fs');
const url=process.argv[2];
assert.equal(new URL(url).hostname,'127.0.0.1');
(async()=>{
  const browser=await chromium.launch({executablePath:[process.env.CHROME_BIN,
    process.env.ProgramFiles+'/Google/Chrome/Application/chrome.exe',
    process.env['ProgramFiles(x86)']+'/Microsoft/Edge/Application/msedge.exe'].find(p=>p&&existsSync(p))});
  try{
    for(const width of [1280,390,320]){
      const page=await browser.newPage({viewport:{width,height:930},colorScheme:'dark'});
      const errors=[];
      page.on('pageerror',err=>errors.push(err.message));
      page.setDefaultTimeout(6000);
      await page.goto(url+'admin');
      const checkTheme=async theme=>{
        assert.equal(await page.locator('html').getAttribute('data-theme'),theme);
        assert.equal(await page.locator('#theme').getAttribute('aria-pressed'),String(theme==='dark'));
        assert.equal(await page.evaluate(()=>getComputedStyle(document.documentElement).colorScheme),theme);
      };
      await checkTheme('dark');
      await page.emulateMedia({colorScheme:'light'});
      await page.waitForSelector('html[data-theme=light]');
      await page.evaluate(()=>localStorage.setItem('qimai-theme','dark'));
      await page.reload();
      await checkTheme('dark');
      await page.click('#theme');
      await checkTheme('light');
      const snap=async name=>{
        assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
        if(process.env.QA_DIR)await page.screenshot({path:process.env.QA_DIR+'/'+width+'-'+name+'.png',fullPage:true});
      };
      await snap('login');
      await page.evaluate(()=>localStorage.setItem('qimai-theme','light'));
      await page.click('#theme');
      await checkTheme('dark');
      await snap('login-dark');
      await page.fill('#password',process.env.OWNER_TEST_PASSWORD);
      await page.check('#remember');
      await page.click('button[type=submit]');
      await page.waitForSelector('#plot svg');
      assert.equal(await page.locator('#online').innerText(),'2');
      await checkTheme('dark');
      assert.equal(await page.locator('#probes tr').count(),5);
      assert.match(await page.innerText('#crawlCount'),/^[0-9,]+$/);
      await page.waitForSelector('#requestTrend svg');
      assert.equal(await page.locator('#probes tr td').count(),20);
      assert.ok(await page.locator('#requestKinds progress').count()>=5);
      assert.equal(await page.locator('#requestKinds progress').evaluateAll(items=>items.reduce((n,i)=>n+i.value,0)),
        Number((await page.innerText('#crawlCount')).replaceAll(',','')));
      if(process.env.CRAWL_SHOTS)await page.locator('.crawl').screenshot({path:process.env.CRAWL_SHOTS+'/'+width+'-health.png'});
      await snap('panel-dark');
      const chartColor=()=>page.locator('#plot text').first().evaluate(n=>getComputedStyle(n).fill);
      const dark=await chartColor();
      await page.click('#theme');
      await checkTheme('light');
      assert.notEqual(await chartColor(),dark);
      await snap('panel');
      await page.click('#theme');
      await checkTheme('dark');
      assert.equal(await page.evaluate(()=>localStorage.getItem('qimai-theme')),'light');
      await page.click('#days');
      await page.click('[data-i="1"]');
      await page.click('#adjust');
      await snap('dialog-dark');
      await page.fill('#mb','200');
      await page.click('#baseline .primary');
      assert.match(await page.innerText('#usage'),/200.00 MB/);
      await page.reload();
      await page.waitForSelector('#plot svg');
      await checkTheme('dark');
      const stats=async()=> (await (await page.request.get(url+'admin/stats')).json()).today;
      const before=await stats();
      const calls=[];
      await page.route('**/*',route=>{
        const u=new URL(route.request().url());
        if(u.origin!==new URL(url).origin)return route.abort();
        calls.push(u);
        return route.continue();
      });
      await page.click('.personal-link');
      await page.waitForSelector('.personal-bar');
      await page.waitForSelector('.row[data-id="1467190251"]');
      assert.equal(await page.locator('.row[data-id="6753338465"]').count(),0);
      await snap('personal');
      await page.click('#refreshData');
      await page.waitForSelector('#refreshData:enabled');
      await page.click('[data-id="1467190251"] a.gname');
      await page.waitForSelector('#chart svg path');
      await page.click('#dRange [data-range="hourly"]');
      await page.waitForSelector('#chart svg path');
      await page.click('#cmpBtn');
      await page.fill('#cmpSearch','星穹');
      await page.click('.cmp-opt[data-cmp-id="1523037824"]');
      await page.waitForFunction(()=>document.querySelectorAll('#chart svg path').length>=2);
      assert(calls.every(u=>u.pathname.startsWith('/admin/')));
      for(const api of ['data','hourly','trend']){
        assert(calls.some(u=>u.pathname==='/admin/test/api/'+api),api);
      }
      assert(calls.every(u=>!['visit','open','region'].some(k=>u.searchParams.has(k))));
      assert.deepEqual(await stats(),before);
      await page.click('.personal-bar a');
      await page.waitForSelector('#plot svg');
      await page.click('#logout');
      await page.waitForSelector('#login');
      await checkTheme('dark');
      assert.equal((await page.request.get(url+'admin/stats')).status(),401);
      if(width===390){
        await page.goto(url+'admin/test/#/game/1467190251');
        await page.fill('#password',process.env.OWNER_TEST_PASSWORD);
        await page.click('button[type=submit]');
        await page.waitForSelector('#chart svg path');
        assert.deepEqual(await stats(),before);
      }
      assert.deepEqual(errors,[]);
      await page.close();
      console.log(width+'px login, panel, chart, calibration, private ranking, logout OK');
    }
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
