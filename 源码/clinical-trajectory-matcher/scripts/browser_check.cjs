// Real database UI regression; performs one lexical search and no doctor feedback.
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const fs=require('node:fs');
const assert=require('node:assert/strict');

(async()=>{
  const base=process.env.MATCHER_URL||'http://127.0.0.1:8765';
  const cases=await (await fetch(base+'/api/cases?from_start_date=2026-06-01')).json();
  const benchmark=JSON.parse(fs.readFileSync(process.env.MATCHER_BENCHMARK||'artifacts/search_replay_20261003.json','utf8'));
  const sample=benchmark.samples[Math.floor(benchmark.samples.length/2)];
  const meta=cases.find(c=>c.case_key===sample.case_id);
  assert(meta,'Run benchmark_search.py against the current dataset first');
  const browser=await chromium.launch({headless:true,executablePath:process.env.PLAYWRIGHT_EXECUTABLE_PATH||chromium.executablePath()});
  try{
    const page=await browser.newPage({viewport:{width:1440,height:1000}});
    const errors=[];page.on('pageerror',e=>errors.push(e.message));
    await page.goto(base);
    await page.waitForFunction(()=>document.getElementById('query-state').textContent.includes('观察日'));
    assert.equal(await page.locator('#case-select option').count(),cases.length);
    assert(cases.every(c=>c.first_date>='2026-06-01'));
    assert.equal(await page.locator('#history').count(),0);
    if(!await page.locator('#focus-options button').count()){
      assert.match(await page.locator('#focus-options').textContent(),/未提取出可检索的病症|待构建/);
      assert(await page.locator('#search').isDisabled());
    }
    const target=cases.find(c=>c.case_key!==meta.case_key&&c.first_date<=meta.last_date&&c.last_date>meta.last_date);
    if(target){
      await page.selectOption('#case-select',meta.case_key);
      await page.waitForFunction(label=>document.getElementById('selected-case').textContent.includes(label),meta.label);
      await page.selectOption('#case-select',target.case_key);
      assert.equal(await page.inputValue('#cutoff'),target.last_date);
    }
    await page.selectOption('#case-select',meta.case_key);
    await page.waitForFunction(()=>!document.getElementById('search').disabled);
    assert.equal(await page.inputValue('#cutoff'),meta.last_date);
    await page.selectOption('#strategy','lexical');
    await page.locator('#search').click();
    await page.locator('.candidate').first().waitFor({timeout:90000});
    const snapshot=()=>page.waitForFunction(()=>document.getElementById('query-scope').textContent.includes('本次匹配使用的输入 · 至'));
    await snapshot();await page.waitForFunction(()=>!document.getElementById('search').disabled);
    const id=await page.evaluate(()=>localStorage.getItem('matcher-last-result'));
    assert.equal(await page.locator('.candidate.strict').count(),0);
    const card=page.locator('.candidate').filter({has:page.locator('[data-evidence]')}).first();
    await card.locator('summary').nth(1).click();await card.locator('[data-evidence]').first().click();
    await page.locator('#evidence-dialog[open]').waitFor();
    assert((await page.locator('#evidence-content pre').textContent()).length>0);
    await page.locator('#close-evidence').click();
    const downloadPromise=page.waitForEvent('download');await page.locator('#export-result').click();
    const download=await downloadPromise;await download.saveAs('artifacts/browser-result.json');
    const result=JSON.parse(fs.readFileSync('artifacts/browser-result.json','utf8'));
    assert.equal(result.id,id);assert.equal(result.request.case_id,meta.case_key);assert(result.query_records.length>0);
    const marker='浏览器回归：仅模拟当前文本更新';
    await page.route(`**/api/cases/${meta.case_key}?*`,async route=>{
      const response=await route.fetch();const body=await response.json();
      body.records.forEach(r=>{r.fields.post_transfer_condition=marker;});
      await route.fulfill({response,json:body});
    });
    await page.reload();await snapshot();
    const refreshed=page.waitForResponse(r=>new URL(r.url()).pathname===`/api/cases/${meta.case_key}`);
    await page.locator('#refresh').click();await refreshed;
    assert(!(await page.locator('#query-timeline').textContent()).includes(marker));
    await page.locator('#cutoff').fill(meta.first_date);await page.locator('#cutoff').dispatchEvent('change');
    await page.waitForFunction(m=>document.getElementById('query-timeline').textContent.includes(m),marker);
    assert.equal(await page.locator('.candidate').count(),0);
    assert((await page.locator('#query-timeline .timeline-row > strong').allTextContents()).every(d=>d<=meta.first_date));
    await page.goto(base+'/?result='+id);await snapshot();
    assert(!(await page.locator('#query-timeline').textContent()).includes(marker));
    let release,entered;const gate=new Promise(r=>{release=r;});const requested=new Promise(r=>{entered=r;});
    const snapshotPath=`**/api/results/${id}/query`;
    await page.route(snapshotPath,async route=>{entered();await gate;await route.continue();});
    await page.reload();await requested;
    await page.locator('#cutoff').fill(meta.first_date);await page.locator('#cutoff').dispatchEvent('change');
    await page.waitForFunction(m=>document.getElementById('query-timeline').textContent.includes(m),marker);
    const late=page.waitForResponse(r=>new URL(r.url()).pathname===`/api/results/${id}/query`);
    release();await late;await page.waitForLoadState('networkidle');
    assert((await page.locator('#query-scope').textContent()).startsWith('当前输入'));
    assert((await page.locator('#query-timeline').textContent()).includes(marker));
    await page.unroute(snapshotPath);await page.unroute(`**/api/cases/${meta.case_key}?*`);
    await page.goto(base+'/?result='+id);await snapshot();
    assert.equal(await page.inputValue('#case-select'),meta.case_key);
    assert((await page.locator('#query-state').textContent()).includes(`${meta.records} 个观察日`));
    assert(await page.locator('#focus-options button').count()>0);
    await page.screenshot({path:'artifacts/test_desktop_after.png'});
    await page.setViewportSize({width:390,height:844});
    const matchOverflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1);
    await page.screenshot({path:'artifacts/test_mobile_after.png',fullPage:true});
    await page.locator('[data-tab="settings"]').click();await page.locator('#model-cards .model-card').first().waitFor();
    const settingsOverflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1);
    assert(!matchOverflow&&!settingsOverflow);assert.deepEqual(errors,[]);
    const report={passed:true,checked_at:new Date().toISOString(),result_id:id,strategy:'lexical',visible_cases:cases.length,
      checks:['query label','June start date filter','no recent-history panel','no-focus explanation','case cutoff reset','search through UI','evidence dialog','result export','saved input version','early cutoff','saved result URL','late snapshot ignored','desktop and mobile'],javascript_errors:errors,horizontal_overflow:matchOverflow||settingsOverflow};
    fs.writeFileSync('artifacts/browser_validation.json',JSON.stringify(report,null,2)+'\n');console.log(JSON.stringify(report));
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
