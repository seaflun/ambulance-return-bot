"use strict";

function delayText(month,day,reason,to,through=31){
  const date=d=>String(month).padStart(2,"0")+"/"+String(d).padStart(2,"0");
  return date(day)+"休息時間因"+reason+"延誤"+(to?(to>through?"，預計補於":"，補於")+date(to):"。");
}
function carried(p,day){
  const rows=(p.rest_changes||[]).filter(r=>r[0]===day);
  return rows.some(r=>r[2]==="away"||r[2]==="return")&&!rows.some(r=>r[2]==="missed"||r[2]==="paid");
}
function repaymentDays(p,day,hours,extra,plan){
  if(carried(p,day))return [];
  if(!(hours>0))return [];
  const spare={...p.capacity};
  for(const [from,to,h] of [...p.moves,...autoMoves(p,plan)]){
    if(from!==day)spare[to]=(spare[to]||0)-h;
  }
  const eligible=Object.keys(spare).map(Number).filter(d=>plan?.[d]!=="公假"&&!carried(p,d));
  if(eligible.reduce((sum,d)=>sum+spare[d],0)-hours<extra)return [];
  return eligible.filter(d=>d>day&&spare[d]>=hours);
}

// Only an exact same-month sheet pair can override the reserved monthly extra.
function sheetTransfers(p,plan,reasons={}){
  const result=[], used=new Set(), rows=p.rest_changes||[];
  for(const [from,h,why,to] of p.rest_sheet||[]){
    if(!to||from>=to||!changeTarget(p,from,plan)?.verified||!changeTarget(p,to,plan)?.verified)continue;
    const sources=rows.filter(r=>!used.has(r)&&r[0]===from&&r[2]==="missed"&&r[3]===why&&r[1].length===h&&r[5]);
    const dest=rows.find(r=>!used.has(r)&&r[0]===to&&r[2]==="paid"&&r[3]===why&&r[1].length===h&&
      sources.some(s=>s[4]===r[4]&&s[5]===r[5]));
    if(!dest)continue;
    const src=sources.find(s=>s[4]===dest[4]&&s[5]===dest[5]);
    used.add(src);used.add(dest);
    result.push({from,to,h,why:reasons[from]||why});
  }
  // Collapse only an unambiguous, equal-hour transfer. Keep the two sheet rows for auditing.
  const count=d=>rows.filter(r=>r[0]===d).length;
  const usedLinks=new Set(), joined=[];
  for(const first of result){
    const {from,to:via,h,why}=first;
    if(count(from)!==1||count(via)!==2)continue;
    const last=result.find(r=>r.from===via&&r.h===h);
    if(!last||count(last.to)!==1)continue;
    const to=last.to;
    if(p.moves?.some(([a,b,n])=>([from,via,to].includes(a)||[from,via,to].includes(b))&&
       !(a===from&&b===to&&n===h)))continue;
    usedLinks.add(first);usedLinks.add(last);
    const saved=p.moves?.find(([a,b,n])=>a===from&&b===to&&n===h);
    joined.push({from,via,to,h,why:saved?.[3]||why});
  }
  return [...result.filter(r=>!usedLinks.has(r)),...joined];
}
function sheetMoves(p,plan,reasons={}){
  return sheetTransfers(p,plan,reasons).map(({from,to,h,why})=>[from,to,h,why]);
}
function incidentCause(p,day,plan){
  if(!Array.isArray(plan?.[day])||!p.details)return "";
  const rest=actualRest(p,day);
  if(!rest)return "";
  const kinds=new Set(plan[day].filter(h=>!rest.includes(h)).map(h=>p.dispatchHours?.[day]?.[h]).filter(Boolean));
  return kinds.size===1?[...kinds][0]:"";
}
function uniqueRepayments(p,plan,known,extra,reasons){
  if(!p.gaps||!p.capacity||p.warnings.some(w=>w.startsWith("休息異動表")))return [];
  const reserved=new Set([...(p.rest_changes||[]).map(r=>r[0]),...(p.rest_sheet||[]).map(r=>r[0]),...known.map(r=>r[0])]);
  const gaps=Object.keys(p.gaps).map(Number).filter(d=>!reserved.has(d)&&p.gaps[d]>0&&!hourlyDay(p,d)&&
    Array.isArray(plan[d])&&/^(休\d+)+$/.test(p.top[d-1]?.trim())&&actualRest(p,d)).sort((a,b)=>b-a);
  if(!gaps.length)return [];
  const free={...p.capacity};
  for(const d of Object.keys(free)){
    const actual=actualRest(p,+d);
    if(!Array.isArray(plan[d])||carried(p,+d)||hourlyDay(p,+d)||actual?.join()!==plan[d].join()||
       !/^(休\d+)+$/.test(p.top[d-1]?.trim())||p.details[d]?.some(x=>/達超勤/.test(x[3])))delete free[d];
  }
  for(const [,to,h] of known)free[to]=Math.max(0,(free[to]||0)-h);
  if(Object.values(free).reduce((a,b)=>a+b,0)<gaps.reduce((a,d)=>a+p.gaps[d],extra))return [];
  // Eligible destinations are nested by date. Compare both extreme allocations, latest debt first.
  function assign(order){
    const capacity={...free}, transfers=[];
    for(const day of gaps){
      let need=p.gaps[day];
      for(const to of order){
        if(to<=day||!capacity[to])continue;
        const h=Math.min(need,capacity[to]);
        transfers.push([day,to,h]);capacity[to]-=h;need-=h;
        if(!need)break;
      }
      if(need)return null;
    }
    return transfers.sort((a,b)=>a[0]-b[0]||a[1]-b[1]);
  }
  const dates=Object.keys(free).map(Number),first=assign(dates);
  if(!first||JSON.stringify(first)!==JSON.stringify(assign(dates.reverse())))return [];
  return first.map(([from,to,h])=>{
    const memo=(p.details[from]||[]).filter(x=>x[0]==="休息").map(x=>x[3]).join(" ");
    const fire=/火警|火災/.test(memo),rescue=memo.includes("救護");
    const cause=fire===rescue||/演練|訓練|宣導/.test(memo)?"":fire?"火警出勤":"救護出勤";
    return [from,to,h,reasons[from]||incidentCause(p,from,plan)||cause||"原因待補"];
  });
}

function autoMoves(p,plan,reasons){
  const left={...p.gaps}, spare={...p.capacity}, manual=new Set();
  for(const [from,to,h] of p.moves){
    manual.add(from);
    spare[to]=(spare[to]||0)-h;
  }
  return sheetMoves(p,plan,reasons).filter(([from,to,h])=>{
    if(manual.has(from)||!(left[from]>=h&&spare[to]>=h))return false;
    left[from]-=h;spare[to]-=h;
    return true;
  });
}
function moveError(p,moves,extra,plan){
  const left={...p.gaps}, spare={...p.capacity};
  for(const day of Object.keys(spare))if(plan?.[day]==="公假"||carried(p,+day))delete spare[day];
  for(const [from,to,h,why] of moves){
    if(carried(p,from)||carried(p,to))return "跨月異動不可重複列入當月遞補。";
    if(!why)return "請填寫每筆遞補的原因。";
    if(from>=to)return "補回日須晚於原日。";
    if(plan?.[from]==="公假"||!(left[from]>=h))return from+" 日剩餘缺額不足，請核對原日。";
    if(!(spare[to]>=h))return to+" 日可再補 "+Math.max(0,spare[to]||0)+" 小時，請調整分配。";
    left[from]-=h;spare[to]-=h;
  }
  const matched=sheetMoves(p,plan);
  const manual=moves.some(([from,to,h])=>{
    const i=matched.findIndex(r=>r[0]===from&&r[1]===to&&r[2]===h);
    if(i<0)return true;
    matched.splice(i,1);
    return false;
  });
  if(manual&&Object.values(spare).reduce((n,h)=>n+h,0)<extra)return "須保留本月加休 "+extra+" 小時。";
  return "";
}

function suggestedMoves(p,extra,plan,reasons={}){
  const spare={...p.capacity}, left={...p.gaps}, result=[], reserved=new Set();
  for(const d of Object.keys(spare))if(plan?.[d]==="公假"||carried(p,+d))delete spare[d];
  for(const d of Object.keys(left))if(carried(p,+d))reserved.add(+d);
  for(const [day,to,h] of p.moves){
    reserved.add(day);
    spare[to]=(spare[to]||0)-h;
  }
  for(const move of autoMoves(p,plan,reasons)){
    const [from,to,h]=move;
    result.push(move);reserved.add(from);left[from]-=h;spare[to]-=h;
  }
  let available=Object.values(spare).reduce((a,b)=>a+b,0)-extra;
  function take(day,to,h,why){
    if(!h||day>=to||plan?.[day]==="公假"||!(left[day]>=h&&spare[to]>=h&&available>=h))return;
    result.push([day,to,h,why]);
    spare[to]-=h;left[day]-=h;available-=h;
  }
  const manual=new Set(reserved);
  for(const [day,h,why,to] of p.rest_sheet||[]){
    reserved.add(day);
    if(p.rest_changes?.some(r=>r[0]===day))continue;
    if(!manual.has(day)&&to)take(day,to,h,reasons[day]||why);
  }
  for(const d of Object.keys(spare)){
    const hold=Math.min(extra,Math.max(0,spare[d]));
    spare[d]-=hold;extra-=hold;
  }
  for(const day of Object.keys(left).map(Number)){
    if(reserved.has(day))continue;
    const memo=(p.details?.[day]||[]).filter(x=>x[0]==="休息").map(x=>x[3]).join(" ");
    const fire=/火警|火災/.test(memo), rescue=memo.includes("救護");
    const suggested=fire===rescue||/演練|訓練|宣導/.test(memo)?"":fire?"火警出勤":"救護出勤";
    for(const to of Object.keys(spare).map(Number)){
      if(spare[to]>0)take(day,to,Math.min(left[day],spare[to]),reasons[day]||incidentCause(p,day,plan)||suggested);
    }
  }
  return result;
}

