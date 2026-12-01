'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs');
const ui=require('./docs/status.js'),{parseHTML}=require('linkedom');
const calendar=JSON.parse(fs.readFileSync('state/calendars/2026.json'));
const today=new Date('2026-12-01T14:30:00+08:00');
// Fixed synthetic incident fixture; daily live state is mutable after watchdog updates.
const original={trade_date:'2026-12-01',status:'running',phase:'waiting_preclose',run_id:'fixture',capture_claimed:true,capture_owner_run_id:'fixture',preclose_captured:false,snapshots:{}};
test('fixed Dec1 orphan scenario cannot look forever capturing or zero',()=>{
 const before=JSON.stringify(original),v=ui.model(today,{calendar,live:original});
 assert.equal(v.state,'CAPTURE_INCOMPLETE');assert.equal(v.data,null);assert.equal(v.rows.length,0);
 assert.match(v.message,/不代表.*為零/);assert.equal(JSON.stringify(original),before);
 const d=parseHTML(fs.readFileSync('docs/index.html','utf8')).document;ui.render(d,v);
 assert.match(d.getElementById('headline').textContent,/逾時未完成/);
 assert.notEqual(d.getElementById('candidate-count').textContent,'0');
});
test('verified cancelled owner explains blocked backup without inventing results',()=>{
 const v=ui.model(today,{calendar,live:{...original,status:'failed_orphan_claim',capture_outcome:'CAPTURE_FAILED'}});
 assert.equal(v.state,'CAPTURE_FAILED');assert.match(v.headline,/原執行者已終止/);
 assert.match(v.message,/阻擋備援/);assert.equal(v.rows.length,0);
});
test('normal 1147 and 1300 waiting state and historical candidates remain intact',()=>{
 for(const time of ['11:47:00','13:00:00','13:18:00'])assert.equal(ui.model(new Date('2026-12-01T'+time+'+08:00'),{calendar,live:original}).state,'CAPTURING');
 const data=JSON.parse(fs.readFileSync('state/candidates/2026-11-17.json'));
 const v=ui.model(new Date('2026-11-17T23:59:59+08:00'),{calendar,data});
 assert.equal(v.rows.length,data.candidate_count);assert.equal(v.rows.length,17);
});
