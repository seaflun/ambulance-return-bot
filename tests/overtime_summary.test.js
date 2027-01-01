"use strict";
const test=require("node:test"), assert=require("node:assert/strict");
const {auditRow,noteRows,notesText,stopChecks,attendanceText}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
const rule={monthly:2,member:2,officer:2,extra:0};

test("整月與個人共用假日，缺少班表假日才採用辦公日曆",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function holidayDays("),src.indexOf("function excelDayStatus(")),ctx);
  assert.deepEqual(ctx.holidayDays({redDays:[]},[25]),[25]);
  assert.deepEqual(ctx.holidayDays({redDays:[1,2]},[3]),[1,2]);
  assert.equal(ctx.holidayDays({},null).length,0);
});

test("切換工時與整月保留相同番號姓名按鈕，未到勤務日只在日期提示說明",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},el=(tag,textContent,className="")=>({
    tag,textContent,className,children:[],dataset:{},classList:{toggle(){},names:[],add(...args){this.names.push(...args);}},
    append(...args){this.children.push(...args);},prepend(item){this.children.unshift(item);},
    replaceChildren(...args){this.children=args;},setAttribute(k,v){this[k]=v;},
    get lastChild(){return this.children.at(-1);}
  });
  const r={p:{number:1,name:"王小明",top:["休"],unitMonth:true},state:"future",issues:[],later:[],
    calc:{differences:[],lines:[]},stops:[],leave:[],evidence:[]};
  const ctx={el,$:id=>nodes[id]??=el(id),current:{},through:0,tab:"1",reportMode:"hours",
    data:()=>({month:"116-01",people:[r.p]}),states:{future:"待勤務日確認"},mark(){},
    restCache:{plans:{},pendingRest:[]},bookProblem:"",monthCells:()=>[],futureNotes:()=>[]};
  const part=(start,end)=>src.slice(src.indexOf(start),src.indexOf(end));
  require("node:vm").runInNewContext(part("function reportHeader(","function list(")+
    part("function holidayDays(","let reportMode=")+part("function teamReport(","let reasonTarget"),ctx);
  ctx.teamReport([r]);
  const [header,body]=nodes.preview.children;
  const hours=body.children[0].children[0].children[0];
  ctx.reportMode="month";
  ctx.teamReport([r]);
  const [dates,rows]=nodes.monthOverview.children[0].children;
  const month=rows.children[0].children[0].children[0];
  for(const link of [hours,month]){
    assert.equal(link.tag,"button");
    assert.equal(link.children[0].textContent,"01");
    assert.equal(link.children[1].textContent,"跨單位");
    assert.equal(typeof link.onclick,"function");
  }
  assert.equal(hours.className,month.className);
  assert.deepEqual(hours.classList.names,month.classList.names);
  assert.ok(hours.classList.names.includes("reportIdentity"));
  assert.equal(header.children[0].children.length,6);
  const day=dates.children[0].children[1];
  assert.ok(!day.classList.names.includes("futureDay"));
  assert.match(day.title,/待勤務日確認/);
  assert.equal(day.dataset.excel,"已排");
});

test("日期色條只採用已核對的 Excel，分開待排及公式錯誤",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function excelDayStatus("),src.indexOf("function renderMonthOverview(")),ctx);
  const rest={plans:{},pendingRest:[6,8]};
  assert.equal(ctx.excelDayStatus(5,rest,""),"已排");
  assert.equal(ctx.excelDayStatus(6,rest,""),"待排");
  assert.equal(ctx.excelDayStatus(7,rest,""),"已排");
  assert.equal(ctx.excelDayStatus(5,null,""),"");
  assert.equal(ctx.excelDayStatus(6,null,"6號 G10 至 G33 休息公式結果整欄空白"),"公式異常");
  assert.equal(ctx.excelDayStatus(6,null,"16號 G10 公式錯誤"),"");
});

test("開啟預排預覽自動查詢兩份來源，跨年切換丟棄過期回覆",async()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const shown=[],calls=[];
  const ctx={document:{body:{dataset:{otRole:"owner"}}},version:1,bookSeq:3,bookBusy:false,
    current:{dutyPreview:{updated:42}},month:()=>"116-01",data:()=>null,setTimeout:fn=>fn(),
    renderDutySummary:r=>shown.push(r),api:async(path,v)=>{
      assert.equal(path,"month");assert.equal(v.month,"116-01");assert.equal(v.updated,42);
      calls.push(v.action);
      return v.request?{preview:{source:"Excel"},excel:"Excel 已核對",sheet:"GSheet 已核對"}:{pending:true,request:"a"};
    }};
  require("node:vm").runInNewContext(src.slice(src.indexOf("async function refreshPreviewSources"),src.indexOf("function renderDutySummary(")),ctx);
  await ctx.refreshPreviewSources();
  assert.deepEqual(calls,["previewSources","previewSources"]);
  assert.equal(shown.at(-1).sourceStatus,"Excel 已核對 · GSheet 已核對");
  ctx.api=async()=>{ctx.month=()=>"115-12";return {preview:{source:"old"}};};
  await ctx.refreshPreviewSources();
  assert.equal(shown.some(r=>r.source==="old"),false);
  ctx.document.body.dataset.otRole="viewer";
  ctx.api=()=>assert.fail();
  const count=shown.length;
  await ctx.refreshPreviewSources();
  assert.equal(shown.length,count);
});

test("智慧校正按日及番號數字排序，排除已核對分段，保留衝突與未核對列",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function smartList("),src.indexOf("function revisionTools(")),ctx);
  const row=(name,number)=>({p:{name,number,warnings:[],top:[],lower:[]},sourceDays:new Map(),
    leaveErrors:new Map(),leaveInfo:new Map(),suggestDays:[],stops:[],warnings:[],restExempt:new Set([3])});
  const a=row("甲","2"),b=row("乙","10");
  const notes=[{name:"甲",day:3,advisory:true,reason:"缺少可比對的 Excel 休息時段"},
    {name:"甲",day:3,reason:"3日差勤待確認：差勤為分段或未確認紀錄"},
    {name:"甲",day:12,reason:"勤務異動"},{name:"乙",day:2,reason:"時段衝突"},
    {name:"甲",day:2,reason:"姓名待核"}];
  a.p.warnings=[notes[1].reason];
  const r={notes,choices:{},smart:{}};
  const rows=ctx.smartList(r,[a,b]);
  assert.equal(rows.length,3);
  assert.equal(ctx.sortSmart(rows,"day").map(v=>v.name+v.day).join(),"甲2,乙2,甲12");
  assert.equal(ctx.sortSmart(rows,"number").map(v=>v.name+v.day).join(),"甲2,甲12,乙2");
  assert.equal(ctx.smartList(r,[]).length,4);
  a.leaveInfo.set(3,{title:"差勤待確認",text:"未核實"});
  assert.equal(ctx.smartList(r,[a,b]).length,4);
});

test("智慧校正同人同日合併，公假、實際請假、停休及待補登僅供核對",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function smartList("),src.indexOf("function revisionTools(")),ctx);
  const p={name:"甲",number:2,top:["○","公","○","休2","休2"],warnings:[]};
  const r={choices:{},smart:{}};
  for(let day=1;day<=5;day++){
    r.smart[day]={kind:"revision",no:2,name:"甲",day};
    r.choices[day]="02 番 甲　"+day+" 日　○ → 連○";
  }
  const rows=ctx.smartList(r,[{p,sourceDays:[[1,"來源"]],leaveErrors:[[1,"班表"]],
    leaveInfo:[[3,{title:"差勤待確認",text:"待核"}]],suggestDays:[2],stops:[{day:4,use:"用途待核"}],
    repayments:{5:{label:"待幹部補登",text:"尚欠 2 小時"}}}]);
  assert.equal(rows.length,5);
  const notes=[{name:"甲",day:7,reason:"07日 ○停1 → ○ · 已過日期",advisory:true},
    {name:"甲",day:8,reason:"勤務與上次回查不同，可能已人工修改"}];
  const list=ctx.smartList({choices:{},smart:{},notes},[]);
  assert.equal(list.find(v=>v.day===7).state,"已過日期");
  assert.equal(list.find(v=>v.day===8).state,"需人工核對");
  assert.deepEqual([...rows.filter(x=>x.token).map(x=>x.day)],[1]);
  assert.ok(rows[0].categories.includes("內勤連假"));
  assert.equal(rows.find(x=>x.day===5).state,"待幹部補登");
});

for(const mode of ["schedule","revision"])test(mode+" 校正須勾選並確認指定日期，取消不送出",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},calls=[],prompts=[],boxes=[];
  const ctx={$:id=>nodes[id]??={classList:{toggle(){}},querySelectorAll:()=>boxes},reviewed:"job",
    teamTarget:()=>({mode,month:"115-12",leader:"甲"}),restSelection:null,sheetOnly:false,
    selectedIds:()=>boxes.map(b=>b.value),teamRequest:action=>calls.push(action),
    confirm:msg=>{prompts.push(msg);return prompts.length===2;}};
  const part=(a,b)=>src.slice(src.indexOf(a),src.indexOf(b,src.indexOf(a)));
  require("node:vm").runInNewContext(part("function showTeamTarget","function clearChoices")+
    part('$("cleanupList").onchange=',"function teamLabel")+
    part('$("teamConfirm").onclick=',"function gate("),ctx);
  ctx.showTeamTarget();
  if(mode==="revision")assert.match(nodes.teamHelp.textContent,/無預排快照.*明日.*核對.*上班.*輪休.*逐日勾選.*回查/);
  nodes.cleanupList.onchange();
  assert.equal(nodes.teamConfirm.disabled,true);
  boxes.push({value:"selected",parentElement:{textContent:"28 番 甲　26 日　輪休 → 上班（恢復休息 12–14）"}});
  nodes.cleanupList.onchange();
  assert.equal(nodes.teamConfirm.textContent,"確認校正 1 筆");
  nodes.teamConfirm.onclick();
  assert.equal(calls.length,0);
  assert.match(prompts[0],/115-12.*[\s\S]*28 番 甲　26 日/);
  nodes.teamConfirm.onclick();
  assert.deepEqual(calls,["confirm"]);
});

test("勤務表公式異常暫停查詢與校正，保留舊結果及換檔入口，重讀正常後恢復",async()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},saved={queried:"before"};
  const $=id=>nodes[id]??={value:"",options:[],selectedOptions:[],replaceChildren(...a){this.options=a;}};
  $("leader").options=[{}];$("leader").value="甲";
  const result={mounted:true,selected:"測試.xlsm",files:[{name:"測試.xlsm",mtime:1}],
    bookProblem:"輪休基準表 AH6 人數公式錯誤（#NAME?）"};
  const ctx={$,month:()=>"115-12",dailyState(){},filingState(){},overview(){},Option:class{},current:{state:"done",result:saved},
    data:()=>saved,workerPaused:false,working:false,api:async()=>result};
  const part=(a,b)=>src.slice(src.indexOf(a),src.indexOf(b,src.indexOf(a)));
  require("node:vm").runInNewContext(part("let restCache=",'$("bookRefresh").onclick=')+
    part("function queryState()", "if(!consoleEntry)"),ctx);
  await ctx.books();
  for(const id of ["query","teamOpen","duty","missing"])assert.equal($(id).disabled,true);
  for(const id of ["bookPick","bookRefresh"])assert.equal($(id).disabled,false);
  assert.match($("bookState").textContent,/AH6.*#NAME\?.*保留.*重新搜尋/);
  assert.equal(ctx.current.result,saved);
  result.bookProblem="";
  await ctx.books();
  for(const id of ["query","teamOpen","duty","missing"])assert.equal($(id).disabled,false);
  $("teamActions").disabled=true;ctx.queryState();
  assert.equal($("duty").disabled,true);
  $("teamActions").disabled=false;$("leader").value="";ctx.queryState();
  assert.equal($("duty").disabled,true);
  $("leader").value="甲";ctx.queryState();
  assert.equal($("duty").disabled,false);
  assert.match($("duty").title,/幹部同步差勤.*本人帳號/);
  assert.equal($("bookState").textContent,"");
  result.files=[];result.selected="";result.mounted=true;
  await ctx.books();
  assert.equal($("teamOpen").disabled,false);
  assert.equal($("query").disabled,false);
  assert.match($("bookState").textContent,/GSheet/);
});

test("月初預排再次顯示月份、幹部與檔名，取消確認不送出",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={bookPick:{value:"測試勤務表.xlsm"}},calls=[],prompts=[];
  const ctx={$:id=>nodes[id]??={},reviewed:"job",restSelection:null,
    teamTarget:()=>({mode:"initial",month:"115-12",leader:"甲"}),teamRequest:a=>calls.push(a),
    confirm:msg=>{prompts.push(msg);return prompts.length===2;}};
  require("node:vm").runInNewContext(src.slice(src.indexOf('$("teamConfirm").onclick='),src.indexOf("function gate(")),ctx);
  nodes.teamConfirm.onclick();
  assert.deepEqual(calls,[]);
  assert.match(prompts[0],/115-12.*甲\nExcel：測試勤務表.xlsm/);
  nodes.teamConfirm.onclick();
  assert.deepEqual(calls,["confirm"]);
  nodes.bookPick.value="";
  ctx.teamTarget=()=>({mode:"sheetInitial",month:"116-01",leader:"甲"});
  nodes.teamConfirm.onclick();
  assert.match(prompts[2],/116-01.*甲\n來源：GSheet/);
  assert.deepEqual(calls,["confirm"]);
  ctx.confirm=()=>true;
  nodes.teamConfirm.onclick();
  assert.deepEqual(calls,["confirm","confirm"]);
});

test("月初預排顯示兩個主操作，查看 GSheet 收在更多，切換來源不送出登打",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},calls=[];
  for(const id of ["initialMode","planSource","dutyViewMode","planMore","sheetView"]){
    nodes[id]={setAttribute(k,v){this[k]=v;}};
  }
  nodes.teamMode={querySelectorAll:()=>[nodes.initialMode,nodes.dutyViewMode,nodes.sheetView]};
  nodes.teamDialog={showModal(){}};
  const ctx={$:id=>nodes[id],sheetOnly:true,activity:null,revisionRun:null,setTeamSection:()=>{},teamRequest:a=>calls.push(a)};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function openTeam("),src.indexOf('$("teamMode").onclick=')),ctx);
  ctx.openTeam(false);
  assert.equal(nodes.initialMode.value,"sheetInitial");
  assert.equal(nodes.initialMode["aria-pressed"],"true");
  assert.equal(nodes.planMore.hidden,false);
  ctx.openTeam(true);
  assert.equal(nodes.dutyViewMode["aria-pressed"],"true");
  ctx.sheetOnly=false;
  ctx.openTeam(false);
  assert.equal(nodes.initialMode.value,"initial");
  assert.equal(nodes.planMore.hidden,true);
  assert.deepEqual(calls,["read","preview","read"]);
});

test("切換至智慧校正只讀取既有結果，執行中禁止切換",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},calls=[],option={getAttribute:()=>"false",setAttribute:(k,v)=>calls.push(v)};
  option.value="revision";
  const ctx={$:id=>nodes[id]??={querySelectorAll:()=>[option]},teamBusy:false,sheetOnly:false,
    resetTeam:()=>calls.push("clear"),teamRequest:a=>calls.push(a)};
  require("node:vm").runInNewContext(src.slice(src.indexOf('$("teamMode").onclick='),src.indexOf('$("teamClose").onclick=')),ctx);
  const click=()=>nodes.teamMode.onclick({target:{closest:()=>option}});
  click();
  ctx.teamBusy=true;
  click();
  assert.deepEqual(calls,["true","clear","read"]);
});