function hourlyDay(p,d){
  const code=p.top[d-1].replace(/\s/g,"");
  return /^(?:[補△請休]\d+)+$/.test(code)&&/[補△請]/.test(code)&&code.includes("休");
}
function departureIssue(p,d){
  const note=p.notes[d];
  const code=p.top[d-1].replace(/\s/g,"").replaceAll("請","△");
  const timesheets=p.hourly_leave?.[d];
  if(timesheets?.length&&p.details?.[d]?.length){
    const kinds={"補休":"補","請休":"△","請假":"△","休息":"休"}, parts=[];
    for(const [kind,time,h] of p.details[d]){
      const span=dutyIntervals([time])?.[0];
      if(!span||!kinds[kind]||span[1]-span[0]!==+h)return "小時假與登打明細待核";
      parts.push([...span,kinds[kind]]);
    }
    parts.sort((a,b)=>a[0]-b[0]);
    const work=Array.from({length:24},(_,i)=>i+8).filter(h=>!parts.some(([s,e])=>s<=h&&h<e));
    const away=parts.filter(x=>x[2]!=="休"), low=p.lower[d-1].replace(/\s/g,"").replaceAll("請","△");
    if(parts.some(([s],i)=>i&&s<parts[i-1][1])||parts.map(([s,e,k])=>k+(e-s)).join("")!==code)
      return "小時假與登打明細待核";
    const single=away.length===1&&/^[補△]\d+休[1-9]\d*$/.test(code);
    const amounts=[...low.matchAll(/([補△])(\d+)/g)];
    const shorthand=single&&low===away[0][2];
    if(!shorthand&&(!/^(?:[補△]\d+)+$/.test(low)||["補","△"].some(k=>
      away.reduce((n,[s,e,t])=>n+(k===t?e-s:0),0)!==
      amounts.reduce((n,[,t,h])=>n+(k===t?+h:0),0))))return "小時假差勤時數不符";
    const approved=dutyIntervals(timesheets);
    if(!approved)return "小時假核准時段不符";
    if(single){
      const [start,end]=away[0];
      if(approved[0][0]!==start||approved[approved.length-1][1]!==end||
          approved.some(([s],i)=>i&&s!==approved[i-1][1])||
          (amounts.length>1&&amounts.map(m=>+m[2]).sort().join()!==approved.map(([s,e])=>e-s).sort().join()))
        return "小時假核准時段不符";
    }else if(approved.length!==away.length||approved.some(([s,e],i)=>s!==away[i][0]||e!==away[i][1]))
      return "小時假核准時段不符";
    if(p.duty_slots?.[d]?.join()!==work.join())return "小時假與 Excel 服勤時段待核";
    if(p.plan?.[d]&&p.plan[d]!==actualRest(p,d)?.length)return "小時假與 Excel 休息時數待核";
    return "";
  }
  if(!/^[補△]\d+休[1-9]\d*$/.test(code))return "小時假核准時段待核";
  if(note&&note!=="小時假核准時段待核")return note;
  const [,kind,h,r]=/^\s*([補△請])(\d+)\s*休(\d+)/.exec(p.top[d-1]);
  const end=32-r,start=end-h, times=p.hourly_leave?.[d];
  if(start<=8||start>=end)return "小時假與休息時數待核";
  const low=p.lower?.[d-1]?.trim();
  if(low!=null&&!(kind==="補"?/^(補\d*\s*)+$/:/^([△請]\d*\s*)+$/).test(low))return "小時假假別待核";
  const amounts=(low?.match(/\d+/g)||[]).map(Number);
  if(amounts.length&&amounts.reduce((a,b)=>a+b)!==+h)return "小時假差勤時數不符";
  if(times?.length){
    const spans=dutyIntervals(times);
    if(!spans||spans[0][0]!==start||spans[spans.length-1][1]!==end||
        spans.some(([a],i)=>i&&a!==spans[i-1][1])||
        (amounts.length>1&&amounts.sort().join()!==spans.map(([a,b])=>b-a).sort().join()))
      return "小時假核准時段不符";
  }
  if(p.details){
    const rows=p.details[d]||[];
    const has=(k,a,b)=>rows.some(([label,time,n])=>label===k&&+n===b-a&&
      dutyIntervals([time])?.[0]?.join()===a+","+b);
    if(rows.length!==2||!has(kind==="補"?"補休":"請休",start,end)||!has("休息",end,32))
      return "小時假與登打明細待核";
  }
  const slots=p.duty_slots?.[d];
  if(!slots||slots.length!==start-8||slots.some((s,i)=>s!==i+8)||p.plan?.[d])
    return "小時假與 Excel 服勤時段待核";
  return "";
}
function verifiedDeparture(p,d){
  return hourlyDay(p,d)&&!departureIssue(p,d);
}

function leaveIssue(p,d){
  if(p.leaveTimes?.[d]?.conflict)return "手動與本人時段不符";
  if(hourlyDay(p,d))return departureIssue(p,d);
  const times=p.public_leave?.[d];
  const amounts=Array.from(p.lower[d-1].matchAll(/公假?(\d+)/g),m=>+m[1]);
  const total=amounts.reduce((a,b)=>a+b,0);
  const spans=times?.length?publicIntervals(times):null;
  if(times?.length&&!spans)return "公假時段不符";
  if(spans&&amounts.length&&total*60!==Math.round(spans.reduce((n,[a,b])=>n+b-a,0)*60))return "公假時數不符";
  for(const ref of p.notices?.[d]||[]){
    if(ref.linkedDay||p.travel?.[d]||!["符合","差勤待核"].includes(ref.state))continue;
    const work=dutyIntervals(ref.hours)||[];
    if(amounts.length&&work.reduce((n,[a,b])=>n+b-a,0)>total)return "公假時數不符";
    if(!spans)continue;
    for(const [a,b] of work){
      if(spans.reduce((n,[s,e])=>n+Math.max(0,Math.min(b,e)-Math.max(a,s)),0)!==b-a)return "公假時段不符";
    }
  }
  return "";
}

