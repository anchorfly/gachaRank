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
      const page=await browser.newPage({viewport:{width,height:930}});
      const errors=[];
      page.on('pageerror',err=>errors.push(err.message));
      page.setDefaultTimeout(6000);
      await page.goto(url+'admin');
      const snap=async name=>{
        assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
        if(process.env.QA_DIR)await page.screenshot({path:process.env.QA_DIR+'/'+width+'-'+name+'.png',fullPage:true});
      };
      await snap('login');
      await page.fill('#password',process.env.OWNER_TEST_PASSWORD);
      await page.check('#remember');
      await page.click('button[type=submit]');
      await page.waitForSelector('#plot svg');
      assert.equal(await page.locator('#online').innerText(),'2');
      await snap('panel');
      await page.click('#days');
      await page.click('[data-i="1"]');
      await page.click('#adjust');
      await page.fill('#mb','200');
      await page.click('#baseline .primary');
      assert.match(await page.innerText('#usage'),/200.00 MB/);
      await page.reload();
      await page.waitForSelector('#plot svg');
      await page.click('#logout');
      await page.waitForSelector('#login');
      assert.equal((await page.request.get(url+'admin/stats')).status(),401);
      assert.deepEqual(errors,[]);
      await page.close();
      console.log(width+'px login, panel, chart, calibration, reload, logout OK');
    }
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