test("上方待勤務日確認卡沿用狀態篩選，查核結果的來源緊接日期",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const node=(tag,text)=>({tag,text,dataset:{},children:[],append(...a){this.children.push(...a);},
    prepend(...a){this.children.unshift(...a);},replaceChildren(...a){this.children=a;},setAttribute(){}});
  const metrics=node(),ctx={el:node,$:()=>metrics,document:{createElementNS:()=>node()},
    audits:[{state:"done"},{state:"future"},{state:"review",later:["待核"]}],applyFilter(){},
    noticeLink:()=>node("a"),showNotices:id=>{ctx.opened=id;},noticeStatus:()=> "符合"};
  const section=(start,end)=>src.slice(src.indexOf(start),src.indexOf(end,src.indexOf(start)));
  require("node:vm").runInNewContext(section("const states=","function futureNotes")+
    section("function matchesStatus","function overview")+
    section("const cards={all:","const choice=")+section("function noticeLine","function showNotices"),ctx);
  const card=metrics.children.find(b=>b.dataset.filter==="future");
  assert.ok(card);
  assert.deepEqual(card.children[1].children.map(n=>n.text),["待勤務日確認","01"]);
  card.onclick();assert.equal(ctx.filter,"future");
  for(const manual of [true,false]){
    const ref={manual,source:"sample",hours:["06-08"]};
    const line=ctx.noticeLine(ref,true);
    line.prepend("3 日 ");
    const action=line.children[1];
    assert.equal(action.tag,manual?"button":"a");
    assert.equal(line.children.find(n=>n.tag==="strong").text,"符合");
    if(manual){action.onclick();assert.equal(ctx.opened,"sample");}
    assert.equal(ctx.noticeLine(ref).children[0].text,"符合");
  }
});

test("連續進度更新只建立一次台灣時間格式器，跨日與失敗提示維持原樣",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={}, get=id=>nodes[id]??={append(){},replaceChildren(){this.textContent="";}};
  let formats=0;
  function DateTimeFormat(...args){formats++;return new Intl.DateTimeFormat(...args);}
  const ctx={$:get,el:()=>({setAttribute(){}}),Intl:{DateTimeFormat},monthActivity(){}};
  require("node:vm").runInNewContext(src.slice(src.indexOf("const liveSteps="),src.indexOf("function openMonth(")),ctx);
  for(const [code,stage] of [["syncBase","同步基準表差勤"],["statistics","停休統計"]]){
    ctx.liveProgress({state:"running",progress:{code,started:12,changed:12,now:14}});
    assert.equal(nodes.liveTitle.textContent,"本次查詢 · "+stage);
  }
  for(const offset of [-1,0,1,43200]){
    const changed=Date.UTC(2026,11,31,16)/1000+offset;
    ctx.liveProgress({state:"running",progress:{code:"portal",started:changed,now:changed+62,changed}});
    const clock=new Date(changed*1000).toLocaleTimeString("zh-TW",{hour12:false,timeZone:"Asia/Taipei"});
    assert.ok(nodes.liveTime.textContent.endsWith(clock));
  }
  ctx.liveProgress({state:"failed",progress:{code:"legacy"}});
  assert.equal(nodes.queryLive.hidden,true);
  assert.equal(formats,1);
});
const p={name:"甲",number:"2",role:"隊員",workdays:1,top:["⊙","休2","⊙"],lower:["","",""],
  stats:{},details:{},approvals:{},pending:[],gaps:{},moves:[],notes:{},plan:{2:2},summary:"",warnings:[]};