function visibleWarning(warning){
  if(/^\d+日臨時請假：/.test(warning))return false;
  if(warning==="沿用上次本人單，必要時重新補查")return false;
  return !/^公假核准區間 \d\d\/\d\d \d\d:\d\d～\d\d\/\d\d \d\d:\d\d(?:（(?:起日按消防日，)?依差勤每日時數核對分段）)?$/.test(warning);
}
function travelPassed(p,d){
  return ["auto","confirmed","provisional"].includes(p.travel?.[d]);
}
function trainingSummary(p,month){
  const groups=new Map(),covered=p.office?.coveredRests||[];
  for(const [day,t] of Object.entries(p.training||{})){
    if(!t.during)continue;
    const key=JSON.stringify([t.start,t.end,t.title]);
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(+day);
  }
  const rows=[],date=d=>String(month).padStart(2,"0")+"/"+String(d).padStart(2,"0");
  for(const days of groups.values()){
    const rest=days.filter(d=>covered.includes(d)).length,first=days[0],last=days.at(-1);
    if(!rest||last-first+1!==days.length||!days.every(d=>p.lower[d-1].trim()==="公"&&
      (covered.includes(d)||p.training[d].public)))continue;
    rows.push(p.training[first].title+" "+date(first)+"–"+date(last)+"　差勤公假 "+days.length+
      " 天，勤務公假 "+(days.length-rest)+" 天、輪休 "+rest+" 天（不另計公假工時）");
  }
  return rows;
}
function attendanceText(p,d){
  const raw=p.lower[d-1]||"";
  if(hourlyDay(p,d)||p.hourly_leave?.[d]?.length){
    const times=p.hourly_leave?.[d]||[], labels=(raw||"小時假").trim().split(/\s*\n\s*/);
    if(!times.length)return raw||"—";
    if(labels.length===1)return labels[0]+" ("+times.join("、")+")";
    if(labels.length!==times.length)return raw+"\n時段待核"+(times.length?" ("+times.join("、")+")":"");
    return labels.map((label,i)=>label+" ("+times[i]+")").join("\n");
  }
  const periods=p.public_leave?.[d]||[];
  const labels=raw.match(/公假?\d*/g)||[];
  if(!labels.length)return raw||"—";
  let index=0;
  return raw.replace(/公假?\d*/g,label=>{
    const time=labels.length===1?periods.join("、"):periods.length===labels.length?periods[index++]:"";
    return time?label+" ("+time+")":label;
  });
}
function estimatedStop(p,d){
  const use=p.stopEstimate?.days?.[d], choice=p.stopChoices?.[d];
  if(!use||p.pending.includes(d)||p.approvals[d]?.length||p.stats[d]?.length||choice?.use||choice?.conflict)return;
  if(use==="補休"||use==="超勤加班費")return use;
}
function stopUseText(p,stop){
  const source=stop.source||(stop.inferred||estimatedStop(p,stop.day)?"工時推算":"");
  return stop.use.replace(/(\d+)小時$/," $1 小時")+(source?"（"+source+"）":"");
}
function stopChecks(p,d,stops,through){
  const approved=p.approvals[d]||[], stats=p.stats[d]||[], pending=p.pending.includes(d);
  const checks=stops.filter(s=>s.day===d).map(s=>{
    const time=s.time.slice(s.time.indexOf("(")+1,-1).replace(/(\d)-(?=\d)/g,"$1–");
    const use=pending&&d>through?"待勤務日確認":stopUseText(p,s);
    return "停休 "+time+"｜"+s.reason+"｜"+use;
  });
  if(!checks.length)return pending?[d>through?"停休 · 待勤務日確認":"停休待查"]:[];
  if(approved.length&&!p.stopSources?.[d]){
    const spans=(p.details[d]||[]).filter(x=>x[0]==="停休"&&x[1]).map(x=>x[1]);
    const key=t=>String(t).replace(/:00\b|\s/g,"").replace(/[~～–—]/g,"-");
    if(spans.length&&spans.map(key).sort().join(",")!==approved.map(x=>key(x[2])).sort().join(","))
      checks[0]+="（基準表時段 "+spans.join("、")+"，與核准單不符）";
    if(stats.length){
      const total=stats.reduce((n,[h])=>n+Number(h),0);
      const paid=stats.every(x=>x[1]!=null)?stats.reduce((n,x)=>n+Number(x[1]),0):null;
      const hours=approved.reduce((n,[h])=>n+Number(h),0);
      const cost=approved.reduce((n,[h,use])=>n+(use==="超勤加班費"?Number(h):0),0);
      if(paid===null)checks[0]+="（統計報支待核）";
      else if(total!==hours||paid!==cost)checks[0]+="（統計報支 "+paid+" 小時，合計 "+total+" 小時，與核准單不符）";
    }
  }
  return checks;
}
function monthlyEvents(p,month,plan,reasons,through){
  const two=n=>String(n).padStart(2,"0"), date=d=>two(month)+"/"+two(d);
  const period=t=>String(t||"").replace(/:00\b/g,"").replace(/[~～–—]/g,"-");
  const clean=v=>String(v??"").replace(/[\t\r\n]+/g," ").trim();
  function stopReason(raw){
    const text=clean(raw), compact=text.replace(/\s/g,"");
    if(/訓練|複訓|受訓|講習|演練|宣導|課程|授課|研習|會議|保養|檢查/.test(compact))return text;
    const rescue=compact.includes("救護"), fire=/火警|火災/.test(compact);
    if(rescue&&fire)return "事由待核（"+text+"）";
    return rescue?"救護出勤":fire?"火警出勤":text||"事由待補";
  }
  const events=[],leave=[],stops=[];
  function record(d,body,out,note=body,source){
    const event=[d,note,date(d)];
    if(out===leave){
      const matches=(p.publicNotes?.[d]||[]).filter(n=>n.day===d&&n.kind===(source?.kind??"")&&
        (n.why??"")===(source?.why??""));
      if(matches.length===1&&matches[0].ref)event[4]={...matches[0],original:note,date:date(d)};
    }
    events.push(event);
    if(out)out.push(date(d)+" "+body);
  }
  function stop(d,h,t,why,use,inferred=false,source=""){
    const span="("+(t||"時段待核")+")", reason=why||"事由待補";
    const estimated=source?source==="工時推算":inferred||!!estimatedStop(p,d);
    stops.push({day:d,time:date(d)+span,reason,use,inferred:estimated,source});
    record(d,"停休"+(h||"待核")+"小時"+span+"   "+reason+"("+use+")");
    // Keep the badge on this event only, outside the text copied to the duty system.
    if(estimated)events.at(-1)[5]=true;
    events.at(-1)[7]=source||(estimated?"工時推算":use==="用途待核"?"勤務基準表":
      p.approvals[d]?.length?"個人差勤查核":p.stats[d]?.length?"停休統計表":"手動指定");
  }
  p.top.forEach((upper,i)=>{
    const d=i+1, lower=p.lower[i], details=p.details[d]||[], grouped=new Map();
    const entered=(upper.trim()==="連公"&&p.publicReasons?.[d])||
      (p.training?.[d]?.public&&p.training[d].title);
    const sources=(p.notices?.[d]||[]).filter(ref=>ref.source&&!ref.linkedDay&&!ref.travel);
    const publicReason=why=>entered||
      [...new Set(sources.filter(ref=>ref.state==="符合"||ref.manual).map(ref=>clean(ref.title)).filter(Boolean))].join("、")||
      clean(why)||[...new Set(sources.map(ref=>clean(ref.title)).filter(Boolean))].join("、")||"事由待補";
    const leaveNote=(why,kind="公假")=>sources.length?kind+" "+publicReason(why):undefined;
    const extra=details.filter(e=>e[0]==="休息").map(e=>clean(e[3]).match(/達超勤(?:時數)?上限[，, ]*多排(\d+)小時/)).find(Boolean);
    if(extra&&+extra[1]>0&&+extra[1]<=24)record(d,"休息時間因達超勤時數上限，多排"+extra[1]+"小時");
    for(const [kind,t,h,why] of details){
      if(!kind.includes("公假")||travelPassed(p,d))continue;
      const key=JSON.stringify([kind,why??""]);
      if(!grouped.has(key))grouped.set(key,{kind,why,h:0,t:[]});
      const entry=grouped.get(key);
      entry.h+=Number(h);entry.t.push(period(t));
    }
    let found=false;
    for(const source of grouped.values()){
      const {kind,why,h,t}=source;
      const publicEvent=(body,note)=>record(d,body,leave,note,source);
      const pub=kind.includes("公假");
      found ||= pub;
      if(upper.includes("●")&&/健康檢查|健檢/.test(why)){
        publicEvent("不算服勤時數公假 健康檢查");
        continue;
      }
      const training=p.training?.[d];
      if(["公假","輪休公假"].includes(kind.trim())&&training?.public&&training.reference?.trim()){
        publicEvent(kind.trim()+" "+publicReason(why));
        continue;
      }
      if(["連休(公假)","連休（公假）","連休公假"].includes(kind.trim())){
        publicEvent("連休公假 "+publicReason(why));
        continue;
      }
      publicEvent(clean(kind)+(h||"待核")+"小時("+t.join("、")+")   "+(entered||clean(why)||(pub?"事由待補":"")),leaveNote(why,kind.trim()));
    }
    if(!found&&!travelPassed(p,d)&&!p.office?.coveredRests?.includes(d)&&/[公□●路]/.test(upper+lower))
      record(d,"公假類 "+clean(lower||upper)+" "+(entered||"事由待補"),leave,leaveNote());
    const approved=p.approvals[d]||[], stats=p.stats[d]||[], entries=details.filter(x=>x[0]==="停休");
    if(!approved.length&&!stats.length&&!entries.length&&!/停/.test(upper+lower))return;
    const pending=p.pending.includes(d);
    const evidence=p.stopSources?.[d];
    if(evidence?.length){
      for(const item of evidence){
        const matches=row=>period(row[1])===period(item.span)&&+row[2]===item.hours;
        const form=approved.find(a=>period(a[2])===period(item.span)&&+a[0]===item.hours);
        const why=entries.find(matches)?.[3]||form?.[3];
        const use=item.use==="用途待核"?item.use:item.use+item.hours+"小時";
        stop(d,item.hours,period(item.span),stopReason(why),use,false,item.source);
      }
    }else if(approved.length){
      for(const [h,use,t,why] of approved){
        const existing=entries.filter(x=>period(x[1])===period(t)&&+x[2]===+h);
        const entered=existing.length===1?clean(existing[0][3]):"";
        stop(d,h,period(t),stopReason(entered||why),pending?"用途待核":use+h+"小時");
      }
    }else{
      const sum=s=>[...s.matchAll(/停(\d+)/g)].reduce((n,m)=>n+Number(m[1]),0);
      const h=sum(lower)||sum(upper), paid=stats[0]?.[1];
      const valid=!pending&&h>0&&stats.length===1&&stats[0][0]===h&&[0,h].includes(paid)&&
        (!entries.length||entries.every(x=>Number(x[2])>0)&&entries.reduce((n,x)=>n+Number(x[2]),0)===h);
      const manual=p.stopChoices?.[d];
      const purpose=valid?(paid?"超勤加班費":"補休"):!pending&&manual?.fallback&&manual.use?manual.use:estimatedStop(p,d);
      const use=n=>purpose?purpose+n+"小時":"用途待核";
      if(entries.length>1){
        entries.forEach(([,t,n,why],index)=>{
          // A pending sibling must not hide a uniquely matched official statistic.
          const part=p.caseUses?.[d]?.[index];
          stop(d,n,period(t),stopReason(why),part?part+n+"小時":use(n),!!p.stopEstimate?.cases?.[d]?.[index]);
        });
      }else stop(d,h,period(entries[0]?.[1]),stopReason(entries[0]?.[3]),use(h));
    }
  });
  const transfers=new Map(), joined=new Set();
  const changes=p.rest_changes||[];
  // An incoming repayment and a new loss can share a day. Only the local leg belongs in remarks.
  const has=(day,kind)=>changes.some(r=>r[0]===day&&r[2]===kind);
  if(!p.summary.includes("遞補無效")){
    for(const {from,via,to,h,why} of sheetTransfers(p,plan,reasons)){
      let cause=why;
      if(!via){
        if(!has(to,"away")&&!changeTarget(p,to,plan)?.waiting)continue;
        if(changes.filter(r=>r[0]===from&&r[2]==="missed").length!==1)continue;
        const saved=p.moves.filter(r=>r[0]===from);
        if(saved.length&&(saved.length!==1||saved[0][1]!==to||saved[0][2]!==h))continue;
        cause=saved[0]?.[3]||why;
      }else joined.add(via);
      joined.add(from);
      cause=clean(cause).replace(/^(救護|火警)出勤$/,"$1");
      record(from,date(from)+"因"+cause+"未休"+h+"小時，"+(to>through?"預計補於":"補於")+date(to));
    }
  }
  for(const [from,to,h,why] of (p.summary?.includes("遞補無效")?[]:p.moves)){
    if(joined.has(from)||carried(p,from)||carried(p,to)||
       (has(from,"away")&&!has(from,"missed"))||(has(to,"return")&&!has(to,"paid")))continue;
    const key=JSON.stringify([from,why]);
    if(!transfers.has(key))transfers.set(key,{from,why,total:0,parts:[]});
    const group=transfers.get(key);
    group.total+=h;
    group.parts.push((to>through?"預計補於":"補於")+date(to)+" "+h+"小時");
  }
  for(const {from,why,total,parts} of transfers.values())
    record(from,"因"+(clean(why)||"原因待補")+"未休"+total+"小時，"+parts.join("、"));
  changeNotes(p,plan,record,reasons,through,joined);
  events.sort((a,b)=>a[0]-b[0]);
  const labels=p.office?.labels||(p.office?.notes||[]).map(([day,span,text])=>({day,span,text}));
  const first=labels.filter(l=>l.training);
  leave.unshift(...first.map(l=>l.span+" "+l.text));
  events.unshift(...[...first,...labels.filter(l=>!l.training)].map(l=>[l.day,clean(l.text),l.span,l]));
  return {events,leave,stops};
}

