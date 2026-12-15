(function(root){
  'use strict';
  const RAW='https://raw.githubusercontent.com/gxaawill2-ui/tw-close-auction-mis-probe/main/';
  const TYPES=['AB_converged','AC_converged','BC_converged','A_1330_fresh_candidate','TARGETED_converged'];
  function taipei(now){
    const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).formatToParts(now);
    const p=Object.fromEntries(parts.map(x=>[x.type,x.value]));
    return {date:p.year+'-'+p.month+'-'+p.day,clock:p.hour+':'+p.minute+':'+p.second,year:Number(p.year)};
  }
  function tradingDay(date,calendar){
    if(!calendar||calendar.year!==Number(date.slice(0,4))||!Array.isArray(calendar.closed_dates))return null;
    const day=new Date(date+'T12:00:00+08:00').getUTCDay();
    return day!==0&&day!==6&&!calendar.closed_dates.includes(date);
  }
  function validate(data,date,now){
    if(!data||data.trade_date!==date)throw new Error('結果日期不符');
    if(data.status!=='RESEARCH_ONLY'||data.validated!==false||!['COMPLETE','PARTIAL'].includes(data.completion_status))throw new Error('研究結果尚未完成');
    const generated=new Date(data.generated_at);
    if(!Number.isFinite(generated.getTime())||taipei(generated).date!==date||generated>now)throw new Error('產生時間不符');
    if(data.revision!==undefined){
      if(!Number.isInteger(data.revision)||data.revision<1||!Number.isInteger(data.evidence_sequence)||data.evidence_sequence<1||!(/^[a-f0-9]{64}$/).test(data.content_hash||''))throw new Error('更新版本不完整');
      for(const key of ['published_at','updated_at'])if(data[key]&&(!Number.isFinite(new Date(data[key]).getTime())||new Date(data[key])>now||taipei(new Date(data[key])).date!==date))throw new Error('更新時間不符');
      for(const list of [data.unknown_candidate_list||[],data.withdrawals||[]])if(!Array.isArray(list)||list.some(r=>!/^\d{4}$/.test(r.code)))throw new Error('更新名單不完整');
    }
    const c=data.coverage||{},values=[c.tradable_universe,c.research_calculable,c.unknown];
    if(values.some(x=>!Number.isInteger(x)||x<0)||values[0]<=0||values[1]+values[2]!==values[0])throw new Error('涵蓋資料不完整');
    if(!Array.isArray(data.candidate_list)||data.candidate_count!==data.candidate_list.length||data.candidate_count>values[1])throw new Error('名單筆數不符');
    const keys=new Set();
    for(const row of data.candidate_list){
      const key=row.market+':'+row.code,pre=Number(row.P_before),close=Number(row.P_close),pct=Number(row.tail_return_pct);
      if(keys.has(key)||!/^\d{4}$/.test(row.code)||!row.name||row.validated!==false||!TYPES.includes(row.P_close_convergence_type)||!['HIGH_RESEARCH','MEDIUM_RESEARCH'].includes(row.confidence_level))throw new Error('候選資料不完整');
      keys.add(key);
      if(!Number.isFinite(pre)||!Number.isFinite(close)||pre<=0||close<=0||!Number.isFinite(pct)||Math.abs(pct)<3||Math.abs((close/pre-1)*100-pct)>1e-8)throw new Error('尾盤漲跌幅不符');
      if(!/^\d\d:\d\d:\d\d$/.test(row.P_before_trade_time)||row.P_before_trade_time<'09:00:00'||row.P_before_trade_time>='13:25:00'||!/^\d\d:\d\d:\d\d$/.test(row.P_close_trade_time))throw new Error('成交時間不符');
      if(row.volume_unit!=='張')throw new Error('成交量單位不符');
      const volume=[row.closing_auction_volume,row.intraday_total_volume,row.closing_volume_ratio_pct];
      if(row.volume_status==='MIS_EVIDENCE_CONFIRMED'){
        const [last,total,ratio]=volume.map(Number);
        if(volume.some(v=>v===null||v===undefined)||!volume.every(v=>Number.isFinite(Number(v)))||last<=0||last>total||Math.abs(last/total*100-ratio)>1e-8)throw new Error('成交量證據不符');
      }else if(volume.some(v=>v!==null))throw new Error('未驗證成交量必須留空');
    }
    return data;
  }
  function acceptRevision(current,incoming){
    if(!current)return incoming;
    if(current.trade_date!==incoming.trade_date||String(current.capture_run_id)!==String(incoming.capture_run_id))throw new Error('來源日期或擷取批次衝突');
    if(current.revision!==undefined||incoming.revision!==undefined){
      if(!Number.isInteger(incoming.revision)||incoming.revision<1||!Number.isInteger(incoming.evidence_sequence)||incoming.evidence_sequence<1||!(/^[a-f0-9]{64}$/).test(incoming.content_hash||''))throw new Error('更新版本不完整');
      if(current.revision!==undefined){
        if(incoming.revision<current.revision||incoming.evidence_sequence<current.evidence_sequence)throw new Error('拒絕舊版本資料');
        if(incoming.revision===current.revision&&incoming.content_hash!==current.content_hash)throw new Error('同版資料衝突');
        if(incoming.revision>current.revision&&incoming.evidence_sequence===current.evidence_sequence)throw new Error('證據序號未更新');
      }
    }
    if(new Date(incoming.generated_at)<new Date(current.generated_at))throw new Error('拒絕較早產生的資料');
    if(new Date(incoming.updated_at||incoming.generated_at)<new Date(current.updated_at||current.generated_at))throw new Error('拒絕較早更新的資料');
    return incoming;
  }
  // Display-only warnings. These never select, reject, or rewrite a stock.
  function systemWarnings(data,live,t){
    const warnings=[];
    if((data&&data.capture_outcome==='CAPTURE_FAILED')||(live&&(live.capture_outcome==='CAPTURE_FAILED'||/^failed/.test(live.status||'')||live.status==='missing_incomplete'||live.capture_completion?.core_capture_complete===false)))warnings.push('正式擷取未完整完成，可能影響候選；請查看資料診斷。');
    if(live?.status==='running'&&t.clock>='13:40:00')warnings.push('正式選股流程逾時仍未完成，不能視為今日無候選。');
    if(live?.universe_audit_status&&live.universe_audit_status!=='OFFICIAL_SOURCES_DATE_CHECKED')warnings.push('股票池來源不完整，可能漏選。');
    if(live?.candidate_publication?.status==='FAILED')warnings.push(data&&live.run_id&&String(live.run_id)===String(data.capture_run_id)?'同次擷取已有發布結果，另有發布嘗試失敗，請留意更新時間。':'今日候選發布失敗；目前顯示的已發布版本可能尚未包含最新結果。');
    if(data){
      const c=data.coverage;
      if(data.candidate_list.some(r=>r.official_price_result==='MISMATCH'))warnings.push('有候選收盤價與官方盤後資料不符，請查看資料診斷。');
      // At least 50 stocks AND 5% of the universe: warning threshold only.
      if(c.research_calculable===0||(c.unknown>=50&&c.unknown/c.tradable_universe>=0.05))warnings.push('大量股票尚缺必要證據，候選可能有遺漏；請查看進階資料診斷。'+(c.tradable_universe>0?' 可計算 '+c.research_calculable+'／'+c.tradable_universe+' 檔（'+(100*c.research_calculable/c.tradable_universe).toFixed(1)+'%），尚缺 '+c.unknown+' 檔。':''));
      if(live&&String(live.run_id)===String(data.capture_run_id)&&Number.isInteger(live.universe_count)&&live.universe_count!==c.tradable_universe)warnings.push('發布名單與正式股票池範圍不一致，請查看資料診斷。');
    }else if(t.clock>='13:40:00')warnings.push('今日候選尚未成功載入或發布，不能視為今日無候選；請查看資料診斷。');
    return warnings;
  }
  function model(now,input){
    const t=taipei(now),trade=tradingDay(t.date,input.calendar),live=input.live&&input.live.trade_date===t.date?input.live:null;
    let data=null,error=input.error||'',state,headline,message;
    if(input.data){try{data=validate(input.data,t.date,now);}catch(e){error=e.message;}}
    if(trade===false){state='CLOSED';headline='今日休市';message='休市日不顯示其他日期的股票。';data=null;}
    else if(data){
      state=data.completion_status==='PARTIAL'||data.coverage.unknown>0?'PARTIAL':'READY';
      headline=data.candidate_count?'今日 '+data.candidate_count+' 檔符合尾盤 ±3%':'今日無符合 ±3% 的股票';
      message=data.candidate_count&&data.candidate_list.every(r=>r.selection_status==='MIS_CONFIRMED')?'MIS 多次確認通過；官方盤後核對另列。':'已顯示當日研究結果；官方盤後核對另列。';
      if(!data.candidate_count&&state==='PARTIAL')headline='今日尚無符合 ±3% 的已確認候選';
      if(data.candidate_count===0&&state==='READY')state='ZERO_CANDIDATES';
    }else if(error){state='UPDATE_FAILED';headline='資料更新失敗／尚無當日結果';message='稍後自動重試；不以昨日資料代替今日。';}
    else if(live&&live.status==='failed_orphan_claim'){state='CAPTURE_FAILED';headline='今日選股未完成：原執行者已終止';message='原執行權阻擋備援，沒有當日可發布結果；不代表符合 ±3% 的股票為零。';}
    else if(live&&(/^failed/.test(live.status||'')||live.status==='missing_incomplete'||live.capture_outcome==='CAPTURE_FAILED'||live.capture_completion?.core_capture_complete===false)){state='CAPTURE_FAILED';headline='今日擷取未完成';message='必要資料不足，尚無可發布的當日結果。';}
    else if(live?.candidate_publication?.status==='FAILED'){state='PUBLICATION_FAILED';headline='今日候選發布失敗';message='尚無可讀取的當日結果，不代表沒有候選。';}
    else if(live&&live.status==='running'&&t.clock>='13:40:00'){state='CAPTURE_INCOMPLETE';headline='今日選股逾時未完成';message='執行狀態尚未更新；沒有當日可發布結果，不代表符合 ±3% 的股票為零。';}
    else if(live&&live.status==='running'){state='CAPTURING';headline='今日尾盤資料擷取中';message='名單產生後自動顯示，無須重新整理。';}
    else if(trade===true&&t.clock>='13:40:00'){state='PUBLICATION_OVERDUE';headline='今日結果逾時未發布';message='尚無可讀取的當日結果，不代表沒有候選。';}
    else if(live&&['CAPTURE_SUCCESS','CAPTURE_PARTIAL'].includes(live.capture_outcome)){state='PUBLISHING_DELAY';headline='研究結果發布中／尚無當日結果';message='擷取已完成，正在等待公開名單；這不代表今日沒有候選。';}
    else if(trade===null){state='UNKNOWN_CALENDAR';headline='尚無當日結果';message='交易日狀態暫未確認；取得資料後自動更新。';}
    else {state=t.clock<'09:00:00'?'BEFORE_OPEN':'WAITING';headline='今日尚未產生尾盤研究資料';message=t.clock<'09:00:00'?'尚未開盤；尾盤研究名單預計約 13:35 更新。':'尾盤研究名單預計約 13:35 更新。';}
    if(data&&data.revision!==undefined){
      const pending=Array.isArray(data.unknown_candidate_list)?data.unknown_candidate_list:[];
      const removed=Array.isArray(data.withdrawals)?data.withdrawals:[];
      if(pending.length&&data.candidate_count===0)headline='今日尚無符合 ±3% 的已確認候選';
      if(removed.length)message+=' 已撤回：'+removed.map(r=>r.code+(r.reason==='UNKNOWN'?'（待確認）':'')).join('、')+'。';
    }
    return {today:t.date,clock:t.clock,isTradingDay:trade,state,headline,message,data,error,
      warnings:trade===false?[]:systemWarnings(data,live,t),
      rows:data?[...data.candidate_list].sort((a,b)=>Math.abs(Number(b.tail_return_pct))-Math.abs(Number(a.tail_return_pct))||a.code.localeCompare(b.code)):[]};
  }
  function polling(now){const t=taipei(now);return t.clock>='13:30:00'&&t.clock<'13:40:00'?20000:60000;}
  function number(value,decimals=2){return value===null||value===undefined?'—':new Intl.NumberFormat('zh-TW',{maximumFractionDigits:decimals}).format(Number(value));}
  function escape(value){return String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
  function priceLabel(row){return {MATCH:'收盤價一致',MISMATCH:'收盤價不符',UNAVAILABLE:'官方缺資料',PENDING:'待盤後核對'}[row.official_price_result]||'待盤後核對';}
  function confidence(row){if(row.selection_status==='MIS_CONFIRMED')return 'MIS 多次確認通過';return row.confidence_level==='HIGH_RESEARCH'?'高 · 研究':'中 · 研究';}
  function volume(row,key,unit){return row[key]===null?'— <small>未驗證</small>':number(row[key],3)+(unit?' <small>'+unit+'</small>':'');}
  const SORT_FIELDS={closing_auction_volume:'最後一盤量（張）',intraday_total_volume:'全日盤中量（張）',closing_volume_ratio_pct:'收盤量占比'};
  function sortValue(row,key){
    const value=row[key];
    return row.volume_status==='MIS_EVIDENCE_CONFIRMED'&&value!==null&&value!==undefined&&String(value).trim()!==''&&Number.isFinite(Number(value))?Number(value):null;
  }
  function sortRows(rows,sort){
    if(!sort||!Object.hasOwn(SORT_FIELDS,sort.key))return [...rows];
    return rows.map((row,index)=>({row,index,value:sortValue(row,sort.key)})).sort((a,b)=>{
      if(a.value===null||b.value===null)return a.value===b.value?a.index-b.index:a.value===null?1:-1;
      return (sort.direction==='asc'?a.value-b.value:b.value-a.value)||a.index-b.index;
    }).map(x=>x.row);
  }
  function nextSort(sort,key){return {key,direction:sort?.key===key&&sort.direction==='desc'?'asc':'desc'};}
  function bindSort(doc,getSort,onChange){
    for(const button of doc.querySelectorAll('[data-sort-key]'))button.addEventListener('click',()=>onChange(nextSort(getSort(),button.dataset.sortKey)));
    doc.getElementById('mobile-sort-field').addEventListener('change',event=>onChange({key:event.target.value,direction:'desc'}));
    doc.getElementById('mobile-sort-direction').addEventListener('click',()=>{
      const sort=getSort();onChange(nextSort(sort,sort?.key||'closing_auction_volume'));
    });
  }
  function render(doc,view,sort=null){
    const set=(id,text)=>{doc.getElementById(id).textContent=text;};
    set('today',view.today+' · 台北');set('market-state',view.isTradingDay===false?'休市':view.isTradingDay===true?'交易日':'交易日待確認');
    set('headline',view.headline);set('message',view.message);
    const warning=doc.getElementById('system-warning');
    if(warning){warning.textContent=(view.warnings||[]).join(' ');warning.hidden=!warning.textContent;}
    set('network',view.error?'資料更新失敗：'+view.error+'。將自動重試；已載入的當日資料保留原更新時間。':'');
    const data=view.data,c=data&&data.coverage;
    const pending=doc.getElementById('pending-details');
    if(pending)pending.textContent=data?.unknown_candidate_list?.length?'候選證據待確認：'+data.unknown_candidate_list.map(r=>r.code).join('、')+'。':'';
    set('candidate-count',data?number(data.candidate_count,0):'—');
    for(const [id,key] of [['universe','tradable_universe'],['calculable','research_calculable'],['unknown','unknown']])set(id,c?number(c[key],0):'—');
    const stamp=x=>x?new Intl.DateTimeFormat('zh-TW',{timeZone:'Asia/Taipei',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(new Date(x)):'—';
    set('updated','最近資料更新：'+stamp(data&&(data.updated_at||data.published_at))+'（台北）');
    set('generated','研究名單產生時間：'+stamp(data&&data.generated_at)+'（台北）');
    const desktop=[],mobile=[];
    for(const row of sortRows(view.rows,sort)){
      const positive=Number(row.tail_return_pct)>0,tail=(positive?'+':'')+Number(row.tail_return_pct).toFixed(2)+'%',color=positive?'up':'down';
      const name=escape(row.name),code=escape(row.code),market=row.ex==='tse'?'上市':'上櫃';
      const time=escape(row.P_close_trade_time),delayed=time>'13:30:00'?'<span class="delayed">延後收盤</span>':'';
      const type=escape(row.P_close_convergence_type.replace('_converged','').replace('A_1330_fresh_candidate','A 13:30'));
      const level=row.confidence_level==='MEDIUM_RESEARCH'?' medium':'',label=priceLabel(row),priceClass=row.official_price_result==='MATCH'?' match':row.official_price_result==='MISMATCH'?' mismatch':'';
      const last=volume(row,'closing_auction_volume','張'),total=volume(row,'intraday_total_volume','張'),ratio=volume(row,'closing_volume_ratio_pct','%');
      const volStatus=row.volume_status==='MIS_EVIDENCE_CONFIRMED'?'成交量：MIS 證據一致':'成交量：未驗證';
      desktop.push('<tr data-code="'+code+'"><td><span class="stock-name">'+name+'</span><span class="stock-code">'+code+'</span></td><td>'+market+'</td><td class="tail '+color+'">'+tail+'</td><td>'+number(row.P_before,4)+'</td><td>'+number(row.P_close,4)+'</td><td>'+time+delayed+'</td><td>'+last+'</td><td>'+total+'</td><td>'+ratio+'</td><td class="candidate-check"><span class="badge'+priceClass+'">'+label+'</span></td><td class="candidate-check"><span class="badge'+level+'">'+confidence(row)+' · '+type+'</span><span class="volume-note">'+volStatus+'</span></td></tr>');
      mobile.push('<article class="candidate-card" data-code="'+code+'"><div class="card-heading"><div><h3><span class="stock-code">'+code+'</span>'+name+'</h3><div class="market">'+market+'</div></div><div><div class="tail '+color+'">'+tail+'</div><span class="tail-label">尾盤漲跌幅</span></div></div><div class="card-metrics">'+[['13:25 前價',number(row.P_before,4)],['收盤價',number(row.P_close,4)],['最後成交時間',time+delayed],['最後一盤量',last],['全日盤中量',total],['收盤量占比',ratio]].map(([label,value])=>'<div class="metric"><span>'+label+'</span><strong>'+value+'</strong></div>').join('')+'</div><div class="card-footer"><div class="confidence"><span class="badge'+level+'">'+confidence(row)+' · '+type+'</span></div><span class="badge'+priceClass+'">'+label+'</span></div><div class="card-volume-status">'+volStatus+' · RESEARCH_ONLY</div></article>');
    }
    for(const [id,html] of [['desktop-list',desktop.join('')],['mobile-list',mobile.join('')]]){
      const element=doc.getElementById(id);if(element.dataset.rendered!==html){element.innerHTML=html;element.dataset.rendered=html;}
    }
    doc.getElementById('desktop-wrap').hidden=!view.rows.length;doc.getElementById('empty').hidden=Boolean(view.rows.length);
    doc.getElementById('mobile-sort').hidden=!view.rows.length;
    set('sort-summary',sort?SORT_FIELDS[sort.key]+' '+(sort.direction==='asc'?'↑ 由小到大':'↓ 由大到小'):'依漲跌幅絕對值排序');
    for(const button of doc.querySelectorAll('[data-sort-key]')){
      const active=sort?.key===button.dataset.sortKey,arrow=active?(sort.direction==='asc'?'↑':'↓'):'⇅';
      button.querySelector('.sort-arrow').textContent=arrow;
      button.closest('th').setAttribute('aria-sort',active?(sort.direction==='asc'?'ascending':'descending'):'none');
    }
    // The placeholder keeps the initial absolute-return order explicit on mobile.
    for(const option of doc.getElementById('mobile-sort-field').querySelectorAll('option')){
      if(option.value===(sort?.key||''))option.setAttribute('selected','');else option.removeAttribute('selected');
    }
    const field=doc.getElementById('mobile-sort-field');if(field.value!==(sort?.key||''))field.value=sort?.key||'';
    set('mobile-sort-direction',sort?.direction==='asc'?'↑ 由小到大':'↓ 由大到小');
    set('empty',view.headline);
  }
  const fallbackAfter=new Map();
  async function read(path,now,optional=false,expected=false){
    async function request(url,headers={}){
      const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),8000);
      try{
        const response=await fetch(url,{headers,cache:'no-store',signal:controller.signal});
        if(response.status===404&&optional)return null;
        if(!response.ok)throw Object.assign(new Error('HTTP '+response.status),{status:response.status});
        const body=await response.json();
        if(!body)throw new Error('資料格式錯誤');
        return body;
      }finally{clearTimeout(timer);}
    }
    let missing=false;
    try{
      const data=await request(RAW+path+'?v='+Math.floor(now.getTime()/polling(now)));
      if(data||!expected)return data;
      missing=true;
    }catch(e){if(e.status&&e.status<500)throw e;}
    if((fallbackAfter.get(path)||0)>now.getTime())throw new Error('暫時無法確認最新資料');
    fallbackAfter.set(path,now.getTime()+300000);
    const backup=await request('https://api.github.com/repos/gxaawill2-ui/tw-close-auction-mis-probe/contents/'+path+'?ref=main',
      {Accept:'application/vnd.github.raw+json'});
    if(!backup&&!missing)throw new Error('備援來源尚無資料');
    return backup;
  }
  const api={read,taipei,tradingDay,validate,model,polling,number,render,sortRows,nextSort,bindSort,acceptRevision,RAW};
  if(typeof module!=='undefined'&&module.exports){module.exports=api;return;}
  root.TailDashboard=api;
  let calendar=null,calendarYear=null,lastGood=null,running=false,currentSort=null;
  function display(view){render(document,view,currentSort);root.TailDashboardView=view;document.dispatchEvent(new Event('tail-dashboard-updated'));}
  bindSort(document,()=>currentSort,sort=>{currentSort=sort;if(root.TailDashboardView)display(root.TailDashboardView);});
  async function refresh(){
    if(running)return;running=true;const now=new Date(),t=taipei(now);if(lastGood&&lastGood.trade_date!==t.date)lastGood=null;
    let data=null,live=null,error='';
    try{
      if(calendarYear!==t.year||!calendar){calendar=await read('state/calendars/'+t.year+'.json',now);calendarYear=t.year;}
      if(tradingDay(t.date,calendar)!==false){
        const [result,health]=await Promise.allSettled([read('state/candidates/'+t.date+'.json',now,true,!!lastGood),read('state/live/'+t.date+'.json',now,true)]);
        if(health.status==='fulfilled')live=health.value;
        if(result.status==='rejected')throw result.reason;
        data=result.value;
        if(!data&&lastGood){lastGood=null;error='兩個來源均未找到當日結果，已暫停顯示';}
        if(data){validate(data,t.date,now);data=acceptRevision(lastGood,data);lastGood=data;}
        if(health.status==='rejected')error='執行狀態讀取失敗：'+health.reason.message;
      }
    }catch(e){error=e.message;data=lastGood;}
    finally{
      const end=new Date(),changed=taipei(end).date!==t.date;
      if(changed){lastGood=null;fallbackAfter.clear();}
      try{display(model(end,changed?{}:{calendar,data,live,error}));}
      finally{running=false;setTimeout(refresh,changed?0:polling(end));}
    }
  }
  refresh();
})(typeof globalThis!=='undefined'?globalThis:this);