test("整月總覽沿用消防日、原始兩列和逐日核對結果，不把整月問題套到每天",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={through:2};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function monthCells("),src.indexOf("function monthDetail(")),ctx);
  const person={...p,top:["⊙","休2",""],lower:["","停1停2",""],correctableDays:[2],
    warnings:["1日勤務登打錯誤：測試差異"]};
  const audit=auditRow(person,rule,"12",2);
  const days=ctx.monthCells(audit);
  assert.equal(days[0].tone,"error");
  assert.match(days[0].messages.join(" "),/測試差異/);
  assert.equal(days[1].upper,"休2");
  assert.equal(days[1].lower,"停1停2");
  assert.match(days[1].messages.join(" "),/待執行校正/);
  assert.equal(days[2].tone,"future");
  assert.equal(days[2].lower,"");
  const normal=ctx.monthCells(auditRow({...p,workdays:null},rule,"12",2));
  assert.equal(normal[0].tone,"");
  const reminder=ctx.monthCells({...audit,p:{...person,resubmitDays:[1,3]}});
  assert.equal(reminder[0].tone,"error");
  assert.equal(reminder[2].tone,"future");
  assert.equal(reminder[2].resubmit,true);
  assert.deepEqual(reminder[2].messages,days[2].messages);
});
test("整月總覽逐日保留無日期文字的停休待查及差勤警示",()=>{
  const person={...p,pending:[2],lower:["","停1",""]};
  const active=auditRow(person,rule,"12",2);
  assert.ok(active.dayChecks.get(2).has("停休用途待查"));
  assert.equal(active.dayChecks.has(1),false);
  assert.equal(auditRow(person,rule,"12",1).dayChecks.has(2),false);
});
test("待排休息日期依月份合併連續區間，不略過中間已排日期",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function pendingRestNotice"),src.indexOf("async function books(")),ctx);
  assert.match(ctx.pendingRestNotice("116-01",[6,7,9,30,31]),/^1\/6～1\/7、1\/9、1\/30～1\/31 尚未填入班長番號/);
  assert.equal(ctx.pendingRestNotice("116-01",[]),"");
});

test("未填班長番號僅暫略對應日的原排查核，保留其他日期的差異",()=>{
  const person={...p,plan:{},notes:{2:"無 Excel 原排"},details:{2:[["休息","14–16","2",""]]}};
  const check=(pending,plan={})=>auditRow(person,rule,1,3,plan,{},[],{},pending);
  assert.ok(check([]).issues.includes("缺 Excel 原排"));
  assert.ok(!check([2]).issues.includes("缺 Excel 原排"));
  assert.ok(check([3],{2:[12,13]}).issues.some(v=>v.includes("休息時段不同")));
  assert.ok(!auditRow({...person,plan:{1:2}},rule,1,3,{}, {},[],{},[2]).issues.includes("排休待核"));
});
const run=(changes={},day=3)=>auditRow({...p,...changes},rule,12,day);
test("整段訓練請公假涵蓋連休輪休，保留勤務基準與實際時數",()=>{
  const x={top:["連公","連○","連公"],lower:["公","公","公"],office:{coveredRests:[2]},
    notices:{2:[{state:"查無通報"}]},training:{},details:{2:[["連休(輪休)","08–20","8",""]]},
    warnings:["2日勤務登打錯誤：差勤為公假，勤務為輪休","2日臨時請假：另待核"]};
  for(const d of [1,2,3])x.training[d]={title:"TP訓",during:true,public:d!==2,start:"2026-12-01",end:"2026-12-03"};
  const copy=structuredClone(x),r=run(x),prior=run({...x,office:{}});
  assert.deepEqual(x,copy);
  assert.equal(r.leaveErrors.size,0);
  assert.equal(r.leaveInfo.get(2).text,"另待核");
  assert.ok(!r.evidence.some(item=>item.d===2));
  assert.ok(!r.events.some(([day,text])=>day===2&&text.includes("事由待補")));
  assert.deepEqual(r.calc,prior.calc);
  assert.ok(prior.leaveErrors.has(2));
  assert.match(r.trainingSummary[0],/TP訓.*12\/01.*12\/03.*公假 3 天.*公假 2 天.*輪休 1 天/);
  assert.ok(run({...x,warnings:["2日勤務登打錯誤：差勤為補休，勤務為輪休"]}).leaveErrors.has(2));
});

test("訓練登記只取代缺少來源的提醒，保留衝突、未確認差勤與原始資料",()=>{
  const x={top:["⊙","連公","⊙"],lower:["","",""],details:{2:[["連休(公假)","08–20","8",""]]},
    training:{2:{public:true,title:"TP訓",hours:null,reference:"通報一",restricted:true}},
    warnings:["2日差勤待確認：原排公假，未見整日差勤紀錄"]};
  const copy=structuredClone(x), r=run(x);
  assert.deepEqual(x,copy);
  assert.ok(!r.issues.includes("公假通報待確認")&&!r.issues.includes("公假待補"));
  assert.ok(r.leaveInfo.has(2));
  assert.equal(r.evidence[0].ref.state,"訓練已登記");
  assert.ok(run({...x,notices:{2:[{state:"工時不符"}]}}).issues.includes("通報工時不符"));
  assert.ok(run({...x,notices:{2:[{state:"通報衝突"}]}}).issues.includes("公假通報待確認"));
  const manual={2:{...x.training[2],confirmed:true,reason:"已向原單位核實"}};
  assert.ok(!run({...x,training:manual}).leaveInfo.has(2));
  assert.ok(run({...x,training:manual,lower:["","補",""]}).leaveInfo.has(2));
  assert.ok(run({...x,training:manual,warnings:["2日勤務登打錯誤：差勤為補休，勤務為公假"]}).leaveErrors.has(2));
});
test("超勤輪詢一日、斷線恢復、資料異動及過期回應",async()=>{
  const {sameBusyReport}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const source=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const reloadSource=source.slice(source.indexOf("async function reload("),source.indexOf("async function submit("));
  const pending=new Set(), errors=[];
  let draws=0, ticks=0, elapsed=0, count=0;
  const live={state:"running",job:"job",result:{people:[{personId:"1",name:"甲"}],queried:"2026-12-16T09:00"}};
  const read=async()=>({...live,progress:{count:++count}});
  const ctx={sameBusyReport,filingLocked:()=>false,activity:null,version:0,timer:null,current:{},selected:0,restCache:null,
    api:read,month:()=>"115-12",data:()=>ctx.current.result,
    $:()=>({classList:{toggle(){}},querySelector:()=>({})}),placeTools(){},queryState(){},
    renderDutySummary(report){assert.equal(report,undefined);},overview(){draws++;},liveProgress(){ticks++;},error(message){errors.push(message);},
    setTimeout(fn,ms){const task={fn,ms};pending.add(task);return task;},
    clearTimeout(task){pending.delete(task);}};
  require("node:vm").runInNewContext(reloadSource,ctx);
  async function step(delay=2500){
    assert.equal(pending.size,1);
    const [task]=pending;
    pending.delete(task);
    assert.equal(task.ms,delay);
    elapsed+=task.ms;
    await task.fn();
  }
  await ctx.reload();
  for(let i=0;i<34560;i++)await step();
  assert.deepEqual([elapsed,ticks,draws,ctx.current.progress.count],[86400000,34561,1,34561]);
  ctx.api=async()=>{throw new Error("offline");};
  await step();
  assert.deepEqual(errors,["offline"]);
  ctx.api=read;
  await step(5000);
  assert.equal(draws,2);
  live.limits={duty:5};
  await step();
  assert.equal(draws,3);
  live.reportTag="v1";
  await ctx.reload();
  const prior=ctx.current.result, beforeDraws=draws;
  ctx.api=async(path,request)=>{
    assert.equal(request.knownReport,"v1");
    return {progressOnly:true,reportTag:"v1",state:live.state,job:live.job,progress:{count:80000}};
  };
  await step();
  assert.equal(ctx.current.result,prior);
  assert.equal(ctx.current.progress.count,80000);
  assert.equal(draws,beforeDraws);
  ctx.api=read;
  let finish;
  ctx.api=()=>new Promise(resolve=>{finish=resolve;});
  const stale=step();
  ctx.api=async()=>({...live,job:"later",state:"done"});
  await ctx.reload();
  finish({...live,state:"running"});
  await stale;
  assert.equal(ctx.current.job,"later");
  assert.equal(draws,beforeDraws+1);
  assert.equal(pending.size,0);
  assert.deepEqual(errors,["offline"]);
});

test("進度輪詢只略過內容完全相同的忙碌報表",()=>{
  const {sameBusyReport}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const row={state:"running",job:"job",result:{people:[p]},limits:{duty:5},progress:{count:1}};
  const next=JSON.parse(JSON.stringify(row));
  next.progress.count++;
  assert.equal(sameBusyReport(row,next),true);
  for(const change of [{state:"failed"},{state:"done"},{state:"queued"},{job:"new"},{limits:{duty:3}},
    {result:null},{publicReasons:{1:"異動"}},{result:{people:[{...p,number:"3"}]}}])
    assert.equal(sameBusyReport(row,{...next,...change}),false);
  for(const state of ["done","cancelled","failed"])
    assert.equal(sameBusyReport({...row,state},{...next,state}),false);
});
test("有通報依據的訓練公假只顯示事由，不改動明細與工時檢核",()=>{
  const training={public:true,title:"TP訓",reference:"核准通報"};
  const x={top:["⊙","公4休1公4休2公13","⊙"],lower:["","公21",""],
    details:{2:[["公假","08–12","4",""],["公假","13–17","4",""],["公假","19–08","13",""]]},
    training:{2:training},notices:{2:[{state:"查無通報"}]}};
  const before=JSON.stringify(x),r=run(x);
  assert.deepEqual(r.leave,["12/02 公假 TP訓"]);
  assert.equal(notesText([r]),"甲\t12/02\t公假 TP訓");
  assert.equal(JSON.stringify(x),before);
  const missing=run({...x,training:{2:{...training,reference:""}}});
  assert.match(missing.events[0][1],/公假21小時\(08-12、13-17、19-08\)/);
  assert.deepEqual(r.calc,missing.calc);
  assert.ok(run({...x,notices:{2:[{state:"工時不符"}]}}).issues.includes("通報工時不符"));
});
test("連休公假在總表及複製備註只列假別與事由，保留原始時數",()=>{
  const x={top:["⊙","連公","⊙"],details:{2:[["連休(公假)","08–20","8",""]]},
    training:{2:{public:true,title:"TP訓"}}};
  const r=run(x);
  assert.deepEqual(r.leave,["12/02 連休公假 TP訓"]);
  assert.equal(notesText([r]),"甲\t12/02\t連休公假 TP訓");
  assert.equal(run({...x,notices:{2:[{source:"a",title:"通報"}]}}).events[0][1],"連休公假 TP訓");
  assert.equal(run({...x,publicReasons:{2:"宣導班"}}).events[0][1],"連休公假 宣導班");
  assert.deepEqual(x.details[2],[["連休(公假)","08–20","8",""]]);
});
test("連公事由同步到備註和通報，不改動時數或其他假別",()=>{
  const x={top:["連公","連公","公"],details:{2:[["公假","08-16","8",""]]}};
  const r=run({...x,publicReasons:{1:"救助複訓",2:"安全講習",3:"不套用"}});
  assert.deepEqual(r.evidence.map(e=>e.reason),["救助複訓","安全講習","公假"]);
  assert.match(r.leave[0],/救助複訓/);
  assert.match(r.leave[1],/安全講習/);
  assert.deepEqual(r.calc,run(x).calc);
});
test("輪休公假附通報保留輪休假別，同一訓練不與一般公假合併",()=>{
  const title="化學災害搶救基礎班訓練";
  const x={top:["○□4□4","公8","○□8"],details:{
    1:[["輪休","08–20","8",""],["輪休公假","08–12","4",title],["輪休公假","13–17","4",title]],
    2:[["公假","08–17","8",title]],3:[["輪休公假","08–17","8",title]]},
    notices:{1:[{source:"a",state:"符合"}]}};
  assert.equal(run(x).events[0][1],"輪休公假 "+title);
  assert.match(run(x).leave[0],/輪休公假8小時/);
  assert.match(run(x).events[2][1],/輪休公假8小時/);
  const course={title,public:true,reference:"通報甲",start:"2026-12-01",end:"2026-12-03"};
  const r=run({...x,training:{1:course,2:course,3:course}});
  assert.equal(notesText([r]),"甲\t12/01、03\t輪休公假 "+title+"\n\t12/02\t公假 "+title);
});
test("公假備註可逐段改字，原始待核、假別與工時不變",()=>{
  const note=(day,kind,why,text)=>({day,kind,why,text,ref:"ref"+day+kind+why,revision:1,custom:true});
  const x={top:["公8","連公","●"],details:{1:[["公假","08–12","4",""],["公假","13–17","4","事由"]],
    2:[["連休(公假)","08–20","8",null]],3:[["公假","08–20","8","健檢"]]}};
  const original=run(x),r=run({...x,publicNotes:{1:[note(1,"公假","事由","公假 訓練後補休"),note(1,"公假","","上午公假")],
    2:[note(2,"連休(公假)","","連休公假 訓練")],3:[note(3,"公假","健檢","健康檢查")]}});
  assert.equal(notesText([r]),"甲\t12/01\t上午公假\n\t12/01\t公假 訓練後補休\n\t12/02\t連休公假 訓練\n\t12/03\t健康檢查");
  assert.deepEqual(r.leave,original.leave);
  assert.deepEqual(r.issues,original.issues);
  assert.ok(r.issues.includes("公假待補"));
  assert.deepEqual(noteRows(r).map(row=>row[4][0].original),original.events.map(row=>row[1]));
  const fallback=run({top:["公","⊙","⊙"],publicNotes:{1:[note(1,"","","=1+2")]}});
  assert.equal(notesText([fallback]),"甲\t12/01\t'=1+2");
});
test("同一訓練只改一日會拆分，整組改字或還原後合併，原始證明分開",()=>{
  const ref={title:"受訓通知",source:"sheet",month:"115-12",tab:1,row:4,state:"符合"};
  const title="宣導班訓練",item=["輪休公假","08–20","8",title];
  for(const registered of [true,false]){
    const train={title,public:true,reference:"核准",start:"2026-12-01",end:"2026-12-03"};
    const check=(a,b)=>run({top:["○□8","⊙","○□8"],details:{1:[item],3:[item]},
      ...(registered?{training:{1:train,3:train}}:{notices:{1:[ref],3:[ref]}}),
      publicNotes:Object.fromEntries([1,3].map(day=>[day,[{day,kind:item[0],why:title,ref:"key"+day,
        revision:2,text:day===1?a:b,custom:!!(day===1?a:b)}]]))});
    const r=check("新文字","新文字");
    assert.equal(notesText([r]),"甲\t12/01、03\t新文字");
    const expected=registered?title:ref.title;
    assert.deepEqual(noteRows(r)[0][4].map(n=>[n.ref,n.original]),[["key1","輪休公假 "+expected],["key3","輪休公假 "+expected]]);
    assert.equal(notesText([check("","新文字")]),"甲\t12/01\t輪休公假 "+expected+"\n\t12/03\t新文字");
    assert.equal(notesText([check("","")]),"甲\t12/01、03\t輪休公假 "+expected);
  }
});
test("編輯備註按鈕逐列對應內勤連休及一般公假，保留各自的日期欄位",async()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},calls=[];
  const el=(tag,text)=>({tag,text,children:[],classList:{toggle(){}},
    append(...items){this.children.push(...items);},replaceChildren(...items){this.children=items;},
    get childElementCount(){return this.children.filter(v=>v.tag).length;},
    setAttribute(k,v){this[k]=v;},focus(){},showModal(){this.open=true;},close(){this.open=false;}});
  const ctx={el,$:id=>nodes[id]??=el(id),tab:"0",audits:[{p:{...p,manualMember:"abc"}}],noteRows,notesText,personLink:()=>el("a"),Option:function(){},
    document:{body:{dataset:{otRole:"operator"}}},current:{job:"job",stamp:7,state:"done"},
    month:()=>"115-12",reload:()=>{},api:async(path,payload)=>calls.push(payload)};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function editAnnotation("),src.indexOf("function personLink("))+
    src.slice(src.indexOf("function openManualNote("),src.indexOf("let reasonTarget")),ctx);
  const label={span:"12/01-12/07",text:"內勤連休",ref:"range",revision:1,start:"2026-12-01",end:"2026-12-07",
    original:["2026-12-01","2026-12-07"]};
  const group=[{p,events:[[1,label.text,label.span,label],[8,"公假","12/08",null,{ref:"day",date:"12/08",original:"公假"}]]}];
  const buttons=cell=>cell.tag==="button"?[cell]:(cell.children||[]).flatMap(buttons);
  const render=()=>{ctx.teamReport(group);return nodes.preview.children[1].children.map(buttons);};
  const rows=render();
  assert.equal(nodes.addManualNote.hidden,false);
  nodes.addManualNote.onclick();
  assert.equal(nodes.manualNoteDay.children.length,32);
  nodes.manualNoteMember.value="abc";nodes.manualNoteDay.value="30";nodes.manualNoteReason.value="  補充  ";
  await nodes.manualNoteForm.onsubmit({preventDefault(){}});
  assert.deepEqual({...calls.shift()},{action:"manualNote",month:"115-12",job:"job",stamp:7,member:"abc",day:30,text:"補充"});
  group[0].p={...ctx.audits[0].p,manualNotes:[{day:30,date:"12/30",text:"補充",ref:"row",revision:1}]};
  const manual=render()[2];
  assert.deepEqual(manual.map(b=>b.text),["修改","刪除"]);
  manual[0].onclick();
  assert.equal(nodes.manualNoteReason.value,"補充");
  assert.equal(nodes.manualNoteDay.value,"30");
  nodes.manualNoteReason.value="調整";
  await nodes.manualNoteForm.onsubmit({preventDefault(){}});
  assert.deepEqual({...calls.shift()},{action:"manualNoteEdit",month:"115-12",job:"job",stamp:7,
    ref:"row",revision:1,member:"abc",day:30,text:"調整"});
  manual[1].onclick();
  assert.equal(nodes.manualNoteSave.textContent,"確認刪除");
  assert.equal(nodes.manualNoteReason.disabled,true);
  nodes.manualNoteCancel.onclick();
  assert.equal(calls.length,0);
  manual[1].onclick();
  await nodes.manualNoteForm.onsubmit({preventDefault(){}});
  assert.deepEqual({...calls.shift()},{action:"manualNoteDelete",month:"115-12",job:"job",stamp:7,ref:"row",revision:1});
  ctx.document.body.dataset.otRole="viewer";
  assert.deepEqual(render()[2],[]);
  assert.equal(nodes.addManualNote.hidden,true);
  group[0].p=p;
  ctx.document.body.dataset.otRole="operator";render();
  assert.deepEqual(rows.map(row=>row.map(b=>b.text)),[["編輯備註"],["編輯備註"]]);
  rows[1][0].onclick();
  assert.equal(nodes.publicNoteFields.hidden,false);
  assert.equal(nodes.publicNoteRange.hidden,true);
  assert.equal(nodes.officeDates.hidden,true);
  nodes.annotationCancel.onclick();
  rows[0][0].onclick();
  assert.equal(nodes.publicNoteFields.hidden,true);
  assert.equal(nodes.officeDates.hidden,false);
  assert.equal(nodes.officeStart.value,label.start);
  nodes.officeEnd.value="2026-12-06";
  nodes.officeText.value="調整連休";
  await nodes.annotationSave.onclick();
  assert.deepEqual({...calls[0]},{action:"officeNote",month:"115-12",job:"job",stamp:7,ref:"range",revision:1,
    text:"調整連休",start:label.start,end:"2026-12-06"});
  ctx.document.body.dataset.otRole="viewer";
  assert.deepEqual(render(),[[],[]]);
});
test("公假編輯預設只改首日，可選整組還原，切月與重複送出受阻",async()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},calls=[],buttons=[];
  const ctx={$:id=>nodes[id]??={setAttribute(){},focus(){},showModal(){this.open=true;},close(){this.open=false;},
    replaceChildren(...options){this.options=options;}},el:()=>({setAttribute(){}}),Option:function(text,value){this.value=value;},
    document:{body:{dataset:{otRole:"viewer"}}},current:{job:"job",stamp:7,state:"done"},
    month:()=>"115-12",reload:()=>{},api:async(path,payload)=>{calls.push({path,payload});}};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function editAnnotation("),src.indexOf("function personLink(")),ctx);
  const edits=[1,3].map(day=>({ref:"r"+day,revision:2,day,date:"12/0"+day,custom:true,text:"自訂",original:"公假 訓練"}));
  const open=()=>ctx.editAnnotation({append(...items){buttons.push(items.at(-1));}},p,{span:"12/01、03",text:"自訂",edits});
  open();
  assert.equal(buttons.length,0);
  ctx.document.body.dataset.otRole="operator";
  open();
  buttons[0].onclick();
  assert.equal(nodes.publicNoteScope.value,"0");
  nodes.publicNoteText.value="公假 訓練後補休";
  nodes.annotationSave.onclick();
  nodes.annotationSave.onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,1);
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0])),{path:"month",payload:{
    action:"publicNote",month:"115-12",job:"job",stamp:7,text:"公假 訓練後補休",items:[{ref:"r1",revision:2,original:"公假 訓練"}]}});
  buttons[0].onclick();
  nodes.publicNoteScope.value="all";
  nodes.publicNoteScope.onchange();
  await nodes.annotationReset.onclick();
  assert.equal(calls.length,2);
  assert.equal(calls[1].payload.text,"");
  assert.deepEqual([...calls[1].payload.items].map(v=>v.ref),["r1","r3"]);
  buttons[0].onclick();
  ctx.month=()=>"116-01";
  await nodes.annotationSave.onclick();
  assert.equal(calls.length,2);
});
test("公假附通報只在備註省略時間，未附通報保留原明細",()=>{
  const x={top:["連公","公","公"],publicReasons:{1:"防火宣導進階班"},
    details:{2:[["公假","08–12","4","車禍救援進階班"],["公假","13–17","4","車禍救援進階班"]],
      3:[["公假","09–12","3","講習"]]},
    notices:{1:[{manual:true,source:"a",title:"原主旨"}],2:[{source:"b"}],3:[{state:"尚未查閱"}]}};
  const r=run(x);
  assert.equal(notesText([r]),"甲\t12/01\t公假 防火宣導進階班\n\t12/02\t公假 車禍救援進階班\n\t12/03\t公假3小時(09-12)   講習");
  assert.match(r.leave[1],/8小時\(08-12、13-17\)/);
  assert.equal(run({...x,publicReasons:{}}).events[0][1],"公假 原主旨");
});
test("跨消防日通報與勤務相符缺本人時段不待核，路程不重列公假",()=>{
  const ref={manual:true,source:"a",state:"差勤待核",leave:"07-18",hours:["09-12","13-16"]};
  const x={top:["休2休1","休1公3休1公3休2","○"],lower:["公1","公10",""],travel:{1:"provisional"},
    notices:{1:[{...ref,linkedDay:2,hours:[]}],2:[ref]},
    details:{1:[["休息","08–10","2",""],["休息","07–08","1",""]],2:[["公假","09–12","3","共識營"]]}};
  const r=auditRow({...p,...x},rule,12,3,{1:[8,9]});
  assert.equal(r.leave.length,1);
  assert.deepEqual(r.evidence.map(e=>e.ref.state),["差勤待核","差勤待核"]);
  assert.ok(!r.issues.includes("公假差勤待核"));
  assert.ok(!r.issues.includes("公假通報待確認"));
  assert.ok(!r.differences.length);
});
test("roster splits only the exact carried slots from the original plan",()=>{
  const {restText}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const rows=[[2,[29],"return"],[2,[31],"missed"]];
  assert.equal(restText([29,30,31],rows),"05-06(跨月)\n06-08");
  assert.equal(restText([16,17,18],[[2,[18],"return"]]),"16-18\n18-19(跨月)");
  assert.equal(restText([29,30,31]),"翌日 05-08");
  assert.equal(restText([29,30,31],[[2,[29],"away"]]),"翌日 05-08");
});
test("cross-month repayment stays out of official remarks",()=>{
  const item={...p,rest_changes:[[2,[29],"return","救護","2026-11-27","2026-12-03"]]};
  const check=time=>auditRow({...item,details:{2:[["休息",time,"2",""]]}},rule,12,3,{2:[29,30,31]});
  assert.deepEqual(check("06-08").events,[]);
  assert.equal(notesText([check("06-08")]),"甲\t\t無");
  assert.doesNotMatch(JSON.stringify(check("06-08").events),/跨月|救護/);
  assert.doesNotMatch(JSON.stringify(check("05-07").events),/11.27/);
});
test("26 番月底無後續勤務，原排相符即可結案，改班或資料衝突時重查",()=>{
  const top=Array(31).fill("○"),lower=Array(31).fill("");
  top[0]=top[1]="⊙";top[29]="休2";
  const loss=[30,[20],"missed","救護出勤","2026-12-30",""];
  const item={...p,number:"26",top,lower,plan:{30:2},rest_changes:[loss],rest_sheet:[[30,1,loss[3],0]],
    details:{30:[["休息","20–22","2",""]]}};
  const check=(overrides={},day=30,plan={30:[20,21]})=>auditRow({...item,...overrides},rule,12,day,plan);
  for(const row of [check(),check({},31),check({rest_changes:[[30,[20],"away",...loss.slice(3)]],rest_sheet:[]},31)]){
    assert.equal(row.state,"done");
    assert.equal(row.hours,2);
    assert.deepEqual(row.repayments,{});
    assert.deepEqual(row.events,[]);
    assert.deepEqual(row.errors,[]);
  }
  const rotation={top:[...top.slice(0,30),"○\n停2"],lower:[...lower.slice(0,30),"停2"],
    details:{...item.details,31:[["輪休","08–20","8",""],["停休","08–10","2","救護出勤"]]},stats:{31:[[2,2]]}};
  const settled=check(rotation,31);
  assert.deepEqual(settled.repayments,{});
  assert.equal(settled.stops.length,1);
  assert.equal(settled.stops[0].day,31);
  assert.equal(settled.stops[0].use,"超勤加班費2小時");
  assert.equal(settled.events.some(e=>e[0]===30),false);
  const multiple={top:[...top.slice(0,30),"⊙\n停1\n停2"],lower:[...lower.slice(0,30),"停1\n停2"],
    details:{...item.details,31:[["月輪休","08–20","8",""],["停休","08–09","1","救護出勤"],["停休","14–16","2","火警出勤"]]}};
  assert.deepEqual(check(multiple,31).repayments,{});
  assert.ok(check({...multiple,details:rotation.details},31).repayments[30]);
  assert.ok(check({...rotation,details:{...item.details,31:[["休息","08–10","2",""]]}},31).repayments[30]);
  assert.ok(check({...rotation,lower:[...lower.slice(0,30),"停1"]},31).repayments[30]);
  assert.ok(check(rotation,31,{30:[20,21],31:[14,15]}).repayments[30]);
  assert.ok(check({...rotation,top:[...top.slice(0,30),"休2停2"]},31).repayments[30]);
  assert.equal(loss[2],"missed");
  assert.equal(check({top:[...top.slice(0,30),"休2"]}).repayments[30].owed,1);
  assert.ok(check({top:[...top.slice(0,30),""]}).repayments[30]);
  assert.ok(check({},30,{30:[20,21],31:[14,15]}).repayments[30]);
  assert.ok(check({historyCodes:{31:""}}).repayments[30]);
  assert.ok(check({details:{30:[["休息","19–21","2",""]]}}).errors.length);
  assert.ok(check({warnings:["休息異動表未核實"]}).issues.length);
  assert.ok(check({warnings:["29日勤務登打錯誤：原有錯誤"]}).errors.length);
  assert.equal(check({rest_changes:[[30,[20],"away",loss[3],loss[4],"2027-01-04"]]}).state,"done");
  assert.ok(check({rest_changes:[[...loss.slice(0,5),"2026-12-31"]]}).issues.length);
});