// Use the selected month's saved rule and the last day covered by the query.
function noticeEvidence(p){
  const result=[];
  p.top.forEach((upper,i)=>{
    const d=i+1, entries=(p.details[d]||[]).filter(([kind])=>kind.includes("公假"));
    if(p.office?.coveredRests?.includes(d)||(!entries.length&&!/[公□●路]/.test(upper+p.lower[i])))return;
    const training=p.training?.[d];
    let refs=p.notices?.[d]||[{state:"尚未查閱"}];
    if(training?.public&&!p.travel?.[d]&&refs.length===1&&["尚未查閱","查無通報"].includes(refs[0].state)){
      refs=[{state:"訓練已登記",training,title:training.title}];
    }
    const reason=(upper.trim()==="連公"&&p.publicReasons?.[d])||[...new Set(entries.map(e=>e[3]).filter(Boolean))].join("、")||"公假";
    for(const ref of refs){
      const travel=travelPassed(p,d);
      result.push({d,reason:travel?"路程假":reason,ref:travel?
        {...ref,state:p.travel[d]==="provisional"?"差勤待核":"符合",hours:[],travel:p.travel[d]}:ref});
    }
  });
  return result;
}

function actualRest(p,d){
  const entries=(p.details[d]||[]).filter(([kind])=>kind==="休息");
  const hours=[];
  for(const [,time,total] of entries){
    const m=/^(\d{1,2})(?::00)?[–-](\d{1,2})(?::00)?$/.exec(time);
    if(!m||+m[1]>23||+m[2]>24||!String(total).trim())return null;
    const start=+m[1]+(+m[1]<8?24:0),duration=Number(total);
    if(!Number.isInteger(duration)||duration<0||duration>24||(start+duration)%24!==+m[2]%24)return null;
    for(let i=0;i<duration;i++)hours.push(start+i);
  }
  if(!entries.length)return /休\s*0(?!\d)/.test(p.top[d-1])?[]:null;
  return hours.sort((a,b)=>a-b);
}
function restText(hours,changes=[]){
  if(!hours?.length)return "—";
  const carried=new Set(changes.filter(r=>r[2]==="return").flatMap(r=>r[1]));
  const ranges=[];
  for(const h of hours){
    const last=ranges.at(-1), cross=carried.has(h);
    if(last&&last[1]===h&&last[2]===cross)last[1]++;
    else ranges.push([h,h+1,cross]);
  }
  const clock=h=>String(h%24).padStart(2,"0");
  return ranges.map(([a,b,cross])=>carried.size?
    clock(a)+"-"+clock(b)+(cross?"(跨月)":""):
    (a>=24?"翌日 ":"")+clock(a)+"-"+(a<24&&b>=24?"翌日 ":"")+clock(b)).join("\n");
}

// A sparse/partial schedule cannot prove that the last possible duty has passed.
function noLaterDuty(p,day,plan){
  if(p.top.length<28||p.gaps[day]||p.moves.some(([a,b])=>a===day||b===day))return false;
  for(let d=day+1;d<=p.top.length;d++){
    let top=p.top[d-1].replace(/\s/g,"").replace("請","△");
    let lower=p.lower[d-1].replace(/\s/g,"").replace("請","△");
    // Match last_duty_unchanged without removing callouts from the actual record.
    const rotation=/^(連?[○⊙])((?:停[1-9]\d?)+)$/.exec(top);
    if(rotation&&lower===rotation[2]){
      const details=p.details?.[d]||[],hours=lower.match(/\d+/g).reduce((n,h)=>n+Number(h),0);
      if(hours>24||details.some(r=>!["輪休","月輪休","連休(輪休)","停休"].includes(r[0]))||
         details.some(r=>r[0]==="停休"&&!/^[1-9]\d?$/.test(r[2]))||
         details.length&&details.reduce((n,r)=>n+(r[0]==="停休"?Number(r[2]):0),0)!==hours)return false;
      top=rotation[1];lower="";
    }
    if(!/^連?[○⊙消△補❤喪病公]$/.test(top)||!["",top,top.slice(-1)].includes(lower)||
       Array.isArray(plan[d])&&plan[d].length||p.plan?.[d]||p.historyCodes?.[d]==="")return false;
  }
  return true;
}
function changeTarget(p,day,plan){
  const rows=(p.rest_changes||[]).filter(r=>r[0]===day);
  if(!rows.length)return null;
  const original=plan?.[day], seen=new Set(), cut=new Set();
  const course=!!trainingPeriods(p,day)&&/^公(?:假)?\d+$/.test(p.lower[day-1].trim())&&
    /^(?:[休公]\d+)+$/.test(p.top[day-1].replace(/\s/g,""));
  if(!Array.isArray(original)||!original.length||(!course&&(p.lower[day-1]?.trim()||
     !/^(休\d+)+$/.test(p.top[day-1].replace(/\s/g,""))))||
     p.warnings.some(w=>w.startsWith("休息異動表")))return {pending:true};
  const missed=rows.filter(r=>r[2]==="missed");
  const removed=!course&&missed.length===1&&missed[0][5]&&missed[0][1].every(h=>!original.includes(h))&&
    p.rest_sheet?.some(([from,h,why,to])=>from===day&&h===missed[0][1].length&&why===missed[0][3]&&
      to===Number(missed[0][5].slice(-2))&&to>day);
  const before=removed?[...original,...missed[0][1]].sort((a,b)=>a-b):original;
  for(const [,slots,kind] of rows){
    for(const h of slots){
      if(!before.includes(h)||seen.has(h))return {pending:true};
      seen.add(h);
      if(kind==="return"||kind==="missed")cut.add(h);
    }
  }
  const target=original.filter(h=>!cut.has(h)), actual=actualRest(p,day);
  const count=Array.from(p.top[day-1].matchAll(/休\s*(\d+)/g),m=>+m[1]).reduce((n,h)=>n+h,0);
  if(!course&&rows.every(r=>["missed","away"].includes(r[2])&&!r[5])&&
     count===original.length&&actual?.join(",")===original.join(",")&&noLaterDuty(p,day,plan)){
    return {rows,target:original,verified:true,monthEnd:true};
  }
  if(!course&&cut.size&&rows.some(r=>r[2]==="paid")&&
     rows.every(r=>r[2]==="paid"?r[5]:r[2]==="missed"&&!r[5])&&
     count===original.length&&actual?.join(",")===original.join(",")){
    return {rows,target:original,verified:true,waiting:true,monthEnd:noLaterDuty(p,day,plan)};
  }
  return {rows,target,before,verified:count===target.length&&actual?.join(",")===target.join(",")};
}

// Count only linked, elapsed repayments. The original duty entry can still
// show the entire scheduled rest before the officer records the change.
function repaymentStatus(p,plan,through){
  const rows=p.rest_changes||[], result={}, used=new Set();
  const days=new Set(rows.filter(r=>r[2]==="missed"||r[2]==="away"&&!r[5]).map(r=>r[0]));
  for(const d of days){
    const source=changeTarget(p,d,plan);
    if(!source||source.pending||source.monthEnd&&d<=through||p.summary.includes("遞補無效"))continue;
    const missed=source.rows.filter(r=>r[2]==="missed"||r[2]==="away"&&!r[5]);
    const due=missed.reduce((n,r)=>n+r[1].length,0);
    const countMatches=(day,slots)=>
      Array.from(p.top[day-1].matchAll(/休\s*(\d+)/g),m=>+m[1]).reduce((n,h)=>n+h,0)===slots.length;
    const recorded=actualRest(p,d);
    if(!recorded)continue;
    const original=countMatches(d,recorded)&&recorded.join(",")===(source.before||plan[d]).join(",");
    let conflict=!source.verified&&!original, paid=0, future=0, uncertain=false;
    const targets=[];
    for(const [,slots,,why,from,to] of missed){
      if(!to)continue;
      const dest=rows.find(r=>!used.has(r)&&r[2]==="paid"&&r[3]===why&&r[4]===from&&r[5]===to&&r[1].length===slots.length);
      if(!dest||dest[0]<=d){uncertain=true;break;}
      used.add(dest);
      const day=dest[0], target=changeTarget(p,day,plan);
      if(target.pending){uncertain=true;break;}
      if(day>through){future+=slots.length;continue;}
      const actual=actualRest(p,day);
      if(!actual){uncertain=true;break;}
      const extras=target.rows.filter(r=>r[2]==="paid").flatMap(r=>r[1]);
      const normal=target.target.filter(h=>!extras.includes(h));
      const uncut=target.rows.some(r=>r[2]==="missed")&&actual.join(",")===(target.before||plan[day]).join(",");
      if(!countMatches(day,actual)||!normal.every(h=>actual.includes(h))||
          (!uncut&&!actual.every(h=>target.target.includes(h)))||new Set(actual).size!==actual.length){
        conflict=true;
        continue;
      }
      targets.push(day);
      // The repayment can already be correct even if the missed day reverted to its original hours.
      if(source.verified)paid+=dest[1].filter(h=>actual.includes(h)).length;
      else if(original&&target.verified&&
              p.rest_sheet?.some(([fromDay,hours,reason,toDay])=>
                fromDay===d&&hours===slots.length&&reason===why&&toDay===day))paid+=slots.length;
    }
    if(uncertain)continue;
    const owed=due-paid;
    if(source.waiting&&d<=through&&through<p.top.length){
      result[d]={label:"待幹部補登",text:d+" 日待幹部補登｜勤務與 Excel 相符，保留休"+recorded.length+"，另有未休 "+due+" 小時待幹部安排補回",due,paid,owed,targets};
      continue;
    }
    if(!source.verified&&!conflict&&paid>0&&!owed){
      const label="未休待校正",text=d+" 日"+label+"｜"+targets[0]+" 日已補回 "+paid+" 小時，僅核對未休日";
      result[d]={label,text,due,paid,owed,targets};
      continue;
    }
    const label=conflict?"補回登打差異":!owed?"已補回":through>=p.top.length?"補回未完成":
      d>through||future===owed?"待補回日":"待幹部補登";
    const text=d+" 日"+label+"｜應補回 "+due+" 小時、已補回 "+paid+" 小時、尚欠 "+owed+" 小時";
    result[d]={label,text,due,paid,owed,targets};
  }
  return result;
}

