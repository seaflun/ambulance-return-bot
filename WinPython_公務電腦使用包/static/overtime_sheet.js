"use strict";
// The template already owns labels, formulas and the manual completion column.
function sheetPreview(people, tab, month) {
  const two=n=>String(n).padStart(2,"0"), date=d=>two(month)+"/"+two(d);
  const period=t=>String(t||"").replace(/:00\b/g,"").replace(/[~～–—]/g,"-");
  const clean=v=>String(v??"").replace(/[\t\r\n]+/g," ").trim();
  function stopReason(raw){
    const text=clean(raw), rescue=text.includes("救護"), fire=/火警|火災/.test(text);
    if(/訓練|講習|演練|宣導|課程|授課/.test(text))return text;
    if(rescue&&fire)return "事由待核（"+text+"）";
    return rescue?"救護出勤":fire?"火警出勤":text||"事由待補";
  }
  const rows=[], labels=[], ordered=[...people].sort((a,b)=>(+a.number||999)-(+b.number||999));
  let uncertain=false;
  for(const p of ordered){
    const name=p.number+p.name, events=[], leave=[], stops=[], notes=[], times=[], reasons=[], uses=[];
    function record(d,body,out,space=" "){
      events.push([date(d),body]);
      out.push(date(d)+space+body);
    }
    function stop(d,h,t,why,use){
      const span="("+(t||"時段待核")+")", reason=why||"事由待補";
      times.push(date(d)+span);reasons.push(reason);uses.push(use);
      record(d,"停休"+(h||"待核")+"小時"+span+"   "+reason+"("+use+")",stops);
    }
    p.top.forEach((upper,i)=>{
      const d=i+1, lower=p.lower[i], details=p.details[d]||[], grouped=new Map();
      for(const [kind,t,h,why] of details){
        if(!kind.includes("公假"))continue;
        const key=JSON.stringify([kind,why]);
        if(!grouped.has(key))grouped.set(key,{kind,why,h:0,t:[]});
        const entry=grouped.get(key);
        entry.h+=Number(h);entry.t.push(period(t));
      }
      let found=false;
      for(const {kind,why,h,t} of grouped.values()){
        const pub=kind.includes("公假");
        found ||= pub;
        record(d,clean(kind)+(h||"待核")+"小時("+t.join("、")+")   "+(clean(why)||(pub?"事由待補":"")),pub?leave:notes);
      }
      if(!found && /[公□●路]/.test(upper+lower))record(d,"公假類 "+clean(lower||upper)+" 事由待補",leave);
      const approved=p.approvals[d]||[], stats=p.stats[d]||[], entries=details.filter(x=>x[0]==="停休");
      if(!approved.length&&!stats.length&&!entries.length&&!/停/.test(upper+lower))return;
      const pending=p.pending.includes(d);
      if(approved.length){
        for(const [h,use,t,why] of approved)stop(d,h,period(t),stopReason(why),pending?"用途待核":use+h+"小時");
      }else{
        const sum=s=>[...s.matchAll(/停(\d+)/g)].reduce((n,m)=>n+Number(m[1]),0);
        const h=sum(lower)||sum(upper), paid=stats[0]?.[1];
        const use=pending||!h||![0,h].includes(paid)?"用途待核":"暫列"+(paid?"超勤加班費":"補休")+h+"小時";
        if(entries.length>1){
          const exact=entries.every(x=>Number(x[2])>0)&&entries.reduce((n,x)=>n+Number(x[2]),0)===h;
          for(const [,t,n,why] of entries)stop(d,n,period(t),stopReason(why),
            !exact||pending||![0,h].includes(paid)?"用途待核":"暫列"+(paid?"超勤加班費":"補休")+n+"小時");
        }else stop(d,h,period(entries[0]?.[1]),stopReason(entries[0]?.[3]),use);
      }
    });
    for(const [from,to,h,why] of (p.summary?.includes("遞補無效")?[]:p.moves))
      record(from,"休息時間因"+(clean(why)||"原因待補")+"延誤，補於"+date(to)+(h===2?"":"（"+h+"小時）"),notes,"");
    notes.sort();
    if(tab==="0"){
      if(!events.length)continue;
      if(rows.length){rows.push(["","",""]);labels.push("");}
      events.sort((a,b)=>a[0].localeCompare(b[0])).forEach(([dt,body],i)=>{
        rows.push([i?"":p.name,dt,body]);labels.push("");
      });
    }else{
      labels.push(name);
      rows.push((tab==="1"?[leave,stops,notes]:[times,reasons,uses]).map(a=>a.join("\n")));
    }
    uncertain ||= !p.number || p.pending.length>0 || p.warnings.length>0;
  }
  const [start,headers]={
    "0":["A1",["姓名","日期","備註"]],
    "1":["C2",["公假","停休","備註"]],
    "2":["B3",["停休日期及時間","停休事由","停休補休 轉換 超勤時數"]]
  }[tab];
  function escapeCell(v){
    if(/^\s*[=+\-@]/.test(v))v="'"+v;
    return /["\n\t\r]/.test(v)?'"'+v.replaceAll('"','""')+'"':v;
  }
  return {rows,labels,start,headers,uncertain:uncertain||rows.some(row=>row.some(v=>/待核|待補|暫列/.test(v))),
          tsv:rows.map(row=>row.map(escapeCell).join("\t")).join("\n")};
}