test("異動表原日仍照原排且未指定補回日，僅提醒幹部，月底轉異常",()=>{
  const item={...p,rest_sheet:[[2,1,"救護出勤",0]],rest_changes:[[2,[10],"missed","救護出勤","2026-12-02",""]],
    details:{2:[["休息","10–12","2",""]]}};
  const check=(day,changes={})=>auditRow({...item,...changes},rule,12,day,{2:[10,11]});
  const r=check(2);
  assert.deepEqual(r.issues,["2 日待幹部補登｜應補回 1 小時、已補回 0 小時、尚欠 1 小時"]);
  assert.equal(r.state,"review");
  assert.equal(r.hours,2);
  assert.equal(r.moves.length,0);
  assert.equal(r.events.length,0);
  assert.match(check(3).errors.join(),/補回未完成/);
  assert.match(check(3,{rest_changes:[[2,[10],"away","救護出勤","2026-12-02",""]]}).errors.join(),/補回未完成/);
  assert.match(check(2,{details:{2:[["休息","11–13","2",""]]}}).errors.join(),/補回登打差異/);
  assert.match(check(2,{warnings:["休息異動表未核實"]}).issues.join(),/異動待核/);
});
test("智慧校正保留未休日單筆校正，已核實的補回日不重複補登",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function smartList("),src.indexOf("function revisionTools(")),ctx);
  const top=Array(31).fill("⊙");
  top[10]="休2";top[14]="休3";
  const pair=["救護測驗","2026-12-11","2026-12-15"];
  const item={...p,number:"12",top,lower:Array(31).fill(""),workdays:2,plan:{11:2,15:3},
    rest_sheet:[[11,1,pair[0],15]],rest_changes:[[11,[14],"missed",...pair],[15,[29],"paid",...pair]],
    details:{11:[["休息","14–16","2",""]],15:[["休息","05–08","3",""]]}};
  const check=(changes={},day=28)=>auditRow({...item,...changes},rule,12,day,{11:[14,15],15:[29,30,31]});
  const candidate={kind:"rest",category:"休息異動及補回",name:item.name,no:12,day:11};
  const review={choices:{a:"11 日 14–16 → 15–16"},smart:{a:candidate}};
  const audit=check(),rows=ctx.smartList(review,[audit]);
  assert.equal(rows[0].token,"a");
  assert.equal(rows[0].state,"可校正");
  assert.equal(rows.length,1);
  assert.match(rows[0].text,/15 日已補回 1 小時/);
  assert.equal(audit.repayments[11].owed,0);
  assert.equal(audit.repayments[11].label,"未休待校正");
  assert.notEqual(audit.state,"done");
  assert.equal(ctx.smartList({choices:{},smart:{}},[audit])[0].state,"待確認");
  const locked={...review,notes:[{name:item.name,day:11,reason:"人工註記"}]};
  const manual=ctx.smartList(locked,[audit])[0];
  assert.ok(!manual.token);
  assert.equal(manual.state,"需人工核對");
  for(const other of [{kind:"revision"},{category:"休息時間"},{partner:15}]){
    assert.ok(!ctx.smartList({...review,smart:{a:{...candidate,...other}}},[audit])[0].token);
  }
  assert.ok(!ctx.smartList(review,[check({rest_sheet:[]})])[0].token);
  const missing=check({top:top.with(14,"休2"),details:{...item.details,15:[["休息","06–08","2",""]]}});
  assert.equal(missing.repayments[11].owed,1);
  assert.ok(!ctx.smartList(review,[missing])[0].token);
  const both={choices:{a:"未休",b:"補回"},smart:{a:{...candidate,partner:15},b:{...candidate,day:15,partner:11}}};
  assert.deepEqual([...ctx.smartList(both,[missing])].map(v=>v.token),["a","b"]);
  assert.equal(check({},13).repayments[11].label,"待補回日");
  const fixed=check({top:top.with(10,"休1"),details:{...item.details,11:[["休息","15–16","1",""]]}});
  assert.equal(fixed.repayments[11].label,"已補回");
  assert.equal(ctx.smartList({choices:{},smart:{}},[fixed]).length,0);
});
test("分次補回只算已到期且勤務明細相符的時數，結清解除提醒",()=>{
  const plan={1:[10,11],2:[12,13,14],3:[12,13,14]};
  const item={...p,workdays:3,top:["休0","休3","休3"],gaps:{1:2},capacity:{2:1,3:1},
    rest_sheet:[[1,1,"救護",2],[1,1,"救護",3]],rest_changes:[2,3].flatMap(d=>[
      [1,[8+d],"missed","救護","2026-12-01","2026-12-0"+d],
      [d,[14],"paid","救護","2026-12-01","2026-12-0"+d]]),
    details:{2:[["休息","12-15","3",""]],3:[["休息","12-15","3",""]]}};
  const check=(through,changes={})=>auditRow({...item,...changes},{...rule,monthly:0},12,through,plan);
  assert.match(check(2).later.join(),/待補回日.*應補回 2 小時、已補回 1 小時、尚欠 1 小時/);
  assert.equal(check(3).state,"done");
  assert.equal(check(3).repayments[1].paid,2);
  const partial=check(3,{top:["休0","休3","休2"],details:{...item.details,3:[["休息","12-14","2",""]]},capacity:{2:1}});
  assert.match(partial.errors.join(),/補回未完成.*已補回 1 小時、尚欠 1 小時/);
  assert.equal(partial.issues.length,1);
  const wrong=check(3,{details:{...item.details,3:[["休息","13-16","3",""]]}});
  assert.match(wrong.errors.join(),/補回登打差異/);
  assert.equal(wrong.repayments[1].paid,1);
  const unrelated=check(3,{details:{...item.details,3:[]}});
  assert.match(unrelated.issues.join(),/異動待核/);
  assert.equal(unrelated.repayments[1],undefined);
});
test("個人查核只列一筆黃色待補登，保留原始時段，業務可篩選",()=>{
  const fs=require("node:fs"),vm=require("node:vm");
  const read=name=>fs.readFileSync(require.resolve("../WinPython_公務電腦使用包/static/"+name+".js"),"utf8");
  const item={...p,rest_sheet:[[2,1,"救護出勤",0]],rest_changes:[[2,[10],"missed","救護出勤","2026-12-02",""]],
    details:{2:[["休息","10–12","2",""]]}};
  const plan={2:[10,11]},audit=auditRow(item,rule,12,2,plan);
  const nodes={},el=(tag,text)=>({textContent:text,cells:[],append(...v){this.cells.push(...v);},
    replaceChildren(...v){this.cells=v;}});
  const ctx={el,$:id=>nodes[id]??=el(),person:()=>item,personPlan:()=>plan,month:()=>"115-12",
    selected:0,through:2,audits:[audit],current:{},data:()=>({redDays:[]}),restCache:{},showLeaveError(){},loadRest(){}};
  const src=read("overtime");
  vm.runInNewContext(read("overtime_sheet")+"\n"+src.slice(src.indexOf("const states="),src.indexOf("const abnormal="))+
    src.slice(src.indexOf("function holidayDays("),src.indexOf("function excelDayStatus("))+
    src.slice(src.indexOf("function render(){"),src.indexOf("async function copyNotes("))+"\nrender();this.match=business.repayment[1](audits[0]);",ctx);
  const day=nodes.days.cells[1];
  assert.ok(ctx.match);
  assert.equal(day.className,"warn");
  assert.equal(day.cells[5].textContent,audit.issues[0]);
  assert.match(day.cells[4].textContent,/10-12/);
});
test("跨月待補保留查核資訊，正式備註和複製排除跨月及過期遞補",()=>{
  const item={...p,top:["休2","休4","⊙"],rest_changes:[[1,[12],"away","火警","2026-12-01",""]],
    moves:[[1,2,1,"火警"]],details:{1:[["休息","12-14","2",""]]}};
  const row=auditRow(item,rule,12,3,{1:[12,13]});
  assert.equal(row.events.length,0);
  assert.equal(notesText([row]),"甲\t\t無");
  assert.equal(row.p.rest_changes[0][3],"火警");
  assert.equal(row.repayments[1].label,"補回未完成");
});
test("calendar cause and repayment across midnight use verified slots",()=>{
  const item={...p,top:["休0","休4","⊙"],rest_changes:[
    [1,[30,31],"missed","火警出勤","2026-12-02","2026-12-03"],
    [2,[28,29],"paid","火警出勤","2026-12-02","2026-12-03"]],
    details:{2:[["休息","04-08","4",""]]}};
  const check=hours=>auditRow(item,rule,12,3,{1:hours,2:[28,29,30,31]});
  assert.match(JSON.stringify(check([30,31]).events),/12.02.*火警出勤.*補於12.03/);
  assert.equal(check([16,17]).events.length,0);
  assert.match(check([16,17]).issues.join(),/異動待核/);
});
test("sheet repayment closes daily gap independently of monthly extra and preserves manual choices",()=>{
  const {suggestedMoves,moveError}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const plan={1:[30,31],2:[24,25,26,27]},moves=[[1,2,2,"火警"]];
  const member={...p,workdays:2,top:["休0","休4","⊙"],gaps:{1:2},capacity:{2:2},
    rest_sheet:[[1,2,"火警",2]],rest_changes:[[1,[30,31],"missed","火警","2026-12-01","2026-12-02"],
      [2,[26,27],"paid","火警","2026-12-01","2026-12-02"]],
    details:{1:[["休息","06-06","0",""]],2:[["休息","00-04","4",""]]}};
  const check=(changes={},through=2)=>auditRow({...member,...changes},{...rule,extra:2},12,through,plan);
  assert.equal(check().gap,0);
  assert.equal(check().shortage,2);
  assert.equal(check().remaining[1],0);
  assert.deepEqual(check().moves,moves);
  assert.deepEqual(check({moves}).moves,moves);
  assert.equal(check({moves}).events.length,1);
  assert.equal(check({},1).gap,2);
  assert.ok(check({},1).later.includes("已排補回 2h"));
  assert.equal(check({},1).scheduledReturns.has(1),true);
  assert.equal(check({details:{...member.details,2:[["休息","01-05","4",""]]}},1).scheduledReturns.has(1),false);
  assert.equal(check({},1).remaining[1],2);
  assert.equal(check({},1).unscheduled[1],0);
  assert.equal(check({moves:[[1,2,1,"火警"]]},1).unscheduled[1],1);
  assert.equal(check({details:{2:[["休息","01-05","4",""]]}},1).unscheduled[1],2);
  assert.equal(check({details:{2:[["休息","01-05","4",""]]}},2).unscheduled[1],2);
  assert.equal(check().unscheduled[1],0);
  assert.equal(require("../WinPython_公務電腦使用包/static/overtime_sheet.js").delayText(12,1,"火警",2,1),"12/01休息時間因火警延誤，預計補於12/02");
  assert.match(notesText([check({},1)]),/預計補於12\/02/);
  assert.equal(check({details:{2:[["休息","01-05","4",""]]}}).gap,2);
  assert.deepEqual(suggestedMoves(member,2,plan),moves);
  assert.equal(moveError(member,moves,2,plan),"");
  assert.ok(moveError({...member,rest_changes:[]},moves,2,plan));
  plan[1]=[13,30,31];
  member.rest_changes.push([1,[13],"return","換車","2026-11-28","2026-12-01"]);
  assert.equal(check({},1).unscheduled[1],0);
  assert.equal(check().gap,0);
  assert.equal(check().events.length,1);
  assert.doesNotMatch(notesText([check()]),/換車|跨月/);
});
test("only latest verified correction affects status and never official notes",()=>{
  const h={before:[8,9],after:[30,31],current:[8,9],at:"12/01 09:00"};
  const check=rows=>run({corrections:{2:rows}});
  assert.equal(check([h]).state,"error");
  assert.match(check([h]).issues.join(),/2 日校正後再次異動/);
  assert.deepEqual(check([h]).events,[]);
  assert.equal(check([{...h,current:[30,31]},h]).state,"done");
  assert.notEqual(check([{...h,current:null}]).state,"error");
  assert.equal(check([{...h,after:"none",current:[]}]).state,"error");
});
test("one stop per period across duty, approval and statistics",()=>{
  const base={top:["○停2","休2","⊙"],lower:["停2","",""],details:{1:[["停休","08–10","2","火警出勤"]]}};
  const stats={1:[[2,2]]}, approvals={1:[[2,"超勤加班費","08:00–10:00","火警出勤"]]};
  const checks=x=>stopChecks({...p,...base,...x},1,run({...base,...x}).stops,3);
  const one=["停休 08–10｜火警出勤｜超勤加班費 2 小時"];
  for(const x of [{stats,approvals},{stats},{approvals}])assert.deepEqual(checks(x),one);
  assert.match(checks({stats:{1:[[2,0]]}})[0],/補休 2 小時/);
  assert.match(checks({approvals,stats:{1:[[2,0]]}})[0],/統計報支 0 小時/);
  assert.match(checks({approvals,details:{1:[["停休","09–11","2","火警出勤"]]}})[0],/基準表時段 09–11/);
  assert.match(checks({pending:[1]})[0],/待核/);
  assert.equal(checks({approvals:{1:[...approvals[1],[1,"補休","13:00–14:00","救護出勤"]]}}).length,2);
});
test("combined leave labels stay with their own approved intervals",()=>{
  const show=(raw,t)=>attendanceText({...p,lower:[raw],hourly_leave:{1:t}},1);
  assert.equal(show("補9\n補3",["08-17","17-20"]),"補9 (08-17)\n補3 (17-20)");
  assert.equal(show("請5\n補3",["12-17","17-20"]),"請5 (12-17)\n補3 (17-20)");
  assert.equal(show("補8",["12-17","17-20"]),"補8 (12-17、17-20)");
  assert.match(show("補9\n補3",["08-17"]),/待核/);
});
test("notes keep people without events in filtered order and preserve the date column",()=>{
  const empty=run(),other=run({name:"乙",top:["○停2","休2","⊙"],lower:["停2","",""]});
  assert.equal(notesText([]),"");
  assert.equal(notesText([empty]),"甲\t\t無");
  assert.equal(notesText([empty,other]),"甲\t\t無\n\n"+notesText([other]));
  assert.deepEqual(empty.events,[]);
});
test("hide only the routine approval reuse notice, preserving actionable warnings",()=>{
  const {visibleWarning}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const reuse="沿用上次本人單，必要時重新補查";
  const alerts=["本人補查失敗","個人明細未完整讀取","統計與本人用途不符","原始資料變更，請重核遞補與本人單","沿用上次本人單，但資料不一致"];
  assert.deepEqual([reuse,...alerts].filter(visibleWarning),alerts);
  assert.equal(run({warnings:[reuse]}).state,"done");
  assert.equal(run({warnings:[reuse,alerts[1]]}).state,"review");
});
test("overtime keeps the desktop layout on narrow screens without limiting zoom",()=>{
  const read=file=>require("node:fs").readFileSync(require("node:path").join(__dirname,"../WinPython_公務電腦使用包",file),"utf8");
  const viewport=read("templates/overtime.html").match(/<meta name="viewport" content="([^"]+)"/)[1];
  const css=read("static/overtime.css");
  assert.match(viewport,/\bwidth=1440\b/);
  assert.doesNotMatch(viewport,/initial-scale|maximum-scale|user-scalable=no/);
  assert.match(css,/@media screen\s*\{\s*body\s*\{\s*min-width:\s*1440px/);
  const preview=css.match(/\.dutyScroll\s*\{([^}]*)\}/g).join("");
  assert.doesNotMatch(preview,/(?:^|[;{])\s*(?:(?:max-)?height\s*:|overflow(?:-y)?\s*:\s*(?:auto|scroll|hidden))/);
  // The login screen has its own compact layout. The workspace stays desktop-sized.
  assert.doesNotMatch(css.replace(/@media screen and \(max-width:620px\)\{(?:\s*body:has\(#workspace\[hidden\]\)[^{]+\{[^}]*\})+\s*\}/g,""),/@media[^{]*max-width/);
});
test("only a matching overtime surplus suggests converting the public days before office comp leave",()=>{
  const office={pending:{},errors:{},publicRuns:[{days:[1,2,3,4,5],compDays:[8]}]};
  const sample={office,top:[...Array(5).fill("休1公3休1公5休14"),"連○","連○","連補"],
    lower:[...Array(5).fill("公11"),"","","補8"],workdays:5,rest_total:80,
    basic_hours:32,duty_hours:40,overtime_hours:20};
  const check=(change={})=>run({...sample,...change},8).issues.some(s=>s.includes("建議改為連公"));
  assert.ok(check());
  assert.ok(!check({overtime_hours:16}));
  assert.ok(!check({duty_hours:41}));
  assert.ok(!check({office:{...office,publicRuns:[{days:[1,2,3,4,5],compDays:[]}]}}));
  assert.ok(!check({office:{...office,publicRuns:[]}}));
});
test("office leave adds one range to notes and surfaces errors or uncertain hours",()=>{
  const office={notes:[[1,"12/01-12/07","達內勤連續休假"]],errors:{},pending:{}};
  assert.match(notesText([run({office})]),/12\/01-12\/07\t達內勤連續休假/);
  assert.equal(run({office:{...office,errors:{2:"內勤連休不可夾月輪休"}}}).state,"error");
  assert.equal(run({office:{...office,pending:{2:"內勤連休小時假待查"}}}).state,"review");
});
test("overtime portal and page use the same name",()=>{
  const read=file=>require("node:fs").readFileSync(require("node:path").join(__dirname,"../WinPython_公務電腦使用包/templates",file),"utf8");
  assert.match(read("nas_home.html"),/id="overtime-title">超勤管理</);
  const page=read("overtime.html");
  assert.match(page,/<title>超勤管理 · SinpoSmart<\/title>/);
  assert.equal(page.match(/<h1>超勤管理<\/h1>/g)?.length,2);
  assert.doesNotMatch(page,/超勤業務/);
});
test("personal attendance keeps duty heading and identifies the Excel source",()=>{
  const page=require("node:fs").readFileSync(require("node:path").join(__dirname,"../WinPython_公務電腦使用包/templates/overtime.html"),"utf8");
  assert.match(page,/<th>日期<\/th><th>勤務基準表<\/th><th>差勤系統<\/th>/);
  assert.match(page,/Excel 輪休基準表/);
});
test("已核實的路程假不重複列為差勤待確認，保留原始資料及同日其他警示",()=>{
  const warning="2日差勤待確認：差勤為分段或未確認紀錄";
  for(const [top,lower,period,travel,state] of [
    ["休2","公1","翌日 07-08","auto","符合"],
    ["休14","公14","18-翌日 08","auto","路程待確認"],
    ["○","公2","翌日 06-08","confirmed","路程待確認"]
  ]){
    const x={top:["⊙",top,"⊙"],lower:["",lower,""],public_leave:{2:[period]},travel:{2:travel},
      notices:{2:[{source:"notice",state}]},warnings:[warning]};
    const result=run(x);
    assert.equal(result.leaveInfo.has(2),false);
    assert.deepEqual(result.warnings,[]);
    assert.deepEqual(x.warnings,[warning]);
    assert.ok(!result.issues.includes("2 日差勤待確認"));
    const other="2日班表來源差異：Excel 上班，GSheet 輪休";
    const combined=run({...x,warnings:[warning,other]});
    assert.deepEqual(combined.warnings,[other]);
    assert.ok(combined.sourceDays.has(2));
    for(const change of [{travel:{2:"manual"}},{travel:{2:"provisional"}},{travel:{2:"mismatch"}},
        {public_leave:{}},{notices:{}},{notices:{2:[{source:"notice",state:"工時不符"}]}}]){
      assert.ok(run({...x,...change}).leaveInfo.has(2));
    }
  }
});

test("連公須有唯一相符通報且核准區間涵蓋工時，缺件、時數矛盾與其他假別仍待核",()=>{
  const warning="2日差勤待確認：差勤為分段或未確認紀錄";
  const ref={state:"符合",source:"notice",hours:["09-12","13-18"]};
  const x={top:["⊙","連公","⊙"],lower:["","公11",""],notices:{2:[ref]},public_leave:{2:["08-19"]},
    details:{2:[["連休(公假)","08–20","8",""]]},warnings:[warning]};
  const ok=run(x);
  assert.equal(ok.leaveInfo.size,0);
  assert.deepEqual(ok.warnings,[]);
  assert.ok(!ok.issues.includes("2 日差勤待確認"));
  for(const change of [{notices:{}},{notices:{2:[ref,ref]}},{notices:{2:[{...ref,state:"工時不符"}]}},
      {notices:{2:[{...ref,state:"差勤待核"}]}},{notices:{2:[{...ref,source:""}]}},
      {public_leave:{2:["08-17"]}},{public_leave:{2:["08-12","11-18"]}},
      {lower:["","公10",""]},{lower:["","補11",""]},{top:["⊙","休2","⊙"]},
      {warnings:["2日差勤待確認：原排公假，未見整日差勤紀錄"]}]){
    const pending=run({...x,...change});
    assert.ok(pending.leaveInfo.has(2),JSON.stringify(change));
    assert.ok(pending.issues.includes("2 日差勤待確認"));
  }
  assert.ok(run({...x,warnings:["2日勤務登打錯誤：差勤為公假，勤務為補休"]}).leaveErrors.has(2));
});

test("差勤整日假別分開顯示符合、錯誤及未確認",()=>{
  const ok=run({warnings:["1日臨時請假：Excel 上班，差勤與勤務均為補休"]});
  assert.equal(ok.state,"done");
  assert.equal(ok.leaveInfo.get(1).title,"臨時請假");
  const err=run({warnings:["1日勤務登打錯誤：差勤為補休，勤務為上班"]});
  assert.equal(err.state,"error");
  assert.match(err.leaveErrors.get(1),/差勤為補休/);
  const pending=run({warnings:["1日差勤待確認：原排補休，未見整日差勤紀錄"]});
  assert.equal(pending.state,"review");
  assert.equal(pending.leaveInfo.get(1).title,"差勤待確認");
});
test("已核對的整日假別登打錯誤逐日顯示，不因尚未到勤務日而降級",()=>{
  const top=Array(31).fill("休2");
  top[25]="○";
  const lower=Array(31).fill("");
  const original="歷史紀錄區與勤務系統整日假別不同：26、27 日";
  const old=run({top,lower,warnings:[original]},21);
  assert.equal(old.state,"review");
  assert.equal(old.leaveErrors.size,0);
  const warning=original.replace("歷史紀錄區","Excel輪休基準表")+"（班表：上班、輪休）";
  const note="26日班表來源差異：Excel 上班，GSheet 輪休";
  const only=run({top,lower,warnings:[note]},21);
  assert.equal(only.state,"review");
  assert.equal(only.leaveErrors.size,0);
  assert.equal(only.sourceDays.get(26),"Excel 上班，GSheet 輪休");
  const current=run({top,lower,warnings:[warning,note]},21);
  assert.equal(current.state,"error");
  assert.ok(current.issues.includes("26 日班表為上班，勤務系統為輪休"));
  assert.ok(current.issues.includes("27 日班表為輪休，勤務系統為上班（休2）"));
  assert.ok(!current.issues.includes("來源待核"));
  assert.equal(current.rotationDays.size,0);
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={el:(tag,text)=>({tag,text})};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function showLeaveError"),src.indexOf("function render()")),ctx);
  const cell={children:["既有通報"],prepend(...items){this.children.unshift(...items);}};
  ctx.showLeaveError(cell,current.leaveErrors.get(26));
  assert.equal(cell.children[0].className,"badge error");
  assert.equal(cell.children[1].text,"班表為上班，勤務系統為輪休");
  assert.equal(cell.children[2],"既有通報");
  ctx.showLeaveError(cell,current.sourceDays.get(26),true);
  assert.equal(cell.children[0].className,"badge review");
  assert.equal(cell.children[0].text,"班表來源差異");
  assert.equal(current.leaveErrors.size,2);
  assert.equal(top[25],"○");
  for(const warning of ["歷史紀錄區姓名或假別無法核對",original,original.replace("26、27","1、1")]){
    assert.equal(run({warnings:[warning]}).state,"review");
  }
});
test("complete, incomplete evidence and rotation error take precedence",()=>{
  assert.equal(run().state,"done");
  assert.equal(run({workdays:null}).state,"review");
  assert.equal(run({reports:["","","統計與本人用途不符"]}).state,"error");
  assert.deepEqual(run({notes:{2:"原排4，實登2"}}).differences,["2 日 原排4，實登2"]);
  const r=run({top:["○休0停2","休2","⊙"],gaps:{1:2},pending:[1]});
  assert.equal(r.state,"error");assert.equal(r.gap,0);
  assert.equal(run({top:["⊙休4","休2","⊙"]}).hours,2);
});
test("approved public leave timing is informational, other source warnings remain actionable",()=>{
  const info="公假核准區間 12/14 08:00～12/18 19:00（依差勤每日時數核對分段）";
  assert.equal(run({warnings:[info]}).state,"done");
  assert.equal(run({warnings:[info],notes:{3:"無 Excel 原排"}},2).state,"future");
  assert.deepEqual(run({warnings:[info,"公假時段待核"]}).issues,[]);
});
test("travel is exempt only with verified evidence, shortage stays visible",()=>{
  const x={top:["⊙","休14","⊙"],lower:["","公14",""],public_leave:{2:["18-翌日 08"]},
    notices:{2:[{state:"路程待確認"}]},notes:{2:"原排2，實登14"}};
  assert.equal(run(x).state,"review");
  const passed=run({...x,travel:{2:"auto"}});
  assert.equal(passed.state,"done");
  assert.deepEqual(passed.leave,[]);
  assert.deepEqual(run({...x,travel:{2:"confirmed"}}).leave,[]);
  assert.deepEqual(passed.events,[]);
  assert.equal(run(x).leave.length,1);
  assert.equal(run({...x,travel:{2:"mismatch"}}).state,"error");
  assert.equal(run({workdays:2},2).shortage,2);
});
test("翌日06–08已含07–08路程，只算兩小時且保留整段休息",()=>{
  const {restComparison}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const item={...p,lower:["","公1",""],travel:{2:"auto"},public_leave:{2:["翌日 07-08"]},
    details:{2:[["休息","06–08","2",""]]},notices:{2:[{state:"符合",linkedDay:3,source:"a"}]}};
  const r=auditRow(item,rule,12,3,{2:[30,31]});
  assert.equal(r.hours,2);
  assert.equal(r.leave.length,0);
  assert.deepEqual(r.differences,[]);
  assert.equal(restComparison(item,2,{2:[30,31]}).included,true);
  assert.equal(restComparison(item,2,{2:[8,9]}).different,true);
});
test("verified travel keeps the separate ordinary rest under review until the roster matches",()=>{
  const item={...p,top:["⊙","休2休1","⊙"],lower:["","公1",""],travel:{2:"auto"},
    public_leave:{2:["翌日 07-08"]},details:{2:[["休息","08–10","2",""],["休息","07–08","1",""]]}};
  const check=(slots,through=3)=>auditRow(item,rule,12,through,{2:slots});
  assert.equal(check([28,29]).state,"review");
  assert.match(check([28,29]).issues.join("、"),/班表待核對/);
  assert.equal(check([28,29],1).state,"future");
  assert.equal(check([8,9]).state,"done");
  assert.equal(check([8,9,31]).state,"done");
  assert.equal(check([8,9]).hours,3);
});
test("external unit month hides only missing attendance, preserving contradictory evidence",()=>{
  const missing="1日差勤待確認：原排請假，未見整日差勤紀錄";
  const check=(extra={})=>auditRow({...p,details:{2:[["休息","08–10","2",""]]},unitMonth:true,warnings:[missing,"未連結差勤帳號，已略過本人補查"],...extra},rule,12,3,{2:[8,9]});
  assert.equal(check().state,"done");
  assert.equal(check({unitMonth:false}).state,"review");
  assert.equal(check({lower:["補","",""]}).state,"review");
  assert.equal(check({warnings:["1日差勤待確認：差勤為分段或未確認紀錄"]}).state,"review");
  assert.equal(check({warnings:["1日班表來源差異：Excel 請假，GSheet 輪休"]}).state,"review");
  assert.equal(check({warnings:["1日勤務登打錯誤：假別錯誤"]}).state,"error");
  assert.equal(check({warnings:["休息異動表未核實"]}).state,"review");
});
test("training-only public rests do not require ordinary Excel slots",()=>{
  const member={...p,plan:{},top:["公4休1公4休2公13","○","⊙"],workdays:1};
  const missing=(plan,person=member)=>auditRow(person,rule,12,3,plan).issues.includes("缺 Excel 原排");
  assert.equal(missing({1:"公假"}),false);
  assert.equal(missing({}),true);
  assert.equal(missing({1:"公假"},{...member,top:["公4休1公4休2公13","休2","⊙"],workdays:2}),true);
});
test("different rest slots prevent completion even with equal duration",()=>{
  const person={...p,details:{2:[["休息","08–10","2",""]]}};
  const check=(through,plan,extra={})=>auditRow({...person,...extra},rule,12,through,{2:plan});
  assert.equal(check(3,[8,9]).state,"done");
  assert.equal(check(3,[30,31]).state,"review");
  assert.equal(check(1,[30,31]).state,"future");
  assert.equal(check(3,"公假").state,"done");
  assert.equal(check(3,[30,31],{travel:{2:"auto"},public_leave:{2:["18-翌日 08"]}}).state,"done");
  assert.equal(check(3,[30,31],{details:{}}).state,"review");
  assert.equal(check(3,[30,31],{details:{2:[["休息","06–08","2",""]]}}).state,"done");
});
test("future dates are not overdue, due gaps still matter",()=>{
  const x={top:["⊙","休2","⊙停1"],pending:[3],warnings:["本人補查未見核准列 3 日"]};
  assert.equal(run(x,2).state,"future");
  assert.equal(run(x,3).state,"review");
  assert.equal(run({top:["⊙","休0","⊙"],gaps:{2:2}},2).gap,2);
  assert.deepEqual(run({},0).later,["待勤務日確認"]);
  assert.deepEqual(run({gaps:{2:2}},1).later,["休息時數"]);
  assert.equal(run({top:["○","休2","⊙"]},2).state,"future");
  assert.equal(run({top:["○","休2","⊙"]}).state,"review");
});
test("停休備註逐案依實際登打統一出勤用語，其他事由照錄",()=>{
  const details={1:[["停休","08–09","1","緊急救 護（車禍）"],["停休","10–11","1","支援火 警返隊"]],
    3:[["停休","08–09","1","救護技術員複訓"]]};
  const approvals={1:[[1,"補休","10–11","支援"],[1,"補休","08–09","出勤"]],
    3:[[1,"補休","08–09","其他勤務"]]};
  for(const approved of [approvals,{}]){
    const r=run({top:["⊙停2","休2","⊙停1"],details,approvals:approved});
    assert.deepEqual(r.stops.map(s=>s.reason).sort(),["救護出勤","火警出勤","救護技術員複訓"].sort());
    const copy=notesText([r]);
    for(const s of r.stops)assert.ok(copy.includes(s.reason));
    assert.doesNotMatch(copy,/車禍|支援火/);
  }
});
test("two stops, approved uses and public leave only",()=>{
  const r=run({top:["⊙停1","休2","⊙停1"],details:{2:[["婚假","08–10","2","婚假"],["公假","10–12","2","受訓"]]},
    approvals:{1:[[1,"補休","08–09","火警"]],3:[[1,"超勤加班費","08–09","緊急救護"]]}});
  assert.deepEqual(r.stops.map(s=>s.reason),["火警出勤","救護出勤"]);
  assert.deepEqual(r.stops.map(s=>s.use),["補休1小時","超勤加班費1小時"]);
  assert.equal(r.state,"review");
  assert.ok(r.issues.includes("公假通報待確認"));
  assert.match(notesText([r]),/受訓/);assert.doesNotMatch(notesText([r]),/婚假/);
  assert.equal(run({details:{1:[["公假","08–10","2",""]]}}).state,"review");
});
test("moved rest and no spreadsheet formula injection",()=>{
  const r=run({moves:[[1,2,2,"火警"]],name:"=test"});
  assert.match(notesText([r]),/補於12\/02/);assert.ok(notesText([r]).startsWith("'="));
});
test("統計吻合時總表與備註直接採認報支和補休，異常仍待核",()=>{
  const day={top:["⊙停2","休2","⊙"],lower:["停2","",""]};
  for(const [paid,use] of [[2,"超勤加班費"],[0,"補休"]]){
    const stats={1:[[2,paid]]};
    const one=run({...day,stats});
    assert.equal(one.stops[0].use,use+"2小時");
    const two=run({...day,stats,details:{1:[["停休","08–09","1","火警"],["停休","10–11","1","救護"]]}});
    assert.deepEqual(two.stops.map(s=>s.use),[use+"1小時",use+"1小時"]);
    assert.doesNotMatch(notesText([one,two]),/暫列|用途待核/);
  }
  for(const rows of [[],[[3,0]],[[2,1]],[[2,2],[2,2]]]){
    assert.equal(run({...day,stats:{1:rows}}).stops[0].use,"用途待核");
  }
  assert.equal(run({...day,stats:{1:[[2,2]]},pending:[1]}).stops[0].use,"用途待核");
});

test("缺統計時依工時推算唯一用途，標明來源且不寫入複製的備註",()=>{
  const day={top:["⊙停2","休2","⊙"],lower:["停2","",""],basic_hours:16,duty_hours:24,
    details:{1:[["停休","08–09","1","火警"],["停休","10–11","1","救護"]]}};
  for(const [comp,use] of [[2,"補休"],[0,"超勤加班費"]]){
    const r=run({...day,overtime_hours:8-comp,stopEstimate:{comp,paid:2-comp,days:{1:use}}});
    assert.deepEqual(r.stops.map(s=>s.use),[use+"1小時",use+"1小時"]);
    assert.equal(r.pending,false);
    assert.equal(r.calc.overtime,8-comp);
    assert.match(r.calc.lines.join(" "),/工時推算/);
    assert.ok(stopChecks(r.p,1,r.stops,3).every(s=>s.includes(use+" 1 小時（工時推算）")));
    assert.ok(notesText([r]).includes("("+use+"1小時)"));
    assert.doesNotMatch(notesText([r]),/工時推算|待核/);
  }
  const guess={...day,stopEstimate:{comp:2,paid:0,days:{1:"補休"}}};
  for(const evidence of [{stats:{1:[[2,2]]}},{approvals:{1:[[2,"超勤加班費","08–10","火警"]]}},
      {stopChoices:{1:{fallback:true,use:"超勤加班費"}}}]){
    const r=run({...guess,...evidence});
    assert.match(r.stops[0].use,/超勤加班費/);
    assert.equal(r.calc.overtime,8);
    assert.doesNotMatch(stopChecks(r.p,1,r.stops,3).join(" "),/工時推算/);
  }
  for(const conflict of [{pending:[1]},{stats:{1:[[2,1]]}}]){
    const r=run({...guess,...conflict});
    assert.equal(r.stops[0].use,"用途待核");
    assert.equal(r.calc.overtime,null);
  }
});

test("停休來源逐案標示，不進入正式複製文字，正式統計與核准單不符保留衝突",()=>{
  const day={top:["○停1停2","休2","○"],lower:["停1停2","",""],basic_hours:16,duty_hours:25,
    details:{1:[["停休","08–09","1","火警"],["停休","14–16","2","救護"]]},stats:{1:[[1,1]]}};
  const a={source:"停休統計表",span:"08–09",hours:1,use:"超勤加班費"};
  const b={source:"工時推算",span:"14–16",hours:2,use:"補休"};
  const r=run({...day,stopSources:{1:[a,b]}});
  assert.deepEqual(r.stops.map(s=>s.source),["停休統計表","工時推算"]);
  assert.deepEqual(noteRows(r).filter(v=>v[1].startsWith("停休")).map(v=>v[7]),["停休統計表","工時推算"]);
  assert.doesNotMatch(notesText([r]),/停休統計表|工時推算/);
  assert.match(stopChecks(r.p,1,r.stops,3)[0],/停休統計表/);
  const changed=run({...day,pending:[1],stopSources:{1:[a,{...b,source:"資料不符",use:"用途待核"}]}});
  assert.deepEqual(changed.stops.map(s=>s.use),["超勤加班費1小時","用途待核"]);
});

test("同日部分統計分別標示已知和工時推算，缺解不取消已確認用途",()=>{
  const day={top:["○停1停2","休2","○"],lower:["停1停2","",""],basic_hours:16,duty_hours:25,
    details:{1:[["停休","08–09","1","火警"],["停休","14–16","2","救護"]]},stats:{1:[[1,1]]}};
  const r=run({...day,overtime_hours:7,caseUses:{1:["超勤加班費","補休"]},
    stopEstimate:{comp:2,paid:1,days:{},cases:{1:["","補休"]}}});
  assert.deepEqual(r.stops.map(s=>s.use),["超勤加班費1小時","補休2小時"]);
  assert.equal(r.calc.overtime,7);
  const checks=stopChecks(r.p,1,r.stops,3);
  assert.doesNotMatch(checks[0],/推算/);
  assert.match(checks[1],/補休 2 小時（工時推算）/);
  assert.deepEqual(noteRows(r).filter(row=>row[1].startsWith("停休")).map(row=>!!row[5]),[false,true]);
  assert.doesNotMatch(notesText([r]),/工時推算/);
  const single=run({...day,top:["○停1","休2","○"],lower:["停1","",""],details:{1:[day.details[1][0]]},
    stats:{},stopEstimate:{comp:1,paid:0,days:{1:"補休"}}});
  assert.equal(noteRows(single).find(row=>row[1].startsWith("停休"))[5],true);
  assert.match(stopChecks(single.p,1,single.stops,3)[0],/補休 1 小時（工時推算）/);
  const partial=run({...day,pending:[1],caseUses:{1:["超勤加班費",""]}});
  assert.deepEqual(partial.stops.map(s=>s.use),["超勤加班費1小時","用途待核"]);
  assert.equal(partial.calc.overtime,null);
});

test("分列核定取代補休推算，原超勤少兩小時仍保留正式用途並提醒",()=>{
  const day={top:["○停1停2","休2","○"],lower:["停1停2","",""],basic_hours:16,duty_hours:25,
    details:{1:[["停休","08–09","1","火警"],["停休","14–16","2","救護"]]},stats:{1:[[2,2],[1,1]]},
    caseUses:{1:["超勤加班費","超勤加班費"]}};
  const result=run({...day,overtime_hours:7});
  assert.equal(result.calc.overtime,9);
  assert.deepEqual(result.stops.map(s=>s.use),["超勤加班費1小時","超勤加班費2小時"]);
  assert.doesNotMatch(stopChecks(result.p,1,result.stops,3).join(""),/推算|待核/);
  assert.match(result.calc.differences.join(""),/超勤少2小時，試算9/);
  assert.match(result.calc.lines.join(""),/1 日停休依正式統計計算，超勤相差 2 小時/);
  assert.doesNotMatch(result.calc.lines.join(""),/1日停休用途/);
  assert.equal(run({...day,overtime_hours:9}).calc.differences.length,0);
});

test("推算僅有整月分配時顯示總數，個別日期與用途仍待核",()=>{
  const r=run({top:["⊙停1","休2","⊙停1"],lower:["停1","","停1"],pending:[1,3],
    basic_hours:16,duty_hours:24,overtime_hours:7,stopEstimate:{comp:1,paid:1,days:{}}});
  assert.match(r.calc.lines.join(" "),/工時推算.*補休 1 小時.*超勤加班費 1 小時.*日期待核/);
  assert.equal(r.calc.overtime,null);
  assert.equal(r.pending,true);
  assert.ok(r.stops.every(s=>s.use==="用途待核"));
  assert.ok(r.issues.includes("停休用途待查"));
  assert.doesNotMatch(notesText([r]),/工時推算|超勤加班費|補休/);
});

test("缺通報與未核對工時均須追蹤",()=>{
  const x={lower:["","公10",""],public_leave:{2:["08-18"]},details:{2:[["公假","09–12","3","訓練"]]}};
  assert.ok(run(x).issues.includes("公假通報待確認"));
  assert.ok(run({...x,notices:{2:[{state:"工時不符"}]}}).issues.includes("通報工時不符"));
});

test("rest corrections group by person or day and preserve opaque choice ids",()=>{
  const {restGroups}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const choices={z:"12 番 乙　2 日　08–10 → 12–14",y:"2 番 甲　10 日　08–10 → 翌日 01–03",
    x:"2 番 甲　2 日　08–10 → 10–12、14–16",other:"舊格式"};
  const byPerson=restGroups(choices,"person");
  assert.deepEqual(byPerson.map(g=>g.title),["2 番 甲","12 番 乙","其他"]);
  assert.deepEqual(byPerson[0].items.map(i=>i.id),["x","y"]);
  assert.equal(byPerson[0].items[1].after,"翌日 01–03");
  assert.equal(byPerson[2].items[0].bulk,false);
  assert.deepEqual(restGroups(choices,"day")[0].items.map(i=>i.id),["x","z"]);
  assert.deepEqual(restGroups(choices,"person","2 番 甲","10")[0].items.map(i=>i.id),["y"]);
  assert.deepEqual(restGroups(choices,"day","12 番 乙","10"),[]);
  const changed=new Set(["y","z"]);
  assert.deepEqual(restGroups(choices,"person","2 番 甲","","changes",changed)[0].items.map(i=>i.id),["y"]);
  assert.deepEqual(restGroups(choices,"day","","2","changes",changed)[0].items.map(i=>i.id),["z"]);
  assert.deepEqual(restGroups(choices,"person","","","changes",new Set()),[]);
});

test("only the Excel public leave marker skips roster differences",()=>{
  const x={lower:["","公5",""],notes:{2:"原排4，實登2"}};
  assert.equal(run(x).differences.length,1);
  const r=auditRow({...p,...x},rule,12,3,{2:"公假"});
  assert.deepEqual(r.differences,[]);
  assert.ok(r.issues.includes("公假通報待確認"));
  assert.equal(auditRow({...p,...x,gaps:{2:2}},rule,12,3,{2:"公假"}).gap,2);
});

test("rest delays use available later dates and reserve fixed extra",()=>{
  const {delayText,repaymentDays}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  assert.equal(delayText("12",6,"火警出勤"),"12/06休息時間因火警出勤延誤。");
  assert.equal(delayText("12",6,"救護出勤",8),"12/06休息時間因救護出勤延誤，補於12/08");
  const person={capacity:{5:1,7:2,8:1,9:1},moves:[[3,9,1,"勤務"]]};
  assert.deepEqual(repaymentDays(person,6,1,2,{}),[7,8]);
  assert.deepEqual(repaymentDays(person,6,1,2,{8:"公假"}),[7]);
  assert.deepEqual(repaymentDays(person,6,2,2,{}),[7]);
});

test("annual rest credits, split payments and sheet precedence",()=>{
  const {suggestedMoves,verifiedDeparture}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const p={moves:[],capacity:{2:2,3:2},gaps:{1:4}};
  assert.deepEqual(suggestedMoves(p,0,{}),[[1,2,2,""],[1,3,2,""]]);
  assert.deepEqual(suggestedMoves(p,2,{}),[[1,3,2,""]]);
  p.rest_sheet=[[1,2,"火警",2]];
  assert.deepEqual(suggestedMoves(p,2,{}),[[1,2,2,"火警"]]);
  p.moves=[[1,3,2,"救護"]];
  assert.deepEqual(suggestedMoves(p,2,{}),[]);
  const day={top:["補8 休12"],notes:{},duty_slots:{1:[8,9,10,11]}};
  assert.equal(verifiedDeparture(day,1),true);
  day.hourly_leave={1:["12-20"]};
  assert.equal(verifiedDeparture(day,1),true);
});

test("hourly leave checks details, Excel and reported periods independently",()=>{
  const x={top:["⊙","補8休12","⊙"],lower:["","補8",""],plan:{},notes:{2:"小時假核准時段待核"},
    duty_slots:{2:[8,9,10,11]},details:{2:[["補休","12–20","8",""],["休息","20–08","12",""]]},
    warnings:["公假時段待核：2 日","小時假未見相符核准時段：2日（未見當日核准紀錄）"]};
  assert.ok(!run(x).issues.some(s=>/小時假|來源待核/.test(s)));
  assert.ok(run({...x,hourly_leave:{2:["11-19"]}}).issues.includes("小時假核准時段不符"));
  assert.ok(run({...x,duty_slots:{}}).issues.includes("小時假與 Excel 服勤時段待核"));
  assert.ok(run({...x,details:{}}).issues.includes("小時假與登打明細待核"));
  assert.ok(run({...x,leaveTimes:{2:{conflict:true}}}).issues.includes("手動與本人時段不符"));
});

test("optional personal times still flag conflicting durations and coverage",()=>{
  const x={top:["⊙","休1公3休1公3休1","⊙"],lower:["","公9",""],
    notices:{2:[{state:"符合",source:"通報",hours:["09-12","13-16"]}]}};
  assert.ok(!run(x).issues.some(s=>s.includes("時段")));
  assert.ok(run({...x,lower:["","公5",""]}).issues.includes("公假時數不符"));
  assert.ok(!run({...x,public_leave:{2:["08:30-17:30"]}}).issues.some(s=>s.includes("公假時段不符")));
  const full={...x,lower:["","公",""],public_leave:{2:["08-翌日 07:59"]}};
  assert.ok(!run(full).issues.some(s=>s.includes("公假時段不符")));
  assert.ok(run({...x,public_leave:{2:["10-19"]}}).issues.some(s=>s.includes("公假時段不符")));
  assert.ok(run({...x,public_leave:{2:["08-16"]}}).issues.some(s=>s.includes("公假時數不符")));
  assert.ok(run({...x,notices:{}}).issues.includes("公假通報待確認"));
});
test("全隊規則分開編輯年度與單月超勤上限，保留其他月份與原始快照",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},calls=[];
  const el=(tag,textContent)=>({tag,textContent,children:[],setAttribute(){},showModal(){this.open=true;},
    append(...items){this.children.push(...items);this.lastChild=items.at(-1);},
    replaceChildren(){this.children=[];},
    querySelectorAll(){return this.tag==="input"?[this]:this.children.flatMap(v=>v.querySelectorAll());}});
  const ctx={el,$:id=>nodes[id]??=el("div"),current:{},error(){},month:()=>nodes.year.value+"-"+nodes.month.value,
    submit:(action,data)=>calls.push(JSON.parse(JSON.stringify({action,...data})))};
  require("node:vm").runInNewContext(src.slice(src.indexOf("const labels={monthly:"),src.indexOf('window.addEventListener("pagehide"')),ctx);
  const open=(year,key,limits)=>{
    ctx.$("year").value=year;ctx.$("month").value=key;ctx.current.limits=limits;
    nodes.rules.onclick();
    return Object.fromEntries(nodes.limits.querySelectorAll().map(x=>[x.name,x]));
  };
  const save=()=>{nodes.changes.onsubmit({preventDefault(){}});return calls.at(-1);};
  const original={"02":172,"08":132};
  const limits={overtime:172,annualOvertime:112,duty:300,monthlyOvertime:{...original}};
  let inputs=open("116","02",limits);
  assert.equal(inputs.overtime.value,112);
  assert.equal(inputs.monthlyOvertime.value,172);
  inputs.monthlyOvertime.value="";
  ctx.current.limits.monthlyOvertime["08"]=140;
  let sent=save();
  assert.equal(sent.action,"rules");
  assert.equal(sent.limits.overtime,112);
  assert.equal(sent.limits.duty,300);
  assert.ok(!("annualOvertime" in sent.limits));
  assert.deepEqual(sent.limits.monthlyOvertime,{"08":132});
  assert.deepEqual(sent.previousMonthlyOvertime,original);
  inputs=open("116","03",{overtime:112,annualOvertime:112,monthlyOvertime:{...original}});
  assert.equal(inputs.monthlyOvertime.value,"");
  inputs.overtime.value="120";
  inputs.monthlyOvertime.value="0";
  sent=save();
  assert.equal(sent.limits.overtime,120);
  assert.deepEqual(sent.limits.monthlyOvertime,{...original,"03":0});
  inputs=open("115","02",{overtime:172,annualOvertime:null,monthlyOvertime:{"02":172}});
  assert.equal(inputs.overtime.value,"");
  assert.equal(save().limits.overtime,null);
  inputs=open("117","02",{overtime:112});
  assert.equal(inputs.monthlyOvertime.value,"");
  inputs.monthlyOvertime.value="172";
  sent=save();
  assert.deepEqual(sent.previousMonthlyOvertime,{});
  assert.deepEqual(sent.limits.monthlyOvertime,{"02":172});
  nodes.month.value="03";
  save();
  assert.equal(calls.length,4);
});
test("website and report share cutoff, limits and plan matching",()=>{
  const {monthlyAudit}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const data={people:[{...p,duty_hours:11}],month:"115-12",queried:"2026-12-02T10:00:00",rule};
  const {through,audits}=monthlyAudit(data,[[2,"甲",{}]],{},{},{duty:10});
  assert.equal(through,2);
  assert.ok(audits[0].issues.includes("服勤超出上限 1 小時"));
  assert.equal(monthlyAudit({...data,queried:"2026-11-30"},[],{},{},{}).through,0);
});
test("retained personal evidence keeps login warning separate from audit",()=>{
  const warning="本人補查未完成，沿用已查證紀錄：入口網密碼到期或須更新";
  const a=run({warnings:[warning]});
  assert.ok(a.warnings.includes(warning));
  assert.deepEqual(a.issues,run({warnings:[]}).issues);
  const expired="本人補查：入口網密碼到期或須更新";
  const only=run({warnings:[expired]});
  assert.ok(only.warnings.includes(expired));
  assert.equal(only.state,run({warnings:[]}).state);
  assert.deepEqual(only.issues,run({warnings:[]}).issues);
  assert.ok(run({warnings:[expired,"本人補查：入口網帳號鎖定或停用"]}).issues.includes("來源待核"));
  const missing=run({warnings:[expired],lower:["","公9",""],notices:{2:[{state:"符合"}]}});
  assert.ok(!missing.issues.includes("公假核准時段待確認"));
  assert.ok(!missing.issues.includes("來源待核"));
});
test("備註依訓練梯次與假別合併日期，複製同一格且保留逐日查核",()=>{
  const course={public:true,title:"TP訓",reference:"通報甲",start:"2026-04-13",end:"2026-12-05"};
  const label={day:1,span:"04/13-12/05",text:"TP訓練公假達內勤連續休假（跨月）",training:true};
  const details={},training={};
  for(let d=1;d<=9;d++){
    details[d]=[d===2||d===4?["連休(公假)","08-20","8",""]:["公假","08-12","4",""]];
    training[d]=d<=5?course:{...course,start:"2026-12-06",end:"2026-12-09"};
  }
  training[7]={...training[7],reference:""};
  training[8]={...training[8],title:"車救"};
  details[3].push(["公假","13-17","4","下午"]);
  const x={top:Array(9).fill("公8"),lower:Array(9).fill(""),details,training,
    office:{errors:{},pending:{},labels:[label]},notices:{5:[{state:"工時不符"}]}};
  const r=run(x,9),before=JSON.stringify(r.events),text=notesText([r]);
  assert.deepEqual(text.split("\n").slice(0,4),[
    "甲\t04/13-12/05\t"+label.text,"\t12/01、03、05\t公假 TP訓",
    "\t12/02、04\t連休公假 TP訓","\t12/06、09\t公假 TP訓"]);
  assert.match(text,/12\/07\t公假4小時\(08-12\)/);
  assert.match(text,/12\/08\t公假 車救/);
  assert.equal(text.split("\n").length,6);
  assert.equal(notesText([r]),text);
  assert.equal(JSON.stringify(r.events),before);
  assert.ok(r.events.some(([d])=>d===5));
  assert.ok(r.issues.includes("通報工時不符"));
});
test("training summary precedes dates without changing audit flags",()=>{
  const label={day:1,span:"04/13-12/18",text:"TP訓練公假達內勤連續休假（跨月）",training:true};
  const r=run({top:["公8"],lower:["公8"],office:{days:[1],errors:{},pending:{},labels:[label]}});
  assert.equal(r.leave[0],label.span+" "+label.text);
  assert.equal(r.events[0][3],label);
  assert.ok(notesText([r]).includes(label.span+"\t"+label.text));
});
test("multiple missed days share one officer credit without double counting",()=>{
  const {suggestedMoves,moveError}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const p={moves:[],capacity:{4:4},gaps:{1:2,2:2,3:1}};
  const rows=[[1,4,2,"火警"],[2,4,2,"救護"]];
  assert.deepEqual(suggestedMoves(p,0,{}, {1:"火警",2:"救護"}),rows);
  assert.equal(moveError(p,rows,0,{}),"");
  assert.match(moveError(p,[...rows,[3,4,1,"火警"]],0,{}),/4 日可再補 0/);
  p.rest_sheet=[[1,2,"火警",4],[2,2,"救護",4]];
  assert.deepEqual(suggestedMoves(p,0,{}),rows);
  p.moves=[rows[0]];
  assert.deepEqual(suggestedMoves(p,0,{}),[rows[1]]);
});

test("system base overrides holiday estimates and stop credits follow approvals",()=>{
  const x={top:["○停2","休2","連補"],lower:["停2","","補8"],rest_total:2,basic_hours:16,
    duty_hours:24,overtime_hours:16,stats:{1:[[2,2]]}};
  assert.equal(run(x).calc.overtime,16);
  assert.match(notesText([run(x)]),/\(超勤加班費2小時\)/);
  const y=run({...x,approvals:{1:[[2,"補休","08–10","救護"]]}});
  assert.equal(y.calc.overtime,14);
  assert.match(notesText([y]),/\(補休2小時\)/);
  assert.equal(run({...x,pending:[1]}).calc.overtime,null);
  assert.equal(run({...x,basic_hours:null}).calc.overtime,null);
  assert.equal(run({...x,basic_hours:40}).calc.overtime,-8);
});
test("分段公假依核准工時、勤務明細和 Excel 逐段核對，僅排除吻合的混合假別",()=>{
  const note="空白或混合假別，待核";
  const entries=[["休息","08–09","1"],["公假","09–12","3"],["休息","12–13","1"],
    ["公假","13–17","4"],["休息","17–18","1"]];
  const ref={source:"訓練通知",state:"符合",hours:["09-12","13-17"],signedPage:3};
  const x={...p,top:["⊙","休1\n公3\n休1\n公4\n休1","⊙"],lower:["","公10",""],plan:{2:3},
    notes:{2:note},details:{2:entries},public_leave:{2:["08-18"]},notices:{2:[ref]}};
  const check=(changes={},plan={2:[8,12,17]})=>auditRow({...x,...changes},rule,12,3,plan);
  const ok=check();
  assert.deepEqual(ok.differences,[]);
  assert.equal(ok.issues.includes("排休待核"),false);
  assert.ok(ok.restExempt.has(2));
  assert.equal(ok.hours,3);
  assert.equal(x.notes[2],note);
  for(const change of [
    {notices:{}},{notices:{2:[{...ref,state:"工時待確認"}]}},{notices:{2:[{...ref,hours:["08-11","13-17"]}]}},
    {public_leave:{2:["09-17"]}},{leaveTimes:{2:{conflict:true}}},
    {details:{2:entries.map((r,i)=>i===1?["公假","09–11","3"]:r)}},
    {details:{2:[...entries,["停休","18–19","1"]]}},{details:{2:entries.slice(1)}},
    {top:["⊙","休1公4休1公3休1","⊙"]},{notes:{2:"混合假別含休0，缺額待核"}},
    {rest_changes:[[2,[8],"missed","出勤","115-12-02",""]]}
  ]){
    const r=check(change);
    assert.ok(r.issues.includes("排休待核"));
    assert.equal(r.restExempt.has(2),false);
  }
  assert.ok(check({},{}).issues.includes("排休待核"));
  assert.ok(check({},{2:[8,12,18]}).issues.includes("2 日休息時段不同"));
});

test("daily rest, IRB and travel inference",()=>{
  const {trainingBreaks}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  assert.ok(run({top:["⊙","","⊙"]}).issues.some(s=>s.includes("空白")));
  const x={public_leave:{1:["08-18"]},notices:{1:[{state:"符合",hours:["09-12","14-17"]}]}};
  assert.equal(trainingBreaks(x,1),"推算去程 08-09、課間休息 12-14、回程 17-18");
  assert.equal(trainingBreaks({...x,public_leave:{1:["08-10"]}},1),"");
});

test("annual checks distinguish day, hourly, rotation, training and 8-hour consecutive leave",()=>{
  const calc=(top,w,basic,settings={})=>auditRow({...p,top,workdays:w,basic_hours:basic,
    lower:top.map(()=>""),rest_total:null},rule,5,top.length,{},settings).calc;
  const may=[...Array(5).fill("休2"),"休4",...Array(7).fill("連補"),"連△","連△","連○","消"];
  assert.equal(calc(may,6,160).duty,130);
  assert.equal(calc(may,6,160).overtime,42);
  assert.equal(calc(["補","△","○□4□4","公","●8補4休12"],1,16).overtime,32);
  assert.equal(calc(["補","△","連補"],0,0,{compCredit:10,dailyCredit:7,officeCredit:6}).overtime,23);
  assert.equal(calc(["休0","休4","婚"],2,16).overtime,null);
  const dec=calc([...Array(5).fill("休1公3休1公5休14"),...Array(6).fill("休2"),"休3","連○","連○","連補"],12,176);
  assert.equal(dec.duty,193);
  assert.equal(dec.overtime,25);
  const mixed=run({basic_hours:8,top:["○停1停1","休2","⊙"],lower:["停1停1","",""],
    approvals:{1:[[1,"補休","08–09","火警"],[1,"超勤加班費","11–12","救護"]]}});
  assert.equal(mixed.calc.overtime,15);
  assert.match(notesText([mixed]),/\(補休1小時\)[\s\S]+\(超勤加班費1小時\)/);
});
test("training splits respect midnight, ambiguous periods and health check notes",()=>{
  const {trainingBreaks}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const day={public_leave:{1:["18-翌日 08"]},notices:{1:[{state:"符合",hours:["19-22","翌日 02-翌日 06"]}]}};
  assert.match(trainingBreaks(day,1),/22-翌日02/);
  assert.equal(trainingBreaks({...day,public_leave:{1:["18-20","19-翌日 08"]}},1),"");
  const r=run({top:["⊙","●8休2","⊙"],details:{2:[["不算服勤公假","08–16","8","健檢"]]}});
  assert.match(notesText([r]),/不算服勤時數公假 健康檢查/);
});

test("official adjusted basic hours prevail and duty reasons never invent compensation",()=>{
  const {suggestedMoves}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const caseRow=auditRow({...p,basic_hours:8,rest_total:2,duty_hours:22,overtime_hours:14},rule,12,3,{}, {},[1]);
  assert.equal(caseRow.calc.overtime,14);
  assert.equal(caseRow.calc.differences.length,0);
  assert.match(caseRow.calc.lines.join(" " ),/行事曆.*16.*系統.*8/);
  const x={moves:[],capacity:{3:2},gaps:{1:2},details:{1:[["休息","08–08","0","執行火警勤務"]] }};
  assert.deepEqual(suggestedMoves(x,0,{}),[[1,3,2,"火警出勤"]]);
  assert.deepEqual(suggestedMoves({...x,rest_sheet:[[1,2,"救護出勤",3]]},0,{}),[[1,3,2,"救護出勤"]]);
  assert.doesNotMatch(notesText([run({top:["⊙","休4","⊙"]})]),/上限/);
  assert.match(notesText([run({top:["⊙","休4","⊙"],details:{2:[["休息","08–12","4","達超勤時數上限，多排2小時"]]}})]),/休息時間因達超勤時數上限，多排2小時/);
});
test("超勤三個報表頁籤均有對應的 SVG 圖示",()=>{
  const page=require("node:fs").readFileSync(require("node:path").join(__dirname,"../WinPython_公務電腦使用包/templates/overtime.html"),"utf8");
  for(const [key,id] of [["1","ot-sheet"],["0","ot-note"],["stops","ot-stats"]]){
    assert.ok(page.includes('<symbol id="'+id+'"'));
    assert.ok(page.includes('data-page="'+key+'"><svg aria-hidden="true"><use href="#'+id+'"/></svg>'));
  }
});
test("同一訓練通報或手動通報按假別合併日期，保留輪休公假與各日查核",()=>{
  const title="化學災害搶救基礎班訓練";
  const ref={title:"訓練通知",state:"符合",source:"a",tab:26,row:4,month:"115-11"};
  const item={top:["公8","○□8","公8"],details:{
    1:[["公假","08-17","8",title]],2:[["輪休公假","08-17","8",title]],3:[["公假","08-17","8",title]]}};
  const check=(a,b=a)=>run({...item,notices:{1:[a],2:[a],3:[b]}});
  const r=check(ref);
  assert.equal(notesText([r]),"甲\t12/01、03\t公假 "+ref.title+"\n\t12/02\t輪休公假 "+ref.title);
  assert.equal(r.events.length,3);
  assert.equal(notesText([check(ref,{...ref,row:5})]).split("\n").length,3);
  assert.equal(notesText([check(ref,{...ref,state:"工時不符"})]).split("\n").length,3);
  const manual={manual:true,title:"宣導班訓練",source:"manual-a",state:"符合"};
  const reg=run({top:["連公","連公","連公"],details:{1:[["連休(公假)","08-20","8",""]],
    2:[["連休(公假)","08-20","8",""]]},notices:{1:[manual],2:[manual]}});
  assert.match(notesText([reg]),/12\/01、02\t連休公假 宣導班訓練/);
});

test("預排缺少勤務列納入待核對，舊 GSheet 不冒充即時資料",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  function el(tag,text,cls){
    return {tag,text,cls,children:[],append(...els){this.children.push(...els);},
      replaceChildren(...els){this.children=els;},setAttribute(){},get childElementCount(){return this.children.length;}};
  }
  const root=el("section"),ctx={el,$:()=>root,month:()=>"116-01"};
  const all=(n)=>[n,...n.children.flatMap(all)];
  require("node:vm").runInNewContext(src.slice(src.indexOf("function reportHeader("),src.indexOf("function personLink("))+
    src.slice(src.indexOf("function renderDutySummary("),src.indexOf("async function reload(poll")),ctx);
  ctx.renderDutySummary({updated:300,source:"GSheet",red:[1],referenceAt:100,referenceStale:true,
    people:[{number:1,name:"甲",matched:true,top:["休2"],differences:{},warnings:{}}],missing:["乙"],missingNumbers:{"乙":2}});
  const labels=()=>all(root).map(n=>n.text).join(" ");
  assert.match(labels(),/全隊 2/);
  assert.match(labels(),/待核對 1/);
  assert.match(labels(),/上次 GSheet/);
  all(root).find(n=>n.text==="待核對 1").onclick();
  assert.match(labels(),/未取得勤務第一列/);
  assert.doesNotMatch(labels(),/目前無待核對項目/);
  assert.deepEqual(all(root).find(n=>n.cls==="reportIdentity").children.map(n=>n.text),["番號","姓名"]);
  const [label]=all(root).filter(n=>n.cls==="dutyName");
  assert.deepEqual(label.children.slice(0,2).map(n=>n.text),["02","乙"]);
});

test("幹部名單逾時保留勾選，重新驗證同一批後才可送出",async()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const nodes={},$=id=>nodes[id]??={dataset:{},replaceChildren(){this.value="";}};
  const month=()=>"116-01";
  Object.assign($("leader"),{value:"甲",dataset:{names:'["甲"]'}});
  $("teamDialog").open=true;
  let lost=true,selected=1,valid=true;
  const ctx={$,month,clearTimeout(){},setTimeout(){},rosterVersion:0,officerTimer:null,working:false,
    consoleEntry:false,current:{},assigned:"甲",teamBusy:false,reviewed:"b",teamSeq:2,Option:class{},error(){},
    teamTarget:()=>({month:month(),mode:"revision",leader:"甲"}),queryState(){},showWorker(){},resetTeam(){selected=0;},
    teamRequest(action){assert.equal(action,"read");},api:async(path,p)=>{
      if(lost)throw Error("timeout");
      if(path==="team"){
        assert.equal(p.action,"read");
        return {leader:"甲",month:month(),mode:"revision",state:"ready",job:"b",can_confirm:valid};
      }
      return {leaders:["甲"],daily:"甲"};
    }};
  require("node:vm").runInNewContext(src.slice(src.indexOf("async function officers()"),src.indexOf('$("leader").onchange=')),ctx);
  await ctx.officers();
  assert.equal(selected,1);
  assert.equal($("leader").value,"甲");
  assert.equal($("teamActions").disabled,true);
  lost=false;
  await ctx.officers();
  assert.equal(selected,1);
  assert.equal($("teamActions").disabled,false);
  lost=true;await ctx.officers();
  valid=false;lost=false;await ctx.officers();
  assert.equal(selected,0);
});

test("操作紀錄番號搜尋支援前導零、番和全形，無效番號不放寬",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={};
  require("node:vm").runInNewContext(src.slice(src.indexOf("// The operation page"),src.indexOf("function operationText")),ctx);
  const r={name:"測試甲",number:"1"};
  assert.ok(ctx.operationMatches({...r,number:" ０１番 "},"1"));
  for(const query of ["","01","1","01番"," ０１ 番 ","試甲"])assert.ok(ctx.operationMatches(r,query),query);
  for(const query of ["02","10","0","  ","00番","測試乙"])assert.equal(ctx.operationMatches(r,query),false,query);
});
test("消防日於八時換月",()=>{
  const {monthlyAudit}=require("../WinPython_公務電腦使用包/static/overtime_sheet.js");
  const v={month:"116-01",people:[{top:Array(31).fill("休2"),lower:Array(31).fill(""),details:{},stats:{},approvals:{},pending:[],notes:{},warnings:[],name:"甲",number:1,role:"隊員",summary:"",plan:{},gaps:{},workdays:31,rest_total:62,moves:[],deficits:[],rest_changes:[]}],rule,queried:"2027-01-01T07:59:59"};
  assert.equal(monthlyAudit(v,[],{},{},{}).through,0);
  v.queried="2027-01-01T08:00:00";
  assert.equal(monthlyAudit(v,[],{},{},{}).through,1);
});
test("未休分次補回只列原日及各次時數，正式通報優先",()=>{
 const r=run({moves:[[1,2,1,"救護"],[1,3,1,"救護"]],gaps:{1:2},capacity:{2:1,3:1}});
 assert.equal(r.events.length,1);assert.match(r.events[0][1],/未休2小時.*12\/02.*1小時.*12\/03.*1小時/);
 const c=run({details:{2:[["公假","08–12","4","受訓"]]},notices:{2:[{title:"常年訓練第1期",state:"符合",source:"a",hours:["08-12"]}]}});
 assert.match(notesText([c]),/常年訓練第1期/);
});
test("一般小時假核對早上與分段，休12不當作加休",()=>{
  const item={top:["請4休2請2","補8休12","○"],lower:["請6","補8",""],
   details:{1:[["請休","08-12","4",""],["休息","12-14","2",""],["請休","14-16","2",""]],
     2:[["補休","12-20","8",""],["休息","20-08","12",""]]},
   hourly_leave:{1:["08-12","14-16"],2:["12-20"]},duty_slots:{1:Array.from({length:16},(_,i)=>16+i),2:[8,9,10,11]},
   plan:{1:2},notes:{1:"空白或混合假別，待核"},workdays:2};
  const r=auditRow({...p,...item},rule,12,3,{1:[12,13]});
  assert.deepEqual([...r.restExempt],[1,2]);assert.doesNotMatch(notesText([r]),/上限/);
});
test("案例：唯一補回但缺原因保留待確認",()=>{
  const r=auditRow({...p,top:["休1","休3","○"],gaps:{1:1},capacity:{2:1},details:{1:[["休息","08-09","1",""]],2:[["休息","08-11","3",""]]}},rule,12,3,{1:[8,9],2:[8,9,10]});
  assert.equal(r.gap,0);assert.match(notesText([r]),/原因待補/);assert.ok(r.issues.includes("遞補事由待補"));
});

test("幹部已排補回且勤務符合 Excel，同日新未休尚未安排時保留休3",()=>{
  const pair=["勤務","2026-12-22","2026-12-28"],top=Array(31).fill("○");
  top[21]="休1";top[27]="休3";
  const item={...p,top,lower:Array(31).fill(""),workdays:2,plan:{22:2,28:3},
    rest_sheet:[[22,1,"勤務",28],[28,1,"救護",0]],rest_changes:[[22,[10],"missed",...pair],
    [28,[18],"paid",...pair],[28,[16],"missed","救護",pair[2],""]],
    details:{22:[["休息","11–12","1",""]],28:[["休息","16–19","3",""]]}};
  const plan={22:[10,11],28:[16,17,18]};
  const final=auditRow(item,rule,12,28,plan);
  assert.equal(final.repayments[22].label,"已補回");
  assert.equal(final.repayments[28],undefined);
  assert.equal(final.events.filter(v=>v[0]===28).length,0);
  top[30]="休2";
  const r=auditRow(item,rule,12,28,plan);
  assert.equal(r.repayments[22].label,"已補回");
  assert.equal(r.repayments[28].label,"待幹部補登");
  assert.equal(r.repayments[28].owed,1);
  assert.match(r.repayments[28].text,/保留休3/);
  assert.doesNotMatch(JSON.stringify(r.issues),/未休待校正|扣除/);
  assert.equal(final.hours,4);
  assert.equal(r.hours,6);
  assert.equal(r.errors.length,0);
});

test("已核實連續補回只列最初原因及最終補回日，支援已調整的當日勤務表",()=>{
  const top=Array(31).fill("○"),first=["救護出勤","2026-12-22","2026-12-28"],next=["火警出勤",first[2],"2026-12-30"];
  top[21]="休1";top[27]="休2";top[29]="休3";
  const item={...p,number:"23",top,lower:Array(31).fill(""),workdays:3,gaps:{22:1},capacity:{30:1},
    rest_sheet:[[22,1,first[0],28],[28,1,next[0],30]],rest_changes:[[22,[10],"missed",...first],
      [28,[18],"paid",...first],[28,[16],"missed",...next],[30,[12],"paid",...next]],
    details:{22:[["休息","11–12","1",""]],28:[["休息","17–19","2",""]],30:[["休息","10–13","3",""]]}};
  const run=(day,slots)=>auditRow(item,rule,12,day,{22:[10,11],28:slots,30:[10,11,12]});
  for(const slots of [[16,17,18],[17,18]]){
    const r=run(30,slots);
    assert.deepEqual(noteRows(r).map(row=>row[1]),["12/22因救護未休1小時，補於12/30"]);
    assert.equal(r.repayments[28].label,"已補回");
    assert.equal(r.hours,6);
    assert.deepEqual(r.moves,[[22,30,1,"救護出勤"]]);
    assert.match(notesText([run(28,slots)]),/預計補於12\/30/);
  }
  const separate=()=>assert.doesNotMatch(notesText([run(30,[17,18])]),/救護未休1小時，補於12\/30/);
  item.moves=[[22,29,1,"人工"]];
  separate();
  item.moves=[];
  item.rest_changes.push([28,[17],"missed","另案",first[2],""]);
  separate();
  item.rest_changes.pop();
  item.rest_changes[2][1]=[15,16];
  separate();
  item.rest_changes[2][1]=[16];
  item.details[30]=[["休息","09–12","3",""]];
  separate();
  item.details[30]=[["休息","10–13","3",""]];
  item.rest_changes[2][1]=[18];
  assert.doesNotMatch(notesText([run(30,[17,18])]),/救護未休1小時，補於12\/30/);
});

test("23 番同日收到補回又跨年未休，只列本月已核實的 22 日補到 28 日",()=>{
  const top=Array(31).fill("○"),pair=["救護出勤","2026-12-22","2026-12-28"];
  top[21]="休1";top[27]="休3";
  const item={...p,number:"23",top,lower:Array(31).fill(""),workdays:2,gaps:{22:1},capacity:{28:1},
    rest_sheet:[[22,1,pair[0],28]],rest_changes:[[22,[10],"missed",...pair],[28,[18],"paid",...pair],
      [28,[16],"away","火警出勤",pair[2],"2027-01-05"]],
    details:{22:[["休息","11–12","1",""]],28:[["休息","16–19","3",""]]}};
  const run=()=>auditRow(item,rule,12,31,{22:[10,11],28:[16,17,18]});
  for(const to of ["2027-01-05",""]){
    item.rest_changes[2][5]=to;
    const r=run();
    assert.equal(r.hours,4);
    assert.equal(r.repayments[22].label,"已補回");
    assert.equal(r.p.rest_changes[2][5],to);
    assert.deepEqual(noteRows(r).map(([d,t])=>[d,t]),[[22,"12/22因救護未休1小時，補於12/28"]]);
    assert.equal(notesText([r]),"甲\t12/22\t12/22因救護未休1小時，補於12/28");
  }
  item.moves=[[28,30,1,"火警出勤"]];
  assert.doesNotMatch(notesText([run()]),/火警|12\/30/);
  item.moves=[];
  item.details[28]=[["休息","15–18","3",""]];
  assert.doesNotMatch(notesText([run()]),/補於12\/28|火警/);
});

test("下午小時假接休12，單一假別簡記及連續核准分段均以勤務明細和 Excel 核對",()=>{
  function check(kind,low,times,slots=[8,9,10,11]){
    const row={...p,top:["○","○",kind+"8休12"],lower:["","",low],plan:{},notes:{},workdays:1,
      details:{3:[[kind==="補"?"補休":"請休","12–20","8",""],["休息","20–08","12",""]]},
      hourly_leave:{3:times},duty_slots:{3:slots}};
    return auditRow(row,rule,12,3,{}).restExempt.has(3);
  }
  assert.ok(check("△","△",["12-20"]));
  assert.ok(check("補","補5 補3",["12-17","17-20"]));
  assert.ok(check("補","補8",["17-20","12-17"]));
  assert.ok(!check("△","補",["12-20"]));
  assert.ok(!check("△","△7",["12-20"]));
  assert.ok(!check("△","△",["12-20"],[8,9,10]));
  for(const times of [["12-17","18-20"],["12-17","16-20"],["12-16","16-20"],["11-16","16-19"]])
    assert.ok(!check("補","補5補3",times));
});

test("智慧校正沿用有效當月總表，關閉後接續同一筆異動表查核，不發出全隊查詢",async()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const target={month:"115-12",leader:"甲",mode:"revision"},book="勤務.xlsm";
  const calls=[],nodes={leader:{value:"甲"},bookPick:{value:book},teamDialog:{open:true}};
  const saved={job:"previous",stamp:3,state:"done",result:{month:target.month,queried:"2026-12-01T12:30:00",people:[{}]}};
  let report=saved,release;
  const ctx={$:id=>nodes[id]??={},month:()=>target.month,teamTarget:()=>target,sheetOnly:false,
    current:{job:"stale"},reload:async()=>{},setTimeout:f=>f(),api:async(path,p)=>{
      calls.push(path+"/"+p.action);
      if(p.action==="read")return report;
      if(p.action==="query")return {job:"unexpected"};
      if(p.action==="restSheet"){
        assert.equal(p.job,"previous");assert.equal(p.stamp,3);
        report={...saved,job:"r"};
        await new Promise(resolve=>release=resolve);
        return {job:"r"};
      }
      assert.equal(p.restJob,"r");return {job:"team"};
    }};
  require("node:vm").runInNewContext(src.slice(src.indexOf("let revisionRun="),src.indexOf("async function teamRequest(")),ctx);
  const first=ctx.revisionPreview(target,book);
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(calls,["month/read","month/restSheet"]);
  nodes.teamDialog.open=false;
  nodes.teamDialog.open=true;
  const again=ctx.revisionPreview(target,book);
  release();
  await Promise.all([first,again]);
  assert.deepEqual(calls.filter(x=>!x.endsWith("/read")),["month/restSheet","team/preview"]);
  report={state:"running",job:"other"};
  await assert.rejects(ctx.revisionPreview(target,book),/進行中/);
  for(const patch of [{state:"cancelled"},{state:"failed"},{state:"empty"},{result:null},{job:null},{stamp:null},
      {result:{...saved.result,month:"116-01"}},{result:{...saved.result,people:[]}}]){
    report={...saved,...patch};
    await assert.rejects(ctx.revisionPreview(target,book),/查詢全隊/);
  }
  assert.equal(calls.filter(x=>x==="month/restSheet").length,1);
  report={...saved,state:"cancelled",canPreviewSaved:true};
  const allowed=ctx.revisionPreview(target,book);
  await new Promise(resolve=>setImmediate(resolve));
  release();
  await allowed;
  for(const scenario of ["replaced","changed"]){
    report=saved;
    const pending=ctx.revisionPreview(target,book);
    await new Promise(resolve=>setImmediate(resolve));
    if(scenario==="changed")nodes.bookPick.value="other.xlsm";
    else report.job="other";
    release();
    await assert.rejects(pending,scenario==="changed"?/勤務表已變更/:/另一筆作業/);
  }
  assert.equal(calls.filter(x=>x==="month/query").length,0);
  assert.equal(calls.filter(x=>x==="team/preview").length,2);
});

test("休息異動只回查指定本人，重讀來源後比對，舊工作或身分不符時停止",async()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const target={month:"115-12",leader:"甲",mode:"revision"},book="勤務.xlsm";
  const person={name:"乙",number:"17",role:"隊員",personId:"b".repeat(32),rest_changes:[[2,[13],"return"]]};
  const saved={job:"old",stamp:7,state:"done",result:{month:target.month,queried:"2026-12-28T22:53:26",people:[{},person]}};
  const note={name:"乙",day:2,recheckNo:17,source:"old"};
  const calls=[],nodes={leader:{value:"甲"},bookPick:{value:book},teamDialog:{open:true}};
  let report=saved;
  const ctx={$:id=>nodes[id]??={},month:()=>target.month,teamTarget:()=>target,sheetOnly:false,
    reload:async()=>{},setTimeout:f=>f(),api:async(path,p)=>{
      if(p.action==="read")return report;
      calls.push(p.action);
      if(p.action==="duty"){
        assert.equal(p.job,"old");assert.equal(p.index,1);assert.equal(p.personId,person.personId);
        assert.equal(p.syncLeader,"甲");report={...saved,job:"new",stamp:8};return {job:"new"};
      }
      if(p.action==="restSheet"){
        assert.equal(p.job,"new");assert.equal(p.stamp,8);report={...saved,job:"rest"};return {job:"rest"};
      }
      assert.equal(p.restJob,"rest");return {job:"team"};
    }};
  require("node:vm").runInNewContext(src.slice(src.indexOf("let revisionRun="),src.indexOf("async function teamRequest(")),ctx);
  await ctx.revisionPreview(target,book,note);
  assert.deepEqual(calls,["duty","restSheet","preview"]);
  for(const patch of [{source:"stale"},{name:"甲"},{recheckNo:18},{day:3}]){
    report=saved;
    await assert.rejects(ctx.revisionPreview(target,book,{...note,...patch}),/重新比對/);
  }
  assert.equal(calls.length,3);
});