function changeNotes(p,plan,record,reasons,through,joined){
  for(const [d,slots,kind,why,from,to] of p.rest_changes||[]){
    if(kind!=="missed"||joined.has(d))continue;
    const source=changeTarget(p,d,plan);
    if(!source?.verified||source.waiting||source.monthEnd)continue;
    const date=iso=>iso.slice(5).replace("-","/");
    const cause=date(from)+"因"+(kind==="missed"&&reasons?.[d]||why)+"未休"+slots.length+"小時";
    if(!p.moves.some(([src])=>src===d)){
      const paid=(p.rest_changes||[]).find(r=>r[2]==="paid"&&r[4]===from&&r[5]===to&&r[3]===why);
      const verified=paid&&changeTarget(p,paid[0],plan)?.verified;
      record(d,cause+(to&&paid?.[0]>through?"，預計補於"+date(to):verified?"，補於"+date(to):to?"，待核對補回":"，尚未補回")+"（異動表日期）");
    }
  }
}

function restComparison(p,day,plan){
  const actual=actualRest(p,day);
  const expected=plan?.[day];
  const travel=travelPassed(p,day);
  const link=p.notices?.[day]?.find(ref=>ref.linkedDay&&ref.state==="差勤待核");
  const periods=link?["翌日 "+link.leave.split("-")[0]+"-08"]:p.public_leave?.[day]||[];
  const segment=travel&&periods.length===1&&/^(?:翌日 )?(\d\d)(?::00)?[-–](?:翌日 )?08(?::00)?$/.exec(periods[0]);
  const start=segment&&(+segment[1]<8?24:0)+Number(segment[1]);
  const split=!!(segment&&actual?.includes(start)&&actual.some(h=>h<start));
  const included=split&&actual.includes(start-1)&&Array.isArray(expected)&&
    actual.join(",")===expected.join(",")&&actual.at(-1)===31;
  const whole=p.top?.[day-1]?.trim().replace(/^連/,"").replace(/\ufe0f/g,"");
  const confirmed=/^[補△公消喪❤]$/.test(whole)&&whole===p.lower?.[day-1]?.trim().replace(/\ufe0f/g,"");
  const exempt=confirmed||(travel&&!split)||hourlyDay(p,day)||expected==="公假";
  const comparable=!exempt&&Array.isArray(expected)&&expected.length>0;
  const adjustment=changeTarget(p,day,plan);
  const ordinary=slots=>split?slots.filter(h=>h<start):slots;
  const different=!!(comparable&&actual&&ordinary(adjustment?.target||expected).join(",")!==ordinary(actual).join(","));
  return {actual,adjusted:!!adjustment?.verified,expected:comparable?expected:null,different,unknown:comparable&&!actual,split,start,included};
}

// The duty system can revise basic hours after a disaster closure.
function reconcileHours(p,settings,redDays){
  const basic=p.basic_hours;
  const {dailyCredit=8,compCredit=12,officeCredit=8}=settings;
  let credit=0,paidLeave=0,excluded=0,added=0,stop=0,rest=0,comp=0,worked=0;
  const reasons=new Set();
  for(const [i,raw] of p.top.entries()){
    const d=i+1, text=raw.replace(/\s|\ufe0f/g,"").replaceAll("請","△");
    const tokens=text.match(/連[○補△❤喪病公]|[休停□●公補△]\d+|[○⊙消△補❤喪病公]/g)||[];
    if(!text||tokens.join("")!==text)reasons.add(d+"日假別待核");
    if(tokens.some(t=>/^休\d/.test(t)))worked++;
    let stopped=0;
    for(const t of tokens){
      const h=Number(t.slice(1));
      if(t==="公"||t==="連公")added+=8;
      else if(t==="補")credit+=compCredit;
      else if(["△","❤","喪","病"].includes(t))credit+=dailyCredit;
      else if(t.startsWith("連")&&t!=="連○")credit+=officeCredit;
      else if(t.startsWith("停"))stopped+=h;
      else if(t.startsWith("休"))rest+=h;
      else if(t.startsWith("□"))added+=h;
      else if(t.startsWith("●"))excluded+=h;
      else if(/^[補△]\d/.test(t))paidLeave+=h;
    }
    stop+=stopped;
    const lower=Array.from(p.lower[i].matchAll(/停\s*(\d+)/g),m=>+m[1]).reduce((a,b)=>a+b,0);
    const approvals=p.approvals[d]||[], stats=p.stats[d]||[];
    if(!stopped&&!lower&&!approvals.length&&!stats.length)continue;
    if(p.pending.includes(d)||lower!==stopped){comp=null;continue;}
    if(comp===null)continue;
    if(p.stopSources?.[d]?.length){
      const items=p.stopSources[d];
      if(items.some(e=>e.use==="用途待核")||items.reduce((n,e)=>n+e.hours,0)!==stopped)comp=null;
      else comp+=items.reduce((n,e)=>n+(e.use==="補休"?e.hours:0),0);
    }else if(p.caseUses?.[d]&&!approvals.length){
      const cases=(p.details[d]||[]).filter(e=>e[0]==="停休");
      comp+=cases.reduce((sum,e,i)=>sum+(p.caseUses[d][i]==="補休"?+e[2]:0),0);
    }else if(approvals.length){
      if(approvals.some(([h,use])=>!(h>0)||!["補休","超勤加班費"].includes(use))||
         approvals.reduce((s,[h])=>s+Number(h),0)!==stopped)comp=null;
      else comp+=approvals.reduce((s,[h,use])=>s+(use==="補休"?Number(h):0),0);
    }else if(stats.length===1&&stats[0][0]===stopped&&[0,stopped].includes(stats[0][1])){
      comp+=stopped-stats[0][1];
    }else{
      const choice=p.stopChoices?.[d], use=(choice?.fallback&&choice.use)||estimatedStop(p,d);
      if(use==="補休")comp+=stopped;
      else if(use!=="超勤加班費")comp=null;
    }
  }
  if(!Number.isInteger(p.workdays)||worked!==p.workdays)reasons.add("上班天數與休息紀錄待核");
  if(p.rest_total!=null&&p.rest_total!==rest)reasons.add("休息時數待核");
  const duty=reasons.size?null:worked*24-rest-paidLeave-excluded+added+stop;
  if(!Number.isInteger(basic))reasons.add("基本工時待查，請重查勤務大表");
  if(comp===null)reasons.add("停休用途待核");
  credit+=paidLeave+excluded;
  const overtime=reasons.size?null:duty+credit-basic-comp;
  const differences=[];
  for(const [label,expected,actual] of [["服勤",duty,p.duty_hours],["超勤",overtime,p.overtime_hours]]){
    if(expected!=null&&actual!=null&&actual!==expected)
      differences.push(label+(actual>expected?"多":"少")+Number(Math.abs(actual-expected).toFixed(2))+"小時，試算"+expected);
  }
  const lines=[duty==null?"服勤待核":"服勤 "+worked+"×24 − 休息"+rest+" − 小時假"+paidLeave+
    " − 不計服勤公假"+excluded+" ＋ 公假另計"+added+" ＋ 停休"+stop+" ＝ "+duty,
    "超勤 "+(duty??"待核")+" ＋ 假別折抵"+credit+" − 系統基本工時"+(basic??"待查")+
    " − 停休轉補休"+(comp??"待核")+" ＝ "+(overtime??"待核"),...reasons];
  const estimate=p.stopEstimate;
  const estimateText=estimate?"全月停休工時推算 · 補休 "+estimate.comp+" 小時、超勤加班費 "+estimate.paid+
    " 小時"+(comp===null?"，分配日期待核":""):"";
  if(estimateText)lines.push(estimateText);
  for(const [field,value] of [["服勤",duty],["超勤",overtime]]){
    const observed=p[field==="服勤"?"duty_hours":"overtime_hours"];
    if(value==null||observed==null||value===observed)continue;
    const delta=Math.abs(observed-value), hints=new Set();
    const confirmed=new Set();
    if(field==="超勤"){
      for(const [d,uses] of Object.entries(p.caseUses||{})){
        if(p.stats[d]?.length&&uses.every(Boolean)&&!p.stopEstimate?.cases?.[d]?.some(Boolean))
          confirmed.add(Number(d));
      }
      if(confirmed.size)lines.push([...confirmed].join("、")+" 日停休依正式統計計算，超勤相差 "+delta+" 小時，請核對勤務系統總時數。");
    }
    p.top.forEach((code,i)=>{
      for(const [,kind,n] of code.matchAll(/(停|休|公|□|●|補|△)(\d+)/g)){
        if(kind==="停"&&confirmed.has(i+1))continue;
        if(+n===delta)hints.add((i+1)+"日"+({停:"停休用途",休:"休息登打",公:"公假工時","□":"公假另計","●":"公假扣回"}[kind]||"小時假"));
      }
      if(code==="連補"&&delta===compCredit-officeCredit)hints.add((i+1)+"日連補折抵");
      if(["連公","公"].includes(code)&&delta===8)hints.add((i+1)+"日公假");
    });
    if(field==="超勤"&&redDays?.length&&Math.abs((p.top.length-redDays.length)*8-basic)===delta)hints.add("基本工時調整");
    if(hints.size)lines.push(field+"差額 "+delta+" 小時，請核對"+[...hints].join("、")+"（僅供比對）");
  }
  if(overtime!=null&&overtime<0)differences.push("超勤為負數，請核對內勤假折抵及基本工時");
  if(redDays?.length&&Number.isInteger(basic)){
    const estimate=(p.top.length-redDays.length)*8;
    if(estimate!==basic)lines.push("行事曆試算 "+estimate+" 小時，採勤務系統 "+basic+" 小時");
  }
  return {duty,overtime,differences,lines,estimateText};
}

