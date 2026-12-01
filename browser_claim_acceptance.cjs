// Offline browser checks: fixed synthetic incident states + saved historical candidates.
const fs=require('node:fs'),path=require('node:path'),http=require('node:http'),assert=require('node:assert/strict');
const {chromium,devices}=require('playwright');
const calendar=JSON.parse(fs.readFileSync('state/calendars/2026.json'));
// Fixed synthetic incident fixture; daily live state is mutable after watchdog updates.
const original={trade_date:'2026-12-01',status:'running',phase:'waiting_preclose',run_id:'fixture',capture_claimed:true,capture_owner_run_id:'fixture',preclose_captured:false,snapshots:{}};
const historical=JSON.parse(fs.readFileSync('state/candidates/2026-11-17.json'));
const out='browser-results/claim';fs.mkdirSync(out,{recursive:true});
const server=http.createServer((req,res)=>{
 const pathname=new URL(req.url,'http://local').pathname;
 const file=path.join(__dirname,'docs',pathname==='/'?'index.html':pathname);
 if(!file.startsWith(path.join(__dirname,'docs')+path.sep)){res.writeHead(403).end();return;}
 try{res.setHeader('Content-Type',file.endsWith('.js')?'application/javascript':file.endsWith('.css')?'text/css':'text/html');res.end(fs.readFileSync(file));}
 catch{res.writeHead(404).end();}
});
async function main(){
 await new Promise(r=>server.listen(0,'127.0.0.1',r));
 const browser=await chromium.launch(process.env.CHROMIUM_EXECUTABLE?{executablePath:process.env.CHROMIUM_EXECUTABLE}:{});
 const checks=[];
 try{
  for(const [device,options] of [['desktop',{viewport:{width:1440,height:1000}}],['iphone-emulation',{...devices['iPhone 13']}]] ){
   for(const scene of ['actual-orphan-overdue','verified-owner-cancelled','normal-armed','historical-17']){
    const date=scene==='historical-17'?'2026-11-17':'2026-12-01';
    const time=scene==='normal-armed'?'13:00:00':scene==='historical-17'?'23:59:59':'14:30:00';
    const live=scene==='verified-owner-cancelled'?{...original,status:'failed_orphan_claim',capture_outcome:'CAPTURE_FAILED'}:original;
    const context=await browser.newContext({...options,timezoneId:'Asia/Taipei'});
    await context.addInitScript(fixed=>{const Real=Date;window.Date=class extends Real{constructor(...args){super(...(args.length?args:[fixed]));}static now(){return new Real(fixed).getTime();}}},date+'T'+time+'+08:00');
    const denied=[];
    await context.route('**/*',route=>{
     const url=route.request().url();
     if(url.startsWith('http://127.0.0.1:'))return route.continue();
     if(url.startsWith('https://raw.githubusercontent.com/')){
      if(url.includes('/state/calendars/'))return route.fulfill({json:calendar});
      if(url.includes('/state/live/'))return route.fulfill({json:live});
      if(url.includes('/state/candidates/')&&scene==='historical-17')return route.fulfill({json:historical});
      return route.fulfill({status:404,body:'No fixture'});
     }
     denied.push(url);return route.abort();
    });
    const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
    await page.goto('http://127.0.0.1:'+server.address().port+'/');
    await page.waitForFunction(()=>window.TailDashboardView?.state);
    const headline=await page.locator('#headline').innerText();
    if(scene==='actual-orphan-overdue')assert.match(headline,/逾時未完成/);
    if(scene==='verified-owner-cancelled')assert.match(headline,/原執行者已終止/);
    if(scene==='normal-armed')assert.match(headline,/擷取中/);
    if(scene==='historical-17')assert.equal(await page.locator('#candidate-count').textContent(),'17');
    else assert.notEqual(await page.locator('#candidate-count').textContent(),'0');
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=document.documentElement.clientWidth),true);
    assert.deepEqual(errors,[]);assert.deepEqual(denied,[]);
    await page.screenshot({path:path.join(out,device+'-'+scene+'.png'),fullPage:false});
    checks.push({device,scene,result:'PASS',headline,real_market_acceptance:false});
    await context.close();
   }
  }
 }finally{await browser.close();}
 fs.writeFileSync(path.join(out,'acceptance.json'),JSON.stringify({checks,market_requests:0,real_market_acceptance:false},null,2));
 console.log(JSON.stringify({result:'PASS',checks:checks.length}));
}
main().catch(e=>{console.error(e);process.exitCode=1}).finally(()=>server.close());