test("作業進度分辨核對、登打與回查，不用人員順序冒充完成筆數",()=>{
  const src=require("node:fs").readFileSync(require.resolve("../WinPython_公務電腦使用包/static/overtime.js"),"utf8");
  const ctx={};
  require("node:vm").runInNewContext(src.slice(src.indexOf("function activityPhase("),src.indexOf("let activity=")),ctx);
  const entry={number:"17",day:2,status:"處理中"};
  assert.equal(ctx.activityPhase("同步基準表差勤","writing"),"sync");
  assert.equal(ctx.activityPhase("重新讀取勤務基準表第一列…","writing"),"readback");
  assert.equal(ctx.activityRow(entry,"核對 2／3　17 番"),"核對中");
  assert.equal(ctx.activityRow(entry,"校正 17 番 2日"),"登打中");
  assert.equal(ctx.activityRow(entry,"校正 17 番 12日"),"等待中");
  assert.equal(ctx.activityRow(entry,"校正 117 番 2日"),"等待中");
  assert.equal(ctx.activityRow({...entry,status:"已確認"},"校正 17 番 2日"),"已確認");
  assert.equal(ctx.activityRow({...entry,status:"未確認"},""),"未確認");
  assert.equal(ctx.activityWarning(29,5,false),"");
  assert.match(ctx.activityWarning(30,5,false),/等候/);
  assert.match(ctx.activityWarning(90,5,false),/重複/);
  assert.match(ctx.activityWarning(10,91,false),/連線/);
  assert.equal(ctx.activityWarning(95,95,true),"");
  assert.match(ctx.activityWarning(91,4,false,true),/待命/);
  assert.equal(ctx.activityRow({...entry,status:"回查不符"},""),"回查不符");
});

test("手動備註依日期排列、保留自動備註及同日多筆，複製防公式",()=>{
  const p={name:"甲",manualNotes:[{day:2,date:"12/02",text:"同日"},{day:1,date:"12/01",text:"=測試"}]};
  const r={p,events:[[2,"救護出勤","12/02"]]};
  assert.deepEqual(noteRows(r).map(v=>v[1]),["=測試","救護出勤","同日"]);
  assert.equal(notesText([r]),"甲\t12/01\t'=測試\n\t12/02\t救護出勤\n\t12/02\t同日");
  assert.equal(noteRows({p,events:[]}).length,2);
  assert.equal(noteRows(r)[0][6],p.manualNotes[1]);
  assert.equal(noteRows(r)[2][6],p.manualNotes[0]);
  assert.equal(r.events.length,1);
});