function dutyIntervals(spans){
  if(!spans?.length)return null;
  const rows=[];
  for(const s of spans){
    const m=/^(翌日\s*)?(\d{1,2})(?::00)?[-–](翌日\s*)?(\d{1,2})(?::00)?$/.exec(s);
    if(!m||+m[2]>23||+m[4]>24)return null;
    const a=+m[2]+(m[1]||+m[2]<8?24:0), b=+m[4]+(m[3]||+m[4]<=8?24:0);
    if(a>=b||b>32)return null;
    rows.push([a,b]);
  }
  rows.sort((a,b)=>a[0]-b[0]);
  return rows.some(([a],i)=>i&&a<rows[i-1][1])?null:rows;
}

function publicIntervals(times){
  if(!times?.length)return null;
  const spans=[];
  for(const time of times){
    const m=/^(翌日\s*)?(\d\d)(?::(\d\d))?[-–](翌日\s*)?(\d\d)(?::(\d\d))?$/.exec(time);
    if(!m)return null;
    // A permit can begin before today's 08:00. A split travel segment belongs to tomorrow.
    const start=+m[2]+(m[1]||(+m[2]<8&&+m[5]<=8&&!m[4])?24:0);
    const end=+m[5]+(m[4]||+m[5]<8||(+m[5]===8&&!Number(m[6]||0))?24:0);
    const a=start*60+Number(m[3]||0);
    const b=end===31&&m[6]==="59"?32*60:end*60+Number(m[6]||0);
    if(a>=b||b>32*60)return null;
    spans.push([a/60,b/60]);
  }
  spans.sort((a,b)=>a[0]-b[0]);
  return spans.some(([a],i)=>i&&a<spans[i-1][1])?null:spans;
}

function trainingPeriods(p,d){
  const refs=p.notices?.[d];
  if(refs?.length!==1||refs[0].state!=="符合")return null;
  const work=dutyIntervals(refs[0].hours), leave=publicIntervals(p.public_leave?.[d]);
  if(!work||!leave||work.some(([a,b])=>!leave.some(([s,e])=>s<=a&&b<=e)))return null;
  return {work,leave};
}

function verifiedMixedPublic(p,d,comparison){
  if(p.notes[d]!=="空白或混合假別，待核"||!comparison.expected||comparison.different||comparison.unknown||
     p.travel?.[d]||!p.notices?.[d]?.[0]?.source||(p.rest_changes?.some(r=>r[0]===d)&&!comparison.adjusted))return false;
  const periods=trainingPeriods(p,d);
  const approved=/^公(?:假)?(\d+)$/.exec(p.lower[d-1].trim());
  if(!periods||!approved||periods.leave.reduce((n,[a,b])=>n+b-a,0)!==+approved[1])return false;
  const parts=[];
  for(const [kind,time,hours] of p.details[d]||[]){
    const span=dutyIntervals([time])?.[0];
    if(!span||!["休息","公假"].includes(kind)||span[1]-span[0]!==Number(hours))return false;
    parts.push([...span,kind==="休息"?"休":"公"]);
  }
  parts.sort(([a],[b])=>a-b);
  if(parts.some(([a],i)=>i&&a<parts[i-1][1]))return false;
  const codes=parts.map(([a,b,k])=>k+(b-a)).join("");
  const work=parts.filter(([,,k])=>k==="公").map(([a,b])=>[a,b]);
  return codes===p.top[d-1].replace(/\s/g,"")&&work.length===periods.work.length&&
    work.every(([a,b],i)=>a===periods.work[i][0]&&b===periods.work[i][1]);
}

function verifiedPublicWarning(p,warning){
  const match=/^(\d{1,2})日差勤待確認：差勤為分段或未確認紀錄$/.exec(warning);
  if(!match)return false;
  const d=Number(match[1]), refs=p.notices?.[d];
  const hours=/^公([1-9]\d?)$/.exec(p.lower[d-1]?.trim());
  if(!hours||refs?.length!==1||!refs[0].source)return false;
  if(p.travel?.[d]){
    if(!["auto","confirmed"].includes(p.travel[d])||!["符合","路程待確認"].includes(refs[0].state))return false;
    const spans=dutyIntervals(p.public_leave?.[d]);
    return spans?.length===1&&spans[0][1]===32&&32-spans[0][0]===Number(hours[1]);
  }
  if(!/^連?公$/.test(p.top[d-1]?.trim()))return false;
  if(!p.public_leave?.[d]?.length&&["符合","差勤待核"].includes(refs[0].state)){
    const work=dutyIntervals(refs[0].hours);
    return !!work&&work.reduce((n,[a,b])=>n+b-a,0)<=Number(hours[1]);
  }
  const periods=trainingPeriods(p,d);
  return !!periods&&periods.leave.reduce((sum,[a,b])=>sum+b-a,0)===Number(hours[1])&&
    periods.leave.every(([s,e])=>periods.work.some(([a,b])=>s<=a&&b<=e));
}

function trainingBreaks(p,d){
  const periods=trainingPeriods(p,d);
  if(!periods)return "";
  const {work,leave}=periods;
  const fmt=h=>(h>=24?"翌日":"")+String(h%24).padStart(2,"0");
  const parts=[];
  for(const [s,e] of leave){
    let cursor=s;
    for(const [a,b] of work){
      if(a<s||b>e)continue;
      if(a>cursor)parts.push((a===work[0][0]?"去程 ":"課間休息 ")+fmt(cursor)+"-"+fmt(a));
      cursor=b;
    }
    if(cursor<e){
      if(cursor===s)return "";
      parts.push((cursor===work.at(-1)[1]?"回程 ":"課間休息 ")+fmt(cursor)+"-"+fmt(e));
    }
  }
  return parts.length?"推算"+parts.join("、"):"";
}

// Compare the entire JSON report except progress. A job ID alone cannot
// detect changes to leave evidence, hour limits or a corrected schedule.
function sameBusyReport(previous,next){
  if(!previous.result||!previous.job||previous.job!==next.job||
     !["queued","running"].includes(previous.state)||previous.state!==next.state)return false;
  const report=({progress,...rest})=>JSON.stringify(rest);
  return report(previous)===report(next);
}

function excelLeaveErrors(warning,top){
  const match=warning.match(/^Excel輪休基準表與勤務系統整日假別不同：(\d{1,2}(?:、\d{1,2})*) 日(?:（班表：([^（）]+)）)?$/);
  if(!match)return;
  const days=match[1].split("、").map(Number),expected=match[2]?.split("、");
  if(new Set(days).size!==days.length||days.some(d=>d<1||d>top.length)||
     (expected&&expected.length!==days.length))return;
  const result=new Map();
  for(const [i,d] of days.entries()){
    const raw=top[d-1].replace(/[\s\ufe0f]/g,"");
    if(!raw)return;
    const actual=/^(休\d+)+$/.test(raw)?"上班（"+raw+"）":({"○":"輪休","⊙":"月輪休"})[raw]||raw;
    const label=expected?"班表為"+expected[i]:"班表與勤務系統整日假別不同";
    result.set(d,label+"，勤務系統為"+actual);
  }
  return result;
}

function correctionChanged(record){
  return record.current!=null&&JSON.stringify(record.current)!==JSON.stringify(record.after);
}

function limitRest(p,limits,rule,moves,plan){
  const diff=(actual,bound)=>Number.isFinite(actual)&&Number.isFinite(bound)?Math.max(0,actual-bound):0;
  const need=Math.max(diff(p.duty_hours,limits.duty),diff(p.overtime_hours,limits.overtime));
  const allocations=[],free={...p.capacity};
  if((!Number.isFinite(limits.duty)||p.duty_hours!==limits.duty)&&
     (!Number.isFinite(limits.overtime)||p.overtime_hours!==limits.overtime))return {need,allocations};
  if(Object.entries(p.gaps).some(([day,n])=>n>moves.reduce((s,[d,,h])=>s+(d===+day?h:0),0)))return {need,allocations};
  for(const [,to,h] of moves)free[to]=(free[to]||0)-h;
  let extra=rule.extra||0;
  for(const day of Object.keys(free).map(Number)){
    if(!Array.isArray(plan[day])||actualRest(p,day)?.join()!==plan[day].join()||
       carried(p,day)||!/^([休]\d+)+$/.test(p.top[day-1].trim())||p.lower[day-1]?.trim())continue;
    const reserved=Math.min(Math.max(0,free[day]),extra);
    extra-=reserved;
    if(free[day]>reserved)allocations.push([day,free[day]-reserved]);
  }
  return {need,allocations};
}
function auditRow(p,rule,month,through,plan={},settings={},redDays=[],reasons={},pendingRest=[]){
  const invalid=p.summary.includes("遞補無效");
  const moves=invalid?[]:[...p.moves,...autoMoves(p,plan,reasons)];
  const inferred=invalid?[]:uniqueRepayments(p,plan,moves,rule.extra||0,reasons);
  moves.push(...inferred);
  const repayments=repaymentStatus(p,plan,through);
  const covered=new Set(Object.values(repayments).flatMap(r=>r.targets));
  const remaining={},unscheduled={},restExempt=new Set(),scheduledReturns=new Set();
  const {events,leave,stops}=monthlyEvents({...p,moves},month,plan,reasons,through);
  const cap=limitRest(p,settings,rule,moves,plan);
  for(const [day,hours] of cap.allocations){
    if(!events.some(([d,body])=>d===day&&body.includes("達超勤時數上限")))
      events.push([day,"休息時間因達超勤時數上限，多排"+hours+"小時",String(month).padStart(2,"0")+"/"+String(day).padStart(2,"0")]);
  }
  if(cap.allocations.length)events.sort((a,b)=>a[0]-b[0]);
  const end=p.top.length, open=through<end;
  const base=p.role==="隊員"?rule.member:rule.officer;
  const expected=Number.isInteger(p.workdays)?p.workdays*base+(p.workdays?rule.extra:0):null;
  const issues=new Set(), errors=new Set(), later=new Set(), rotationDays=new Set();
  let hours=0,monthly=0,gap=0,scheduled=0,reportedGap=0,restIssue=false;
  const differences=[],slotDays=[],futureSlots=[];
  for(const [day,[latest]] of Object.entries(p.corrections||{})){
    if(correctionChanged(latest))errors.add(day+" 日校正後再次異動");
    else if(latest.current==null)issues.add(day+" 日校正後明細待核");
  }
  const dayChecks=new Map();
  const when=(d,msg)=>{
    if(d>0&&d<=through){
      if(!dayChecks.has(+d))dayChecks.set(+d,new Set());
      dayChecks.get(+d).add(msg);
    }
    (d>through?later:issues).add(msg);
  };
  for(const {label,text} of Object.values(repayments)){
    if(label==="待幹部補登"||label==="未休待校正")issues.add(text);
    else if(label==="待補回日")later.add(text);
    else if(label!=="已補回")errors.add(text);
  }
  for(const [day,v] of Object.entries(repayments)){
    if(v.label!=="待補回日"||!changeTarget(p,+day,plan)?.verified)continue;
    const missed=p.rest_changes.filter(r=>r[0]===+day&&r[2]==="missed");
    if(missed.length&&missed.every(r=>r[5]&&p.rest_changes.some(t=>t[2]==="paid"&&
      t[3]===r[3]&&t[4]===r[4]&&t[5]===r[5]&&t[1].length===r[1].length&&changeTarget(p,t[0],plan)?.verified)))
      scheduledReturns.add(+day);
  }
  if(p.noteChanges?.length)issues.add(p.noteChanges.join("、")+" 日備註來源變更，請核對人工內容");
  const evidence=noticeEvidence(p);
  for(const {d,ref} of evidence){
    if(p.travel?.[d]==="mismatch")errors.add(d+" 日路程假與登打不符");
    else if(ref.state==="差勤時段不符")when(d,"公假時段不符");
    else if(ref.state==="工時不符")when(d,"通報工時不符");
    else if(!["符合","訓練已登記","差勤待核"].includes(ref.state))when(d,"公假通報待確認");
  }
  for(const [d,msg] of Object.entries(p.office?.errors||{}))errors.add(d+" 日"+msg);
  for(const [d,msg] of Object.entries(p.office?.pending||{}))issues.add(d+" 日"+msg);
  if(invalid)errors.add("遞補無效");
  const calc=reconcileHours(p,settings,redDays);
  if(cap.need>0)calc.lines.push("依上限尚需多排 "+cap.need+" 小時，請依 Excel 核對");
  for(const msg of calc.differences)issues.add(msg);
  const runs=(p.office?.publicRuns||[]).filter(r=>r.compDays.length);
  const surplus=runs.reduce((total,r)=>total+r.compDays.length*4,0);
  const suggestDays=surplus>0&&calc.overtime!=null&&calc.duty===p.duty_hours&&
    p.overtime_hours===calc.overtime+surplus&&(settings.compCredit??12)===12&&(settings.officeCredit??8)===8?
    runs.flatMap(r=>r.days.filter(d=>d<r.compDays.at(-1))):[];
  if(suggestDays.length)issues.add(suggestDays.join("、")+" 日分段公假接連補，建議改為連公");
  if(p.basic_hours==null&&p.overtime_hours!=null)issues.add("基本工時待查");
  else if(p.basic_hours!=null&&(calc.overtime===null||p.duty_hours==null||p.overtime_hours==null))issues.add("工時待核");
  p.top.forEach((cell,i)=>{
    const day=i+1, isOff=/[○⊙]/.test(cell);
    const adjustment=changeTarget(p,day,plan);
    if(!adjustment?.monthEnd&&!repayments[day]&&p.rest_changes?.some(r=>r[0]===day&&r[2]==="away"&&!r[5]))issues.add(day+" 日跨月待補");
    if(!cell.trim())(day>through?later:errors).add(day+" 日基準表空白");
    else if(!isOff&&!/休\s*\d/.test(cell)&&/[公△補●]\s*\d/.test(cell))
      (day>through?later:errors).add(day+" 日缺休息紀錄");
    if(cell.includes("⊙"))monthly++;
    if(isOff && /休\s*\d/.test(cell)){
      rotationDays.add(day);
      errors.add(day+" 日輪休誤登休息");
      return;
    }
    hours+=Array.from(cell.matchAll(/休\s*(\d+)/g),m=>+m[1]).reduce((a,b)=>a+b,0);
    let conflict=leaveIssue(p,day);
    if(!conflict&&hourlyDay(p,day)&&Array.isArray(plan[day])&&plan[day].length&&
       plan[day].join()!==actualRest(p,day)?.join())conflict="小時假與 Excel 休息時段待核";
    if(conflict)when(day,conflict);
    if(pendingRest.includes(day))return;
    const moved=moves.reduce((s,[from,to,h])=>s+(from===day&&to<=through?h:0),0);
    const missing=Math.max(0,(p.gaps[day]||0)-moved);
    remaining[day]=missing;
    const planned=Math.min(missing,moves.reduce((s,[a,b,h])=>s+(a===day&&b>through?h:0),0));
    unscheduled[day]=missing-planned;
    const comparison=restComparison(p,day,plan);
    if(!conflict&&!missing&&(verifiedMixedPublic(p,day,comparison)||verifiedDeparture(p,day)))restExempt.add(day);
    if(missing){
      if(day>through)later.add("休息時數");
      else{
        gap+=missing;
        scheduled+=planned;
        reportedGap+=Math.min(unscheduled[day],repayments[day]?.due||0);
      }
    }else if(!restExempt.has(day)&&!adjustment?.verified&&!travelPassed(p,day)&&!hourlyDay(p,day)&&plan[day]!=="公假"&&p.notes[day]&&!p.gaps[day]){
      if(day>through)later.add("排休待核");
      else if(!cell.trim())return;
      else if(!p.notes[day].includes("無 Excel")||Object.keys(p.plan).length){
        issues.add("排休待核");
        differences.push(day+" 日 "+p.notes[day]);
      }
    }
    if(repayments[day]||covered.has(day))return;
    if(!conflict&&!missing&&!adjustment&&!comparison.different&&!comparison.unknown&&
        (verifiedDeparture(p,day)||travelPassed(p,day)||(plan[day]==="公假"&&cell.includes("公")&&
         evidence.some(e=>e.d===day)&&evidence.filter(e=>e.d===day).every(e=>["符合","訓練已登記","差勤待核"].includes(e.ref.state)))))
      restExempt.add(day);
    if(adjustment&&!adjustment.verified)when(day,day+" 日休息異動待核");
    if(!(moved&&!missing&&p.gaps[day])){
      if(comparison.split&&comparison.different)when(day,day+" 日一般休息與班表待核對");
      else if(comparison.different)(day>through?futureSlots:slotDays).push(day);
      else if(comparison.unknown)when(day,"無登打時段可比對");
    }
  });
  if(slotDays.length)issues.add(slotDays.join("、")+" 日休息時段不同");
  if(futureSlots.length)later.add(futureSlots.join("、")+" 日休息時段不同");
  if(gap>scheduled)restIssue=true;
  if(gap>scheduled+reportedGap)issues.add("休息缺 "+(gap-scheduled-reportedGap)+"h");
  if(scheduled)later.add("已排補回 "+scheduled+"h");
  const monthIssue=monthly!==rule.monthly;
  if(monthIssue)(open&&monthly<rule.monthly?later:issues).add("月輪休 "+monthly+"/"+rule.monthly);
  if(expected===null)issues.add("上班日待核");
  else if(hours<expected){
    restIssue=true;
    if(!gap)(open?later:issues).add(hours<expected?"月休息缺 "+(expected-hours)+"h":"加休待核");
  }
  if(stops.some(s=>s.source==="資料不符"))errors.add("停休資料不符");
  if(!p.stopSources&&(p.summary.includes("統計與本人用途不符")||p.reports?.[2]?.includes("統計與本人用途不符")))
    errors.add("統計與核准單不符");
  if(p.summary.includes("休息總時數不符"))errors.add("休息總時數不符");
  if(p.summary.includes("職稱待核")||!p.number)issues.add("名冊待核");
  const publicRests=p.top.filter((cell,i)=>plan?.[i+1]==="公假"&&/公/.test(cell)&&/休\d/.test(cell));
  if(!Object.keys(p.plan).length&&p.workdays!==0&&
     !(pendingRest.length&&p.top.some((cell,i)=>pendingRest.includes(i+1)&&cell.includes("休"))&&
       p.top.every((cell,i)=>!cell.includes("休")||pendingRest.includes(i+1)||plan[i+1]==="公假"))&&
     !(publicRests.length===p.workdays&&p.top.every((cell,i)=>!cell.includes("休")||
       (plan?.[i+1]==="公假"&&cell.includes("公")))))issues.add("缺 Excel 原排");
  const unresolved=new Set(p.pending);
  for(const s of stops){
    if(s.use.includes("待核"))unresolved.add(s.day);
    if(/待核|待補/.test(s.reason+s.time))when(s.day,"停休明細待核");
  }
  for(const d of unresolved)when(d,"停休用途待查");
  for(const [day,body,,label] of events){
    if(label)continue;
    if(body.includes("公假")&&/待補|待核/.test(body))when(day,"公假待補");
    if(body.includes("原因待補"))when(day,"遞補事由待補");
  }
  const leaveErrors=new Map(),sourceDays=new Map(),leaveInfo=new Map();
  const warnings=p.warnings.filter(w=>{
    const rest=/^(\d+)日勤務登打錯誤：差勤為公假，勤務為輪休$/.exec(w);
    if(rest&&p.office?.coveredRests?.includes(+rest[1]))return false;
    if(/^公假時段待核(?:：[、\d ]+日)?$|^小時假未見相符核准時段：(?:[、\d ]+日|\d+日（未見當日核准紀錄）)$/.test(w))return false;
    const day=/^(\d+)日差勤待確認：/.exec(w)?.[1];
    if(p.unitMonth&&day&&+day>=1&&+day<=p.lower.length&&!p.lower[day-1].trim()
        &&/^\d+日差勤待確認：原排.+，未見整日差勤紀錄$/.test(w))return false;
    if(day&&p.training?.[day]?.confirmed&&!p.lower[day-1]?.trim())return false;
    return !verifiedPublicWarning(p,w);
  });
  for(const warning of warnings){
    const attendance=warning.match(/^(\d{1,2})日(臨時請假|勤務登打錯誤|差勤待確認)：(.+)$/);
    if(attendance&&+attendance[1]>=1&&+attendance[1]<=p.top.length){
      const day=+attendance[1],title=attendance[2],text=attendance[3];
      if(title==="勤務登打錯誤"){
        errors.add(day+" 日"+text);
        leaveErrors.set(day,text);
      }else{
        leaveInfo.set(day,{title,text});
        if(title==="差勤待確認")issues.add(day+" 日"+title);
      }
      continue;
    }
    const source=warning.match(/^(\d{1,2})日班表來源差異：(Excel .+，GSheet .+)$/);
    if(source&&+source[1]>=1&&+source[1]<=p.top.length){
      sourceDays.set(+source[1],source[2]);
      issues.add(source[1]+" 日班表來源差異");
      continue;
    }
    if(warning.startsWith("歷史紀錄區與勤務系統整日假別不同")){
      issues.add("舊查核結果，請依 Excel 重新查詢全隊");
      continue;
    }
    const mismatch=excelLeaveErrors(warning,p.top);
    if(mismatch){
      for(const [day,text] of mismatch){
        leaveErrors.set(day,text);
        errors.add(day+" 日"+text);
      }
      continue;
    }
    if(p.unitMonth&&warning==="未連結差勤帳號，已略過本人補查")continue;
    if(warning==="本人補查：入口網密碼到期或須更新")continue;
    if(!visibleWarning(warning)||warning.startsWith("本人補查未完成，沿用已查證紀錄："))continue;
    if(warning.startsWith("本人補查")&&unresolved.size)continue;
    const dated=warning.match(/^(\d+)日/);
    when(dated?+dated[1]:0,"來源待核");
  }
  if(through===0)later.add("待勤務日確認");
  const state=errors.size?"error":issues.size?"review":later.size?"future":"done";
  return {p,moves,inferred,cap,dayChecks,repayments,restExempt,scheduledReturns,remaining,unscheduled,state,calc,suggestDays,events,leave,stops,evidence,hours,expected,shortage:Math.max(0,(expected??0)-hours),monthly,monthIssue,gap,restIssue,rotationDays,leaveErrors,sourceDays,leaveInfo,warnings,differences,
    trainingSummary:trainingSummary(p,month),
    pending:[...unresolved].some(d=>d<=through),errors:[...errors],issues:[...errors,...issues],later:[...later]};
}

function matchingPlan(p,plans){
  const matches=plans?.filter(([no,name])=>name===p.name&&(p.personId||no===Number(p.number)));
  return matches?.length===1?matches[0][2]:undefined;
}
function monthlyAudit(data,plans,publicReasons,restReasons,limits,waiting=false,pendingRest=[]){
  const {people,rule,queried}=data;
  const first=String(1911+Number(data.month.slice(0,3)))+"-"+data.month.slice(-2);
  const local=String(queried||"");
  // Taiwan duty days begin at 00:00 UTC. Preserve legacy date-only snapshots.
  const stamp=/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d/.test(local)?
    new Date(local.replace(" ","T")+(/(Z|[+-]\d\d:\d\d)$/.test(local)?"":"+08:00")).toISOString().slice(0,10):local.slice(0,10);
  const asOf=stamp.slice(0,7);
  const end=people[0].top.length;
  const through=asOf<first?0:asOf>first?end:Math.min(end,Number(stamp.slice(8))||0);
  const audits=people.map((p,index)=>{
    const plan=matchingPlan(p,plans);
    const r=auditRow({...p,publicReasons:publicReasons?.[index]},rule,data.month.slice(-2),through,plan,limits||{},data.redDays,restReasons?.[index],pendingRest);
    if(!plan&&r.state==="done"&&p.workdays){
      r.state="review";
      r.issues.push(waiting?"班表讀取中":"休息時段待比對");
    }
    return {...r,index,quota:rule.monthly,open:through<end};
  });
  for(const r of audits){
    for(const [key,label] of [["duty","服勤"],["overtime","超勤"]]){
      const actual=r.p[key+"_hours"], limit=limits?.[key];
      if(actual!=null&&limit!=null&&actual>limit){
        r.issues.push(label+"超出上限 "+Number((actual-limit).toFixed(2))+" 小時");
        if(r.state!=="error")r.state="review";
      }
    }
  }
  for(const r of audits){
    const days=r.p.correctableDays||[];
    const onlyRest=r.issues.every(s=>/日休息時段不同|一般休息與班表待核對/.test(s)&&
      s.match(/\d+/g)?.every(day=>days.includes(+day)));
    if(days.length&&r.state!=="error"&&onlyRest)r.state="correct";
    r.canVerify=!!(r.state==="review"&&r.p.verification&&planAvailable(r)&&!days.length&&!r.pending&&
      !r.shortage&&!r.calc.differences.length&&!r.restIssue&&!r.monthIssue&&!r.cap.need&&
      !r.p.pending?.length&&!r.p.noteChanges?.length&&!Object.values(r.repayments).some(v=>v.owed));
    if(r.canVerify&&r.p.verification.record)r.state=r.later.length?"future":"done";
  }
  function planAvailable(r){return !!matchingPlan(r.p,plans)&&!waiting;}
  return {through,audits};
}

function noteRows(r){
  if(!r.events.length&&!r.p?.manualNotes?.length)return [[null,"無",""]];
  const rows=[],groups=new Map();
  for(const event of r.events){
    // Approval and audit checks always use the original event. Only the note and its copy use the override.
    const [day,body,date,label,edit]=event;
    const display=edit?[day,edit.text||body,date,label,[edit]]:event;
    const training=r.p?.training?.[day];
    const notices=(r.p?.notices?.[day]||[]).filter(ref=>ref.source&&!ref.linkedDay&&!ref.travel);
    const ref=notices.length===1?notices[0]:null;
    const kind=/^(公假|輪休公假|連休公假) (.+)$/.exec(body);
    let key;
    if(!label&&kind&&training?.public&&kind[2]===training.title&&(training.reference?.trim()||notices.length)){
      key=JSON.stringify(["registered",training.start,training.end,training.reference,body]);
    }else if(!label&&kind&&!training&&ref?.state==="符合"&&/訓練|受訓|講習|研習/.test(kind[2]+ref.title)&&
             (ref.manual||(ref.month&&ref.tab&&ref.row))){
      key=JSON.stringify(["notice",ref.source,ref.month,ref.tab,ref.row,ref.title,body]);
    }
    if(!key){
      rows.push(display);
      continue;
    }
    if(edit)key=JSON.stringify([key,display[1]]);
    if(!groups.has(key)){
      const row=[...display];
      groups.set(key,{row,dates:new Set([date])});
      rows.push(row);
    }else{
      const {row,dates}=groups.get(key);
      if(dates.has(date)){
        // Distinct reasons on the same date must remain individually editable.
        if(edit&&!row[4].some(item=>item.ref===edit.ref))rows.push(display);
        continue;
      }
      dates.add(date);
      row[2]+="、"+date.slice(3);
      if(edit)row[4].push(edit);
    }
  }
  if(r.p?.manualNotes?.length){
    for(const note of r.p.manualNotes)rows.push([note.day,note.text,note.date,null,null,false,note]);
    rows.sort((a,b)=>a[0]-b[0]);
  }
  return rows;
}
function notesText(group){
  function safe(v){
    v=String(v);
    if(/^\s*[=+\-@]/.test(v))v="'"+v;
    return /["\n\t\r]/.test(v)?'"'+v.replaceAll('"','""')+'"':v;
  }
  return group.map(r=>noteRows(r).map(([,body,date],i)=>
    [i?"":r.p.name,date,body].map(safe).join("\t")).join("\n")).join("\n\n");
}

function restGroups(choices, by, person="", day="", source="", changeIds=new Set()){
  const rows=[];
  for(const [id,text] of Object.entries(choices)){
    if(source==="changes"&&!changeIds.has(id))continue;
    const match=/^(\d+) 番 (.+?)　(\d{1,2}) 日　(.+?) → (.+)$/.exec(text);
    if(!match){
      if(!person&&!day)rows.push({id,text,bulk:false});
      continue;
    }
    const [,no,name,date,before,after]=match, who=no+" 番 "+name;
    if((person&&person!==who)||(day&&day!==date))continue;
    rows.push({id,text,bulk:true,no:+no,person:who,date:+date,before,after});
  }
  const groups=new Map();
  rows.sort((a,b)=>Number(b.bulk)-Number(a.bulk)||(by==="day"?
    a.date-b.date||a.no-b.no:a.no-b.no||a.date-b.date));
  for(const row of rows){
    const title=!row.bulk?"其他":by==="day"?row.date+" 日":row.person;
    if(!groups.has(title))groups.set(title,{title,items:[]});
    groups.get(title).items.push(row);
  }
  return [...groups.values()];
}

if(typeof module!=="undefined")module.exports={monthlyAudit,sameBusyReport,restComparison,restText,trainingBreaks,visibleWarning,stopChecks,attendanceText,auditRow,noteRows,notesText,restGroups,delayText,repaymentDays,suggestedMoves,verifiedDeparture,moveError};
