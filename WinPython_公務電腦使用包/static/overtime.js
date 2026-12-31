"use strict";
const consoleEntry = document.body.dataset.console==="true";
const $ = id => document.getElementById(id);
const el = (tag, value, className) => {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (className) node.className = className;
  return node;
};
let current = {}, selected = 0, lastReport = "1", tab = "1", filter = "all", editing, setup, configured;
let timer, expiry, version = 0, working = false, officerTimer, rosterVersion=0, exportText="";
let restCache=null;
let bookSeq=0, bookBusy=false, bookReady=false, bookProblem="", sheetOnly=false;
function blockBook(problem){
  bookReady=false;
  restCache=null;
  bookProblem=problem+"。已暫停全隊查詢、預排與校正，保留既有查核結果。請確認 Excel 公式已正常計算並儲存，再按「重新搜尋」。";
  $("bookState").textContent=bookProblem;
  queryState();
}
function clearBooks(){
  revisionRun=null;
  ++bookSeq;restCache=null;
  bookBusy=bookReady=sheetOnly=false;bookProblem="";
  $("bookDialog").close();
  for(const id of ["bookMembers","bookPick","bookCaption","bookState"]) $(id).replaceChildren();
  $("bookRefresh").disabled=false;
}
function stopSourceBadge(source){
  const badge=el("small",source||"勤務基準表");
  const tone=source==="資料不符"?"conflict":source==="手動指定"?"manual":
    source?.includes("推算")?"estimate":source==="停休統計表"||source==="個人差勤查核"?"official":"pending";
  badge.className="stopSource "+tone;
  return badge;
}
function pendingRestNotice(period,days){
  if(!days?.length)return "";
  const ranges=[], month=Number(period.slice(-2));
  for(const day of days){
    const last=ranges.at(-1);
    if(last&&last[1]+1===day)last[1]=day;
    else ranges.push([day,day]);
  }
  return ranges.map(([a,b])=>month+"/"+a+(a===b?"":"～"+month+"/"+b)).join("、")+
    " 尚未填入班長番號，休息時段尚未產生，暫不比對這些日期的休息時間。";
}
async function books(action="books"){
  const seq=++bookSeq, requested=month(), name=$("bookPick").value;
  bookBusy=true;sheetOnly=false;
  if(action!=="roster")restCache=null;
  queryState();
  $("bookState").textContent=action==="books"?"正在搜尋勤務表…":"正在核對工作表月份與名冊…";
  try{
    const result=await api("month",{month:requested,action,name});
    if(seq!==bookSeq)return;
    if(action==="roster"){
      $("bookMembers").replaceChildren(...result.members.map(([no,person,kind])=>
        el("li",no+" 番　"+person+"　"+(kind==="實習生"?"實習生（排除）":kind))));
      const count=result.members.filter(row=>row[2]!=="實習生").length;
      $("bookCaption").textContent=name+" · 共 "+result.members.length+" 人，扣除實習生後 "+count+" 人";
      $("bookState").textContent=pendingRestNotice(requested,result.pendingRest);
      $("bookDialog").showModal();
      return;
    }
    const options=result.files.map(f=>new Option(f.name+"　·　"+new Date(f.mtime*1000).toLocaleString("zh-TW",
      {timeZone:"Asia/Taipei",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}),f.name));
    if(!result.selected)options.unshift(new Option("請選擇當月勤務表",""));
    $("bookPick").replaceChildren(...options);
    $("bookPick").value=result.selected;
    $("bookPick").title=$("bookPick").selectedOptions[0]?.text||"";
    if(result.bookProblem)return blockBook(result.bookProblem);
    bookProblem="";
    bookReady=!!result.selected||!result.mounted;
    sheetOnly=result.mounted&&!result.selected&&!result.files.length;
    $("bookState").textContent=!result.mounted?"NAS 尚未掛載，暫由公務機尋找勤務表":
      result.selected?pendingRestNotice(requested,result.pendingRest)||(action==="selectBook"?"已儲存當月勤務表，請按「重新讀取 Excel」更新比對，或查詢全隊。":""):
      result.files.length?"找不到指定檔案，請選擇勤務表":"本月尚無 Excel 勤務表，可使用「預排與校正」依 GSheet 預排登打。";
  }catch(e){
    if(seq!==bookSeq)return;
    if(e.bookProblem)return blockBook(e.bookProblem);
    bookReady=false;
    $("bookPick").replaceChildren();
    $("bookState").textContent=e.message+" 請重新搜尋。";
  }finally{
    if(seq===bookSeq){
      bookBusy=false;queryState();
      if(action!=="roster"&&data())overview();
      else if(action!=="roster"&&current.dutyPreview)refreshPreviewSources();
    }
  }
}
$("bookRefresh").onclick=()=>books();
$("excelOnly").onclick=async()=>{
  if(activity&&!activity.finished)return expandActivity();
  if($("excelOnly").disabled)return;
  $("bookMenu").open=false;
  $("bookState").textContent="";
  if(current.dutyPreview&&!data()){
    const period=month();
    $("excelOnly").disabled=true;
    const task=beginActivity("excelOnly");
    setActivity(task,"核對 Excel 月份與名冊","read");
    try{
      await api("month",{month:period,action:"previewExcel",book:$("bookPick").value,updated:current.dutyPreview.updated});
      if(period===month())await reload();
      endActivity(task,true,"已更新 Excel 預覽");
    }catch{
      endActivity(task,false,"勤務表核對失敗，保留原預覽");
      if(period===month())error("未能核對勤務表月份、姓名或假別，保留原預覽。請重新整理後再試。");
    }finally{queryState();}
    return;
  }
  submit("excelOnly",{book:$("bookPick").value,stamp:current.stamp});
};
$("bookPick").onchange=()=>books($("bookPick").value?"selectBook":"books");
$("bookPreview").onclick=()=>books("roster");
$("bookClose").onclick=()=>$("bookDialog").close();
let assigned="",savingDaily=false;
document.addEventListener("click",event=>{
  if(!event.target.closest("#moreQuery")||event.target.closest("#missing"))$("moreQuery").open=false;
  if(!event.target.closest("#bookMenu"))$("bookMenu").open=false;
  if(!event.target.closest("#schedule,#workerBadge")||event.target.closest("#rules"))$("schedule").open=false;
});
document.addEventListener("keydown",event=>{
  if(event.key==="Escape"&&$("moreQuery").open){
    $("moreQuery").open=false;
    $("moreQuery").querySelector("summary").focus();
  }
  if(event.key==="Escape"&&$("bookMenu").open){
    $("bookMenu").open=false;
    $("bookMenu").querySelector("summary").focus();
  }
  if(event.key==="Escape"&&$("schedule").open){
    $("schedule").open=false;
    $("schedule").querySelector("summary").focus();
  }
});
function dailyState(){
  $("dailyBadge").textContent=assigned?"02:00 起":"未啟用";
  const chosen=$("leader").value;
  $("dailyState").textContent=assigned?"已啟用 · "+assigned+
    ([...$("leader").options].some(x=>x.value===assigned)?"":" · 等待公務機回報幹部"):"尚未啟用";
  $("enableDaily").textContent=assigned?"改用所選幹部":"啟用每日更新";
  $("enableDaily").hidden=!!assigned&&chosen===assigned;
  $("enableDaily").disabled=!chosen||savingDaily;
  $("disableDaily").hidden=!assigned;
  $("disableDaily").disabled=savingDaily;
}
async function schedule(leader){
  if(savingDaily)return;
  savingDaily=true;
  const seq=++rosterVersion;
  clearTimeout(officerTimer);dailyState();error();
  try{
    const result=await api("month",{action:"schedule",leader,month:month()});
    if(seq===rosterVersion)assigned=result.daily;
  }catch(e){error(e.message);}
  finally{
    savingDaily=false;
    if(seq===rosterVersion){dailyState();officers();}
  }
}
$("enableDaily").onclick=()=>schedule($("leader").value);
$("disableDaily").onclick=()=>schedule("");
function filingLocked(){
  return ["queued","running","closed"].includes(current.closure?.state);
}
function filingState(){
  const c=current.closure, locked=filingLocked(), closed=c?.state==="closed";
  const button=$("monthClose"), owner=!consoleEntry&&account?.role==="owner";
  document.body.classList.toggle("monthLocked",locked);
  button.hidden=!owner&&!locked;
  button.disabled=!owner||working||(!closed&&(locked||!current.closeTag||!$("leader").value||
    workerPaused||bookBusy||!!(restCache&&!restCache.failed&&!restCache.plans)));
  button.textContent=closed?"已結案 ▾":locked?"結案中…":"結案";
  button.title=closed?"查看結案資訊或解除結案":"以所選幹部下載原檔，核對後匯出三份 Excel";
  $("monthReceipt").hidden=!c;
  $("monthReceipt").textContent=c?.info||"";
  $("monthReceipt").classList.toggle("failed",c?.state==="failed");
}
$("monthClose").onclick=()=>{
  const period=month(), leader=$("leader").value, tag=current.closeTag, closed=current.closure?.state==="closed";
  const job=current.job, stamp=current.stamp, closeJob=current.closure?.job;
  const dialog=$("filingDialog"), submit=$("filingConfirm");
  const total=audits.reduce((v,r)=>v+Number(r.p.overtime_hours||0),0);
  const pending=audits.filter(r=>r.state!=="done").length;
  $("filingTitle").textContent=period+(closed?" 已結案":" 月份結案");
  $("filingSummary").textContent=closed?current.closure.info:
    leader+" · 全隊 "+audits.length+" 人 · 超勤 "+total.toLocaleString()+" 小時";
  $("filingBody").textContent=closed?
    "解除後恢復查詢、校正及每日更新。已匯出的檔案保留，重新結案時新增同版號的三份清冊。":
    "從勤務系統下載勤務基準表及超勤統計表，連同全隊備註存入 NAS。已有檔案時加上 -2、-3 等版號。成功後停止本月查詢與修改。";
  $("filingCaution").textContent=!closed&&pending?"還有 "+pending+" 人尚未顯示完成，請確認後再結案。":"";
  submit.textContent=closed?"解除結案":"結案並匯出";
  submit.onclick=async()=>{
    if(month()!==period||tag!==current.closeTag||closeJob!==current.closure?.job){
      dialog.close();error("月份或總表已更新，請重新確認。");return;
    }
    const payload=closed?{action:"reopenMonth",closeJob}:
      {action:"closeMonth",job,stamp,leader,closeTag:tag,
       notes:audits.map(r=>noteRows(r).map(([,body,date])=>[String(date??""),String(body)]))};
    submit.disabled=true;
    try{
      await api("month",{...payload,month:period});
      dialog.close();
      if(month()===period)openMonth();
    }catch(e){
      dialog.close();
      error(e.message);
    }finally{submit.disabled=false;}
  };
  dialog.showModal();
};
$("filingCancel").onclick=()=>$("filingDialog").close();

function queryState(){
  filingState();
  dailyState();
  const busy=["queued","running"].includes(current.state);
  $("rules").disabled=busy||working||!current.state;
  $("verify").disabled=workerPaused||busy||working||!data();
  const unavailable=$("teamActions").disabled;
  $("duty").disabled=$("verify").disabled||unavailable||bookBusy||!bookReady||!$("leader").value;
  $("duty").title=unavailable?"幹部名單待核對":$("leader").value?"由所選幹部同步差勤，再用本人帳號查詢明細":"請先選擇可同步差勤的幹部";
  $("leader").disabled=unavailable||busy||working||!$("leader").options.length;
  if(unavailable)$("enableDaily").disabled=true;
  $("bookPick").disabled=busy||working||bookBusy||!$("bookPick").options.length;
  $("bookRefresh").disabled=bookBusy;
  $("excelOnly").disabled=busy||working||bookBusy||!bookReady||!$("bookPick").value||
    (data()?workerPaused||!["done","failed","cancelled"].includes(current.state):!current.dutyPreview);
  $("bookPreview").disabled=bookBusy||!!bookProblem||!$("bookPick").value;
  $("missing").disabled=busy||working||!data()||!!bookProblem;
  $("teamOpen").disabled=bookBusy||(!bookReady&&!sheetOnly);
  $("query").disabled=unavailable||workerPaused||busy||working||bookBusy||(!bookReady&&!sheetOnly)||!$("leader").value||!current.state;
  $("query").title=sheetOnly?"先同步差勤再查詢勤務基準表，不同步停休、不登打":"同步所選月份的差勤後查詢全隊，符合日期時另同步停補休時數";
  $("queryLabel").textContent=sheetOnly?"查詢勤務系統":"查詢全隊";
}
if(!consoleEntry)$("restartWorker").onclick=async()=>{
  $("restartWorker").disabled=true;
  try{
    await api("month",{action:"restartWorker",month:month()});
  }catch(e){error(e.message);}
  officers();
};
function terrain(){
 const c=$('terrain'),w=c.clientWidth,h=c.clientHeight,d=devicePixelRatio;
 if(!w||!h)return;
 c.width=w*d;c.height=h*d;const ctx=c.getContext('2d');ctx.scale(d,d);
 const curve=(x,t)=>[w*(x+.06*t),h*(.68+.32*t-.13*Math.sin(x*12+t*3)-.44*Math.exp(-((x-.43+.15*t)**2)/.009)*(.95-t*.85)-.21*Math.exp(-((x-.66)**2)/.006)+.03*Math.sin(x*43+t*5))];
 function draw(points,col,l=.75){ctx.beginPath();points.forEach(([x,y])=>ctx.lineTo(x,y));ctx.strokeStyle=col;ctx.lineWidth=l;ctx.stroke()}
 for(let i=0;i<21;i++)draw(Array.from({length:201},(_,j)=>curve(j/200,i/20)),i===0?'#65e6ff9c':'rgba(35,191,255,'+(.31-i*.012)+')',i===0?1.3:.7);
 for(let i=0;i<90;i++)draw(Array.from({length:21},(_,j)=>curve(i/90,j/20)),'#31cbff23');
 for(let i of [.24,.32,.4,.46,.58,.71]){
 const [x,y]=curve(i,0);draw([[x,y],[x,y-16]],'#56e5ff70');ctx.fillStyle='#77edff';ctx.shadowColor='#00d9ff';ctx.shadowBlur=7;ctx.beginPath();ctx.arc(x,y,2,0,7);ctx.fill();ctx.shadowBlur=0}
}
new ResizeObserver(terrain).observe($("terrain"));
const taipeiTime=new Intl.DateTimeFormat("en-GB",{timeZone:"Asia/Taipei",timeStyle:"medium"});
function tick(){ $("taipei").textContent=taipeiTime.format(new Date()); }
tick();
setInterval(tick,1000);
$("workerBadge").onclick=()=>{
  if(activity&&!activity.finished)return expandActivity();
  if(["queued","running"].includes(current.state)){
    const a=beginActivity(current.progress?.scheduled?"scheduled":"running");
    a.job=current.job;a.accepted=true;
    monthActivity(current);
    return;
  }
  if(liveTeam&&liveTeam.month===month()&&["queued","previewing","confirmed","writing"].includes(liveTeam.state))
    return openTeam(false,liveTeam.mode);
  $("schedule").open=true;
  $("schedule").querySelector("summary").focus();
};
function placeTools(){
  const slot=$($("results").hidden?"toolHome":"toolSlot");
  if(!slot.contains($("tools")))slot.append($("tools"));
}
placeTools();
let workerPaused=false;
function showWorker(w){
  workerPaused=w?.state==="paused";
  const label={unconfirmed:"進度待確認",paused:"連續 3 次異常，已暫停接單",idle:"待命",busy:"執行中",waiting:"等待值班條件",offline:"離線",failed:"更新或重啟失敗，稍後重試",updating:"更新中"};
  const badge=$("workerBadge");
  $("automation").hidden=badge.hidden=$("workspace").hidden;
  badge.className=w?.state==="idle"?"done":w?.state==="busy"?"future":"review";
  badge.textContent="超勤 Worker "+(w?.state==="idle"?"待命":label[w?.state]||"等待連線");
  $("workerState").textContent=w?"超勤 "+w.version+" · "+label[w.state]+
    (w.target>w.version?(w.blocked>=w.target?" · 已回退，停用 "+w.target:" · 待更新至 "+w.target):"")+
    (w.pending?(w.state==="busy"?" · 查完後重啟":" · 等待重啟"):""):"等待公務機啟動超勤 Worker";
  const d=w?.diagnostic;
  const stages={startup:"啟動",claim:"接單",fetch:"取得班表",driver:"瀏覽器",login:"登入",base:"基準表",syncBase:"同步基準表差勤",
    sheet:"排休",members:"人員明細",statistics:"停休統計",portal:"本人差勤",notice:"公假通報",finish:"彙整"};
  const reasons={timeout:"進度逾時",exit:"程序退出",startup:"更新或啟動失敗"};
  $("workerFault").hidden=!d;
  $("workerFault").textContent=d?"最近異常 "+new Date(d.at*1000).toLocaleString("zh-TW",{timeZone:"Asia/Taipei"})+
    " · "+d.version+" · "+stages[d.stage]+(d.number?" "+d.number+" 番":"")+" · "+reasons[d.reason]+
    "（連續 "+d.failures+" 次）"+(d.rollback?" · 已停用異常版":""):"";
  if(consoleEntry)return;
  $("restartWorker").textContent=w?.state==="paused"?"恢復超勤":"重啟超勤";
  $("restartWorker").disabled=!w||w.pending||w.state==="offline";
}
async function officers(){
  const seq=++rosterVersion;
  clearTimeout(officerTimer);
  let names=[];
  const requested=month();
  let response;
  try{
    response=await api("month",{action:"leaders",month:requested});
    names=response.leaders;
    if(!Array.isArray(names))throw new Error("名單未確認");
    if(seq!==rosterVersion)return;
    if($("teamActions").disabled&&$("teamDialog").open&&reviewed&&!teamBusy){
      const job=reviewed,generation=teamSeq,target=teamTarget();
      const ticket=await api("team",{action:"read"});
      if(seq!==rosterVersion)return;
      if(generation===teamSeq&&$("teamDialog").open&&reviewed===job&&
         (!ticket.can_confirm||ticket.state!=="ready"||ticket.job!==job||
          ticket.month!==target.month||ticket.leader!==target.leader||ticket.mode!==target.mode)){
        resetTeam();
        teamRequest("read");
      }
    }
  }catch(e){
    if(seq!==rosterVersion)return;
    $("teamActions").disabled=true;
    $("officerIssue").hidden=$("teamRosterIssue").hidden=false;
    $("officerIssue").textContent="暫時無法核對幹部名單，15 秒後自動重試。";
    $("teamRosterIssue").textContent="幹部名單待核對，已保留勾選並暫停送出。15 秒後自動重試。";
    queryState();
    officerTimer=setTimeout(officers,15000);
    return;
  }
  if(seq!==rosterVersion)return;
  $("teamActions").disabled=false;
  $("officerIssue").hidden=$("teamRosterIssue").hidden=true;
  if(response){
    showWorker(response.worker);
    if(!consoleEntry&&["previewing","writing"].includes(response.teamStatus?.state))$("restartWorker").disabled=true;
    if(requested===month()&&!teamBusy&&!$("teamDialog").open)showTeamLive(response.teamStatus);
    assigned=response.daily;
    if(!working&&!$("editor").open&&requested===month()&&current.state&&
       response.current_job!==(current.job||null))reload();
  }
  const select=$("leader"), prior=select.value;
  if(JSON.stringify(names)!==select.dataset.names){
    select.dataset.names=JSON.stringify(names);
    select.replaceChildren(new Option(names.length?"請選擇":"等待公務機",""),...names.map(n=>new Option(n,n)));
    if(names.includes(prior))select.value=prior;
    else if(!prior&&names.includes(assigned))select.value=assigned;
    else if(!prior&&names.length===1)select.value=names[0];
  }
  if($("teamDialog").open&&prior!==$("leader").value){
    resetTeam();teamBusy=false;teamRequest("read");
  }
  queryState();
  officerTimer=setTimeout(officers,15000);
}
$("leader").onchange=queryState;
const data = () => current.result;
const person = () => data()?.people[selected];
const month = () => $("year").value + "-" + $("month").value;
const code = {400:"請檢查輸入的資料。新密碼至少 10 個字元，且需與管理密碼不同。",403:"密碼或權限驗證失敗，請重新解鎖。",409:"查詢狀態已改變，請確認最新資料。",429:"嘗試次數已達上限，請稍後再試。"};
function error(message="") {
  $("error").hidden = !message;
  $("error").textContent = message;
  if ($("editor").open) $("editError").textContent = message;
}
async function api(path, payload) {
  if(document.body.dataset.otRole==="viewer"&&path!=="access"&&
     !["read","leaders","books","restPlan","noticeImage","stopReport"].includes(payload.action))
    throw new Error("此帳號只可查看既有查核結果。");
  const r = await fetch((consoleEntry?"/task-entry/overtime/":"/admin/overtime/")+path, {method:"POST",cache:"no-store",
    headers:{"Content-Type":"application/json","X-Sinpo-Overtime":"1",
      ...(payload.action==="noticeUpload"?{"X-Notice-Upload":"1"}:{})},body:JSON.stringify(payload)});
  if (!r.ok) {
    if ((path==="month"||path==="team"||payload.action==="renew") && r.status===403) gate(false);
    if(r.status===423)throw new Error("本月結案中或已結案，請重新讀取月份。");
    if(["closeMonth","reopenMonth"].includes(payload.action)&&r.status===409)
      throw new Error("總表、幹部或作業狀態已變動，請重新讀取月份再確認。");
    if(path==="access"&&r.status===409)throw new Error("帳號已存在或不可變更，請確認帳號。");
    if(path==="access"&&r.status===403)throw new Error("帳號、密碼或登入權限不正確。");
    if(r.status===503)throw new Error("服務更新中或暫時無法接單，請稍後查看作業狀態。");
    if(payload.action==="rules"){
      if(r.status===409)throw new Error("查核規則或查詢狀態已變動，請重新讀取月份後再編輯。");
      if(r.status===400)throw new Error("請檢查全隊查核規則與每月上限。");
    }
    if(payload.action==="publicNote"){
      if(r.status===409)throw new Error("原始公假或備註已更新，請重新讀取月份後再編輯。");
      if(r.status===400)throw new Error("請選擇日期並填寫 160 字以內的單行備註。");
    }
    if(payload.action?.startsWith("training")){
      if(r.status===409)throw new Error("同一人訓練日期重疊，或資料已變更。請重新核對訓練與名冊。");
      if(r.status===400)throw new Error("請核對日期、參訓人員及確認依據。人工確認限本月有請假且差勤空白的日期，不含指定輪休。");
    }
    if(r.status===409&&["manualNote","manualNoteEdit","manualNoteDelete"].includes(payload.action))
      throw new Error("備註重複或資料已變動，請重新讀取月份後再操作。");
    if(r.status===409&&payload.action==="restSheet")throw new Error("無法接續讀取異動表，請確認勤務表、查詢進度與公務機狀態。");
    if(r.status===409&&path==="team"&&payload.mode==="revision")throw new Error("校正狀態、來源或操作權限未通過核對，請檢查最新結果。");
    if(r.status===409&&payload.action==="excelOnly")throw new Error("請核對所選勤務表、超勤 Worker 與總表狀態，並先結束預排或校正。");
    if(r.status===422){
      const {bookProblem:problem}=await r.json().catch(()=>({}));
      if(problem){
        if(payload.month===month()&&(!payload.name||payload.name===$("bookPick").value))blockBook(problem);
        throw Object.assign(new Error(problem+"，請檢查勤務表後重新搜尋。"),{bookProblem:problem});
      }
      throw new Error("勤務表月份、天數或名冊格式不符。");
    }
    throw new Error(code[r.status] || "無法連線至超勤服務，請稍後再試。");
  }
  return r.json();
}
let teamTimer, teamSeq=0, reviewed=null, teamBusy=false;
const teamTarget=()=>({month:month(),leader:$("leader").value,mode:$("teamMode").querySelector('[aria-pressed="true"]').value});
function resetTeam(){
  clearTimeout(teamTimer);teamSeq++;reviewed=null;
  clearChoices();
  $("teamConfirm").disabled=true;
  $("teamPreview").disabled=true;
  $("teamSending").textContent="";
  $("teamOutput").hidden=true;
  for(const id of ["teamOutput","teamState","teamError","teamTarget"])$(id).textContent="";
}
function showTeamTarget(){
  const target=teamTarget();
  $("teamTarget").textContent=target.month.replace("-"," 年 ")+" 月　"+(target.leader||"請先選擇幹部");
  $("teamConfirm").hidden=false;
  if(target.mode==="revision"){
    $("teamPreview").textContent="比對全部異常";
    $("teamConfirm").textContent="確認校正 0 筆";
    $("teamConfirm").classList.toggle("destructive",true);
    const source=!sheetOnly&&$("bookPick").value?
      "沿用當月勤務總表，重新讀取 Excel 和休息時間異動表。需要更新全隊明細時，請先按「查詢全隊」。":
      "目前僅比對預排，正式班表與休息校正需要 Excel 及全隊查核。";
    $("teamHelp").textContent=source+"比對時同步差勤。無預排快照時，只能校正明日起核對通過的上班與輪休互換。請逐日勾選，確認送出後逐日回查。公假、差勤衝突與停休用途不明只提示。";
    return;
  }
  if(target.mode==="dutyView"){
    $("teamConfirm").hidden=true;
    $("teamPreview").textContent="查詢勤務系統";
    $("teamHelp").textContent="先同步差勤，再核對勤務第一列及 08:00 請假時段，依姓名對應當月 GSheet 番號。不同步停休，也不會登打。";
    return;
  }
  if(target.mode==="sheetInitial"){
    $("teamPreview").textContent="預覽 GSheet 預排";
    $("teamConfirm").classList.toggle("destructive",false);
    $("teamConfirm").textContent="確認依 GSheet 登打";
    $("teamHelp").textContent="同步差勤後，依 GSheet 當月輪休基準表及勤務系統姓名、職稱，只補空白。上班日 08:00 起暫排 2 小時，116 年起幹部 4 小時。請核對預覽後再確認。";
    return;
  }
  if(target.mode==="sheet"){
    $("teamConfirm").hidden=true;
    $("teamPreview").textContent="讀取 GSheet";
    $("teamHelp").textContent="只查看當月輪休基準表，按姓名核對上月名冊。要登打請切換到「GSheet 預排」。";
    return;
  }
  if(target.mode==="schedule"){
    $("teamPreview").textContent="預覽班表差異";
    $("teamConfirm").classList.toggle("destructive",true);
    $("teamConfirm").textContent="確認校正 0 筆";
    $("teamHelp").textContent="同步差勤後，以 Excel 輪休基準表校正勤務系統，GSheet 歷史僅供比對。上班日依 Excel 恢復原排休息，輪休日移除衝突休息。逐日勾選後再次確認。混合假別、停休或來源不明的日期不列入。";
    return;
  }
  $("teamPreview").textContent="預覽 Excel 預排";
  $("teamConfirm").classList.toggle("destructive",false);
  $("teamConfirm").textContent="確認逐人登打";
  $("teamHelp").textContent="同步差勤後，依 Excel 輪休基準表預排全隊，只補空白，保留已登打紀錄。08:00 起暫排 2 小時，116 年起幹部 4 小時。排除實習生。";
}

function clearChoices(){
  $("revisionTools").hidden=true;
  $("cleanupList").replaceChildren();
}
const selectedIds=()=>Array.from($("cleanupList").querySelectorAll("input:checked"),box=>box.value);
$("cleanupList").onchange=()=>{
  const count=selectedIds().length;
  $("teamConfirm").disabled=!reviewed||!count;
  if(teamTarget().mode==="revision"){
    const hidden=Array.from($("cleanupList").querySelectorAll("input:checked")).filter(b=>b.parentElement.hidden).length;
    $("revisionCount").textContent="已選 "+count+" 筆"+(hidden?"（含篩選外 "+hidden+" 筆）":"");
  }
  $("teamConfirm").textContent=(["rest","schedule","revision"].includes(teamTarget().mode)?"確認校正 ":"確認刪除 ")+count+" 筆";
};
function teamLabel(r){
  const mode={revision:"智慧校正",sheetInitial:"GSheet 預排登打",dutyView:"勤務系統唯讀查詢",sheet:"GSheet 唯讀預覽",initial:"月初預排",rotation:"輪休錯誤修正",rest:"休息時間校正",schedule:"班表差異校正"}[r.mode]||"全隊校正";
  const state={confirmed:"等待超勤 Worker 接單",queued:"等待預覽",previewing:"預覽中",
    ready:"預覽有效 10 分鐘",writing:"已接單，執行中",failed:"作業未完成",done:"作業已結束，請核對結果"}[r.state]||"";
  const time=r.updated?new Date(r.updated*1000).toLocaleTimeString("zh-TW",{timeZone:"Asia/Taipei",hour12:false}):"";
  return [r.month,mode,r.count?r.count+" 筆":"",state,time].filter(Boolean).join(" · ");
}
let pendingFirstRow="";
let liveTeam=null;
function showTeamLive(r){
  liveTeam=r;
  if(r&&r.month===month()&&["initial","sheetInitial","sheet","dutyView","revision"].includes(r.mode)){
    if(["queued","previewing","confirmed","writing"].includes(r.state))pendingFirstRow=r.ref;
    if(["done","failed"].includes(r.state)&&pendingFirstRow&&pendingFirstRow===r.ref){
      pendingFirstRow="";
      if(!$("teamDialog").open)reload();
    }
  }
  const box=$("teamLive");
  box.hidden=!r||r.month!==month()||["empty","ready"].includes(r.state);
  box.textContent="";
  if(box.hidden)return;
  if(r.ref&&["done","failed"].includes(r.state)){
    const key="overtime.dismiss."+r.month;
    try{if(localStorage.getItem(key)===r.ref){box.hidden=true;return;}}catch{}
    const dismiss=el("button","清除");
    dismiss.type="button";
    dismiss.className="plain";
    dismiss.title="只清除此提示，保留作業紀錄";
    dismiss.onclick=()=>{
      box.hidden=true;
      try{localStorage.setItem(key,r.ref);}catch{}
    };
    box.append(dismiss);
  }
  if(r.canReadback&&r.count&&current?.job){
    const read=el("button","只回查原勾選項目");
    read.type="button";
    read.onclick=async()=>{
      if(!confirm(r.month+" · 僅回查原勾選的 "+r.count+" 筆，更新總表，不重新登打。"))return;
      read.disabled=true;
      await submit("selectedRest",{ref:r.ref,count:r.count,confirmed:true});
    };
    box.append(read);
  }
  if(r.recovered){
    box.classList.add("warn");
    box.append(el("strong","原登打中斷 · 已回查 "+r.count+" 筆"),
               el("div","已更新勾選日期的勤務明細，未重送登打。請核對總表與原校正目標。"));
    return;
  }
  if(r.mode==="revision"&&r.state==="failed"&&r.count&&!r.canReadback)
    box.append(el("div","請勿重送。"+(sheetOnly?"請先用「查詢勤務系統」核對第一列，時段另查勤務明細。":"請重新查詢全隊，核對原勾選日期。")));
  const waiting=r.state==="confirmed";
  const warn=r.state==="failed"||/中斷|失敗|逾時|未確認|已停止|未執行/.test(r.info||"");
  box.classList.toggle("warn",warn);
  const info=waiting?"尚未登打，請勿重送。等候超過 10 分鐘會自動逾時。":
    r.info==="公務機正在逐人登打"?"公務機已接單，等候首筆登打進度，請勿重送。":r.info||"";
  box.append(el("strong",teamLabel(r)+(warn?" · 請核對":"")));
  if(info)box.append(el("div",info.length>220?info.slice(0,220)+"… 請開啟預排與校正查看完整內容。":info));
}
// The preview belongs to the selected month, officer and workbook, not a dialog instance.
let revisionRun=null;
function sameRevision(target,book){
  return revisionRun&&revisionRun.month===target.month&&revisionRun.leader===target.leader&&revisionRun.book===book;
}
async function revisionPreview(target,book,recheck,notify){
  if(!target.leader)throw new Error("請先選擇查詢幹部");
  if(sameRevision(target,book)){
    $("teamSending").textContent=revisionRun.message;
    return revisionRun.promise;
  }
  const run=revisionRun={...target,book};
  function checkTarget(){
    if(run!==revisionRun||month()!==run.month||$("leader").value!==run.leader||sheetOnly||$("bookPick").value!==book)
      throw new Error("月份、幹部或勤務表已變更，已停止比對");
  }
  function status(message){
    checkTarget();
    run.message=message;
    notify?.(message);
    if($("teamDialog").open&&teamTarget().mode==="revision")$("teamSending").textContent=message;
  }
  const read=()=>api("month",{month:target.month,action:"read"});
  async function completed(job,timeout){
    if(!job)throw new Error("未取得查核編號");
    const until=Date.now()+timeout;
    for(;;){
      await new Promise(resolve=>setTimeout(resolve,2000));
      checkTarget();
      const report=await read();
      checkTarget();
      if(report.job!==job)throw new Error("有另一筆作業取代這次查核，請確認最新總表");
      if(report.progress)notify?.(run.message,report.progress);
      if(report.state==="done")return report;
      if(!["queued","running"].includes(report.state)||Date.now()>until)
        throw new Error(report.info||"未能確認查核結果，已停止比對");
    }
  }
  async function compare(){
    const now=new Date(Date.now()+8*3600000);
    const period=(now.getUTCFullYear()-1911)+"-"+String(now.getUTCMonth()+1).padStart(2,"0");
    if(target.month>period){
      status("正在核對調假表結單時間…");
      const source=await api("team",{...target,action:"preview",selected:[],smart:true,book,cutoffOnly:true});
      checkTarget();
      if(source.cutoffIssue)throw new Error(source.cutoffIssue);
      if(!source.useExcel)return source;
    }
    status("正在確認當月總表…");
    let report=await read();
    checkTarget();
    if(["queued","running"].includes(report.state))throw new Error("已有月份查核進行中，請等候完成");
    const saved=report.result;
    if(!(report.state==="done"||report.state==="cancelled"&&report.canPreviewSaved)||
        !report.job||report.stamp==null||saved?.month!==target.month||!saved.queried||!saved.people?.length)
      throw new Error("當月沒有可用的勤務總表，請先按「查詢全隊」，完成後再比對。");
    if(recheck){
      const matches=saved.people.filter(p=>p.name===recheck.name&&+p.number===recheck.recheckNo);
      const [person]=matches;
      if(report.job!==recheck.source||matches.length!==1||!person.personId||person.role==="分隊長"||
          !person.rest_changes?.some(r=>r[0]===recheck.day))
        throw new Error("總表或人員已變更，請重新比對。");
      status("正在回查 "+person.number+" 番勤務明細…");
      const check=await api("month",{month:target.month,action:"duty",job:report.job,index:saved.people.indexOf(person),
        personId:person.personId,syncLeader:target.leader});
      report=await completed(check.job,900000);
      checkTarget();
      if(report.result?.month!==target.month||report.stamp==null||
          !report.result.people?.some(p=>p.personId===person.personId&&p.name===person.name&&p.number===person.number))
        throw new Error("本人明細未能核對，請重新比對。");
    }
    status("沿用 "+saved.queried.replace("T"," ")+" 的勤務總表，正在讀取休息時間異動表與 Excel…");
    const fresh=await api("month",{month:target.month,action:"restSheet",job:report.job,stamp:report.stamp,book});
    await completed(fresh.job,180000);
    status("已核對休息異動表與 Excel，正在同步差勤並比對勤務…");
    return api("team",{...target,action:"preview",selected:[],smart:true,book,restJob:fresh.job});
  }
  run.promise=compare().finally(async()=>{
    if(revisionRun===run)await reload();
    if(revisionRun===run)revisionRun=null;
  });
  return run.promise;
}
async function teamRequest(action,recheck){
  if((teamBusy||$("teamActions").disabled)&&action!=="read")return;
  const target=teamTarget(), job=reviewed, seq=++teamSeq;
  clearTimeout(teamTimer);
  const selected=selectedIds();
  const selectable=target.mode==="revision";
  if(action==="confirm"&&selectable&&!selected.length)return;
  if(activity&&!activity.finished&&action!=="read")return expandActivity();
  let task=action==="read"?null:beginActivity(target.mode,true,action==="confirm");
  let ticket=job;
  clearChoices();
  reviewed=null;teamBusy=true;
  $("teamConfirm").disabled=$("teamPreview").disabled=$("teamMode").disabled=true;
  $("teamError").textContent="";
  $("teamSending").textContent=action==="confirm"?"正在送出"+(selectable?" "+selected.length+" 筆":"")+"，請稍候…":"";
  showTeamTarget();
  try{
    const book=sheetOnly?"":$("bookPick").value;
    if(selectable&&book&&(action==="preview"||action==="read"&&sameRevision(target,book))){
      const preview=await revisionPreview(target,book,recheck,(message,p)=>readActivity(task,p,message));
      ticket=preview.job;
    }else if(action!=="read"){
      const result=await api("team",{...target,action,job,selected,smart:selectable,book});
      if(result.cutoffIssue)throw new Error(result.cutoffIssue);
      ticket=result.job||job;
      if(result.overBudget){
        if(activity===task)resetActivity();
        await teamRequest("read");
        $("teamError").textContent=result.overBudget+" 番合併校正後低於本月應休時數，未送出。請減少勾選筆數。";
        return;
      }
    }
    let r=task?await followTeam(task,target,ticket):await api("team",{action:"read",activity:true});
    if(!task&&r.activity&&r.month===target.month&&seq===teamSeq&&$("teamDialog").open&&
       (["queued","previewing","confirmed","writing"].includes(r.state)||["queued","running"].includes(r.activity.follow?.state))){
      task=beginActivity(r.mode,true,["confirmed","writing","done","failed"].includes(r.state));
      r=await followTeam(task,r,r.job);
    }
    if(!r||seq!==teamSeq||!$("teamDialog").open)return;
    const busy=["queued","previewing","confirmed","writing"].includes(r.state);
    const same=r.month===target.month&&r.leader===target.leader&&r.mode===target.mode;
    showTeamLive(r);
    $("teamSending").textContent="";
    $("teamState").textContent=(!same&&!busy)||r.state==="empty"?"尚未預覽":teamLabel(r)+" · "+r.leader;
    $("teamOutput").hidden=!r.info||(!same&&!busy);
    $("teamOutput").textContent=same||busy?r.info||"":"";
    if(same&&r.plan?.length)renderPlan(r);
    if(same&&r.can_confirm&&JSON.stringify(target)===JSON.stringify(teamTarget()))reviewed=r.job;
    $("teamConfirm").disabled=!reviewed||selectable;
    if(same&&selectable&&r.smart&&(r.state==="ready"||r.state==="done"&&!r.count)){
      const raw=el("details");
      raw.append(el("summary","完整核對訊息與略過原因"),el("div",r.info||""));
      $("teamOutput").replaceChildren(el("div",r.basis||""),raw);
      $("teamOutput").hidden=false;
      $("teamPreview").textContent="重新比對";
      if(r.state==="ready"&&!r.can_confirm)
        $("teamOutput").prepend(el("div","這份比對由其他登入工作階段建立。請回原視窗操作，或按「重新比對」建立自己的預覽。"));
      else{
        revisionTools(r);
        const seen=new Set();
        for(const note of r.notes||[]){
          if(!book||!note.recheckNo||!note.source||seen.has(note.name))continue;
          seen.add(note.name);
          const button=el("button","回查 "+note.recheckNo+" 番並比對");
          button.type="button";
          button.onclick=()=>{
            if(confirm(target.month+" · "+note.recheckNo+" 番 "+note.name+"\n由幹部同步差勤，再用本人帳號回查明細。重新比對會清除勾選，不會登打。"))
              teamRequest("preview",note);
          };
          $("teamOutput").prepend(button);
        }
      }
    }
    $("teamPreview").disabled=busy||!target.leader;
    $("teamMode").disabled=busy;
    if(!busy&&same&&["done","failed"].includes(r.state)&&
       (selectable||["initial","sheetInitial","sheet","dutyView"].includes(r.mode)))reload();
    if(busy)teamTimer=setTimeout(()=>teamRequest("read"),3000);
  }catch(e){
    endActivity(task,false,e.message);
    if(seq===teamSeq){
      $("teamSending").textContent="";
      $("teamError").textContent=e.bookProblem?bookProblem:selectable&&action!=="confirm"?e.message:
        e.message+" 請關閉後重新查看狀態，勿重複送出。";
      $("teamMode").disabled=false;
      if(selectable&&action!=="confirm")$("teamPreview").disabled=!target.leader;
    }
  }finally{if(seq===teamSeq)teamBusy=false;}
}
$("teamOpen").onclick=()=>openTeam(false);
function renderPlan(r){
  const out=$("teamOutput"),groups=new Map();
  for(const [no,name,day,top,lower,target] of r.plan){
    if(!groups.has(name))groups.set(name,{no,cells:[]});
    groups.get(name).cells.push({day,top,lower,target});
  }
  const caption=el("strong",groups.size+" 人　"+r.plan.length+" 筆待預排");
  out.replaceChildren(caption);
  for(const [name,{no,cells}] of groups){
    const card=el("details"),summary=el("summary"),grid=el("div",undefined,"planDays");
    summary.append(el("strong",String(no).padStart(2,"0")+"　"+name),el("span",cells.length+" 日"));
    for(const {day,top,lower,target} of cells){
      const value=target.replace(/^\d+日\s*/,"");
      const field=el("div");
      field.append(el("small",day+" 日"),el("strong",value));
      field.title="修改前 "+(top||"空白")+" · 差勤 "+(lower||"空白");
      grid.append(field);
    }
    card.append(summary,grid);out.append(card);
  }
  const raw=el("details");
  raw.append(el("summary","完整核對訊息與略過原因"),el("div",r.info||""));
  out.append(raw);
}
function smartList(r,results){
  const rows=new Map(),key=(name,day)=>name+"|"+Number(day);
  const names=new Map(results.map(a=>[a.p.name,a.p.number]));
  function add(name,day,category,text,status="待確認",lock=false){
    const id=key(name,day),old=rows.get(id);
    if(old){
      if(old.state==="已過日期"){old.state=status;old.text=name+"　"+day+" 日　"+text;}
      if(!old.text.includes(text))old.text+=" · "+text;
      if(!old.categories.includes(category))old.categories.push(category);
      if(lock){old.token="";old.state=status;}
      return;
    }
    const title=(names.has(name)?names.get(name)+" 番 ":"")+name+(+day?"　"+day+" 日":"");
    rows.set(id,{name,day:+day,categories:[category],state:status,text:title+"　"+text});
  }
  for(const [token,v] of Object.entries(r.smart)){
    const text=r.choices[token];
    if(!text)continue;
    names.set(v.name,v.no);
    const category=v.category||({rotation:"輪休誤登",schedule:"班表差異",revision:"預排異動"})[v.kind];
    const categories=[category];
    if(v.kind==="revision"&&/連[○△]/.test(text))categories.push("內勤連假");
    else if(v.kind==="revision"&&/[△⊙]/.test(text))categories.push("假別差異");
    rows.set(key(v.name,v.day),{name:v.name,day:v.day,categories,state:"可校正",text,token,partner:v.partner,partners:v.partners||[v.partner].filter(Boolean)});
  }
  const byName=new Map();
  for(const a of results)byName.set(a.p.name,byName.has(a.p.name)?null:a);
  for(const v of r.notes||[]){
    const a=byName.get(v.name),d=Number(v.day);
    if(a&&!rows.get(key(v.name,d))?.token){
      if(v.advisory&&a.restExempt?.has(d)&&/^(公假分段休息，無一般休息原排，請由公假與訓練管理核對|缺少可比對的 Excel 休息時段|含假別、停休或混合勤務)$/.test(v.reason))continue;
      if(/^\d+日(差勤待確認|臨時請假)：/.test(v.reason)&&a.p.warnings.includes(v.reason)&&a.warnings&&!a.warnings.includes(v.reason))continue;
      if(v.reason==="跨月內勤連假待核"&&a.p.top[d-1]?.trim()&&a.p.top[d-1].trim()===a.p.lower[d-1]?.trim()
          &&!a.p.office?.errors?.[d]&&!a.p.office?.pending?.[d])continue;
      if(!d&&v.reason==="內勤連假含其他假別，請人工核對"&&a.p.office&&
          !Object.keys(a.p.office.errors||{}).length&&!Object.keys(a.p.office.pending||{}).length&&a.state==="done")continue;
    }
    const past=v.advisory&&/已過日期$/.test(v.reason);
    if(past&&rows.has(key(v.name,v.day)))continue;
    const manual=/姓名|職稱|人工|特殊假別|衝突/.test(v.reason);
    add(v.name,v.day,/休息/.test(v.reason)?"休息待核":"班表待核",v.reason+(past?"，預排無須處理":""),
      past?"已過日期":manual?"需人工核對":"待確認",!past);
  }
  for(const a of results){
    const {p}=a,name=p.name;
    for(const [day,text] of a.sourceDays)add(name,day,"來源差異",text);
    for(const [day,text] of a.leaveErrors)add(name,day,"班表差異",text);
    for(const [day,info] of a.leaveInfo)add(name,day,"實際請假",info.title+" · "+info.text,"待確認",true);
    for(const [day,v] of Object.entries(a.repayments||{})){
      if(v.label==="已補回"||a.scheduledReturns?.has(+day))continue;
      const row=rows.get(key(name,day));
      if(v.label==="未休待校正"){
        const candidate=row?.token&&r.smart[row.token];
        const single=candidate?.kind==="rest"&&candidate.category==="休息異動及補回"&&
          (!candidate.partner||candidate.partners?.length&&v.owed>0);
        add(name,day,"休息異動及補回",v.text,"待確認",!!candidate&&!single);
        continue;
      }
      const waiting=v.label==="待幹部補登";
      add(name,day,"休息異動及補回",v.text,waiting?v.label:"待確認",waiting&&!row?.partner);
    }
    for(const day of a.suggestDays){
      const h=p.office?.approvedHours?.[day];
      add(name,day,"公假轉換",p.top[day-1]+" · "+(h?"通報 "+h+" 小時":"通報待核")+"，請核對連公","待確認",true);
    }
    for(const v of a.stops)if(v.use==="用途待核")add(name,v.day,"停休用途","停休用途待核","待確認",true);
    for(const [day,text] of Object.entries(p.office?.errors||{}))add(name,day,"內勤連假",text);
    for(const [day,text] of Object.entries(p.office?.pending||{}))add(name,day,"內勤連假",text);
    for(const w of p.warnings)if(/^(歷史紀錄區|Excel輪休基準表月份)/.test(w))add(name,0,"來源差異",w);
  }
  for(const v of rows.values()){
    if(v.token&&v.partners?.some(d=>!rows.get(key(v.name,d))?.token)){
      v.token="";v.state="需人工核對";v.text+=" · 另一日有衝突";
    }
  }
  for(const v of rows.values())v.number=Number(names.get(v.name))||Infinity;
  return sortSmart([...rows.values()],"day");
}
function sortSmart(rows,order){
  return rows.sort((a,b)=>{
    const day=(a.day||Infinity)-(b.day||Infinity),number=a.number-b.number;
    return (order==="number"?number||day:day||number)||a.name.localeCompare(b.name,"zh-Hant");
  });
}
function revisionTools(r){
  const rows=smartList(r,data()&&(current.state==="done"||current.canPreviewSaved)?audits:[]);
  const list=$("cleanupList"),person=$("revisionPerson"),day=$("revisionDay"),
        type=$("revisionType"),state=$("revisionState");
  const known=new Set(rows.map(v=>v.name+"|"+v.day));
  for(const a of audits||[])for(const day of a.restExempt||[]){
    if(known.has(a.p.name+"|"+day))continue;
    rows.push({name:a.p.name,day,number:+a.p.number,categories:["休息免核"],state:"免處理",
               text:a.p.number+" 番 "+a.p.name+"　"+day+" 日　依已核實的勤務或假別免比對原排休息"});
  }
  for(const v of rows)v.tab=v.token?"ready":v.state==="已過日期"||v.state==="免處理"||
    (v.categories.length===1&&v.categories[0]==="實際請假"&&v.text.includes("臨時請假"))?"skip":"manual";
  const tabs=$("smartTabs").querySelectorAll("button");
  let active="ready";
  $("revisionTools").hidden=false;
  const smartStates=["可校正","待確認","待幹部補登","需人工核對","已過日期","免處理"];
  const count=rows.filter(v=>v.tab!=="skip").length;
  $("smartCounts").textContent=count?"待處理 "+count+" 筆 · 只有勾選並確認後才會送出":"目前無待處理項目";
  const options=(input,title,values)=>input.replaceChildren(new Option(title,""),...[...new Set(values)].map(v=>new Option(v,v)));
  options(person,"全部人員",rows.map(v=>v.name));
  options(day,"全部日期",rows.map(v=>v.day).filter(Boolean).sort((a,b)=>a-b).map(d=>d+" 日"));
  options(type,"全部類型",rows.flatMap(v=>v.categories));
  options(state,"全部狀態",smartStates);
  for(const button of tabs){
    button.textContent=({ready:"可校正",manual:"需人工核對",skip:"免處理"})[button.value]+" "+rows.filter(v=>v.tab===button.value).length;
    button.setAttribute("aria-pressed",String(button.value===active));
    button.onclick=()=>{
      active=button.value;
      for(const b of tabs)b.setAttribute("aria-pressed",String(b===button));
      state.value="";filter();
    };
  }
  for(const v of rows){
    const label=el("label"),tag=el("strong",v.state+" · "+v.categories.join("、"));
    label.className="smartRow";
    if(v.token){
      const box=document.createElement("input");
      box.type="checkbox";box.value=v.token;box.reviewItem=r.smart[v.token];
      v.box=box;
      box.onchange=()=>{
        for(const peer of rows)if(peer.box&&peer.name===v.name&&v.partners.includes(peer.day))peer.box.checked=box.checked;
      };
      label.append(box);
    }else label.classList.add("readonly");
    const body=el("span");
    body.append(tag,"　",document.createElement("br"),v.text);
    label.append(body);
    list.append(label);
    v.label=label;
  }
  function filter(){
    for(const v of rows){
      v.label.hidden=!!(v.tab!==active||(person.value&&v.name!==person.value)||(day.value&&v.day+" 日"!==day.value)||
        (type.value&&!v.categories.includes(type.value))||(state.value&&state.value!==v.state));
    }
    list.scrollTop=0;
    $("revisionAll").disabled=!rows.some(v=>v.token&&!v.label.hidden);
    list.onchange();
  }
  const sort=$("revisionSort");
  sort.onchange=()=>{
    for(const v of sortSmart(rows,sort.value))list.append(v.label);
    list.scrollTop=0;
  };
  sort.onchange();
  for(const field of [person,day,type,state])field.onchange=filter;
  $("revisionReset").onclick=()=>{person.value=day.value=type.value=state.value="";filter();};
  $("revisionAll").onclick=()=>{
    for(const box of list.querySelectorAll("label:not([hidden]) input")){
      box.checked=true;box.onchange?.();
    }
    list.onchange();
  };
  $("revisionNone").onclick=()=>{
    for(const box of list.querySelectorAll("input"))box.checked=false;
    list.onchange();
  };
  filter();
}
function setTeamSection(section){
  for(const button of $("teamSections").querySelectorAll("button"))
    button.setAttribute("aria-pressed",String(button.value===section));
  $("teamMode").hidden=section==="adjust";
  for(const group of $("teamMode").children)group.hidden=group.dataset.section!==section;
  $("planMore").open=false;
  $("planHistory").open=false;
  $("historyTitle").textContent=section==="plan"?"預排歷史快照":"校正歷史紀錄";
  $("planHistoryList").replaceChildren();
}
$("teamSections").onclick=e=>{
  const button=e.target.closest("button");
  if(!button||teamBusy||$("teamMode").disabled||button.getAttribute("aria-pressed")==="true")return;
  setTeamSection(button.value);
  const next=button.value==="plan"?$("initialMode"):
    $("teamMode").querySelector('[value="revision"]');
  next.click();
};
$("planHistory").ontoggle=async()=>{
  if(!$("planHistory").open)return;
  const period=month(),list=$("planHistoryList");
  list.textContent="讀取中…";
  try{
    const {history,corrections=[]}=await api("month",{action:"preplanHistory",month:period});
    if(period!==month()||!$("planHistory").open)return;
    if(teamTarget().mode==="revision"){
      list.textContent=corrections.length?"":"尚無智慧校正紀錄。";
      for(const entry of corrections){
        const stamp=new Date(entry.at*1000).toLocaleString("zh-TW",{timeZone:"Asia/Taipei",hour12:false});
        list.append(el("p",stamp+" · "+entry.actor+" · "+entry.result+"\n"+entry.label+"\n"+entry.source));
      }
      return;
    }
    list.textContent=history.length?"":"沒有已驗證預排快照。唯讀查詢不會建立預排紀錄。";
    for(const entry of history){
      const group=document.createElement("details");
      const stamp=new Date(entry.updated*1000).toLocaleString("zh-TW",{timeZone:"Asia/Taipei",hour12:false});
      group.append(el("summary",stamp+" · "+entry.source+" · "+(entry.mode==="revision"?"異動":"預排")+" "+entry.changed.length+" 筆"));
      const lines=[];
      for(const [no,name,top] of entry.rows){
        const previous=entry.previous[name];
        const days=entry.changed.filter(r=>r[0]===name).map(r=>r[1]);
        if(days.length)lines.push(no+" 番 "+name+"　"+days.map(d=>d+"日 "+(previous?.[d]||"空白")+" → "+top[d-1]).join("、"));
      }
      group.append(el("pre",lines.join("\n")));
      list.append(group);
    }
  }catch{if(period===month())list.textContent="快照讀取失敗，請重新展開。";}
};
function openTeam(dutyView,restore){
  if(activity&&!activity.finished)return expandActivity();
  const modes=$("teamMode"),initial=$("initialMode");
  initial.value=sheetOnly?"sheetInitial":"initial";
  $("planSource").textContent=sheetOnly?"GSheet":"Excel";
  $("planSource").title=$("planSource").textContent+" 輪休基準表";
  $("planMore").hidden=!sheetOnly;
  const resume=!dutyView&&revisionRun&&sameRevision({month:month(),leader:$("leader").value},$("bookPick").value);
  setTeamSection(resume||restore==="revision"?"adjust":"plan");
  const active=restore?Array.from(modes.querySelectorAll("button")).find(b=>b.value===restore)||initial:
    resume?modes.querySelector('[value="revision"]'):dutyView?$("dutyViewMode"):initial;
  for(const button of modes.querySelectorAll("button"))button.setAttribute("aria-pressed",String(button===active));
  $("teamDialog").showModal();
  teamRequest(dutyView?"preview":"read");
}
$("teamMode").onclick=event=>{
  const button=event.target.closest("button");
  if(!button||teamBusy||$("teamMode").disabled||button.getAttribute("aria-pressed")==="true")return;
  $("planMore").open=button.value==="sheet";
  for(const option of $("teamMode").querySelectorAll("button"))option.setAttribute("aria-pressed",String(option===button));
  resetTeam();
  teamRequest("read");
};
$("teamClose").onclick=()=>$("teamDialog").close();
$("teamDialog").onclose=()=>{resetTeam();teamBusy=false;};
$("teamPreview").onclick=()=>teamRequest("preview");
$("teamConfirm").onclick=()=>{
  if(!reviewed)return;
  if(teamTarget().mode==="sheetInitial"){
    const {month,leader}=teamTarget();
    if(!leader||!confirm(month+" 月初預排 · "+leader+"\n來源：GSheet 當月輪休基準表\n\n將逐人補登勤務系統空白欄位，確定執行？"))return;
  }
  if(teamTarget().mode==="initial"){
    const {month,leader}=teamTarget(), book=$("bookPick").value;
    if(!book||!leader||!confirm(month+" 月初預排 · "+leader+"\nExcel："+book+"\n\n將依預覽逐人補登空白欄位，確定執行？"))return;
  }
  if(["schedule","revision"].includes(teamTarget().mode)){
    const boxes=Array.from($("cleanupList").querySelectorAll("input:checked"));
    const changes=boxes.map(box=>box.parentElement.textContent);
    const totals=new Map();
    for(const box of boxes){
      const v=box.reviewItem;
      if(!v)continue;
      const t=totals.get(v.name)||{rest:0,known:true};
      if(v.kind==="rest"&&Number.isInteger(v.old)&&Array.isArray(v.hours))t.rest+=v.hours.length-v.old;
      else t.known=false;
      totals.set(v.name,t);
    }
    for(const [name,t] of totals){
      const p=audits.find(a=>a.p.name===name)?.p;
      const show=(n,h)=>Number.isFinite(n)?n+" → "+(n+h):"待核";
      changes.push(!p||!t.known?name+"　班別有異動，工時須回查":name+"　試算（小時）　休息 "+show(p.rest_total,t.rest)+
        "　服勤 "+show(p.duty_hours,-t.rest)+"　超勤 "+show(p.overtime_hours,-t.rest));
    }
    if(!changes.length||!confirm(teamTarget().month+(teamTarget().mode==="revision"?" 智慧校正 · ":" 班表差異校正 · ")+boxes.length+" 筆\n\n"+
        changes.join("\n")+"\n\n將修改勤務系統並逐筆回查。確定送出？"))return;
  }
  teamRequest("confirm");
};
function gate(initial) {
  resetActivity();
  $("otViewport").content="width=device-width, initial-scale=1";
  account=null;delete document.body.dataset.otRole;
  $("operationOpen").hidden=true;
  closeOperations();
  $("accountButton").hidden=true;$("accountButton").textContent="";
  $("annotation").close();
  $("manualNote").close();$("manualNoteForm").reset();
  $("accountDialog").close();clearAccount();
  clearBooks();
  resetTeam();$("teamDialog").close();
  $("restReason").close();$("repay").close();
  showTeamLive(null);
  version++;
  clearTimeout(timer);
  clearTimeout(expiry);clearTimeout(renewTimer);idleGeneration++;
  $("idleWarning").close();
  clearTimeout(officerTimer);rosterVersion++;exportText="";
  assigned="";$("dailyState").textContent="";
  $("leader").replaceChildren();delete $("leader").dataset.names;
  $("teamActions").disabled=false;
  $("officerIssue").hidden=$("teamRosterIssue").hidden=true;
  clearStopReport();
  $("preview").replaceChildren();$("destination").textContent="";
  clearLive();
  renderDutySummary(null);
  current={}; $("editor").close(); $("workspace").hidden=true; $("logout").hidden=true;$("automation").hidden=$("workerBadge").hidden=true;$("moreQuery").open=$("bookMenu").open=$("schedule").open=false;
  for(const id of ["list","days","warnings","progressCount","percent","cutoff","name","role","summary","status","pairs","candidates","metrics","resultCount","reportTitle","time","editTitle"]) $(id).replaceChildren();
  audits=[];$("business").replaceChildren();$("progressBar").value=0;
  $("search").value=""; tab="1"; $("gate").reset();
  if($("supplement").open)$("supplement").close();
  if($("noticeDialog").open)$("noticeDialog").close();
  $("noticeContent").replaceChildren();
  setup=!consoleEntry&&initial;
  $("gate").hidden=false;
  if(!consoleEntry)$("adminGroup").hidden=$("confirmGroup").hidden=!setup;
  if(!consoleEntry)$("admin").required=$("confirm").required=setup;
  $("password").autocomplete=setup?"new-password":"current-password";
  $("gateHint").textContent=consoleEntry&&!configured?"尚未設定超勤帳號，請洽主承辦人。":setup?"輸入主承辦帳號及後台管理密碼，設定至少 10 個字元的超勤密碼。":"請使用個人超勤帳號登入。";
  $("passLabel").textContent=setup?"新的承辦密碼":"密碼";
  $("unlock").textContent=setup?"設定並登入":"登入";
  if(!consoleEntry)$("switch").hidden=!configured;
  if(!consoleEntry)$("switch").textContent=setup?"返回登入":"重設主承辦密碼";
  $("username").focus();
}
let renewTimer, renewing, idleGeneration=0, lastRenewal=0, deadline=0;
function armIdle(seconds){
  clearTimeout(expiry);
  deadline=Date.now()+seconds*1000;
  if(seconds<=0)return gate(false);
  if(seconds<=300){
    if(!$("idleWarning").open)$("idleWarning").showModal();
    expiry=setTimeout(()=>gate(false),seconds*1000);
  }else{
    $("idleWarning").close();
    $("idleError").hidden=true;
    expiry=setTimeout(checkIdle,(seconds-300)*1000);
  }
}
async function checkIdle(){
  const generation=idleGeneration;
  armIdle(Math.min(300,(deadline-Date.now())/1000));
  if(generation!==idleGeneration)return;
  const warningDeadline=deadline;
  try{
    const status=await api("access",{action:"status"});
    if(generation===idleGeneration && deadline===warningDeadline && !renewing)
      armIdle(status.remaining||0);
  }catch{
    // Keep the original lock timer when the status check is offline.
  }
}
function renewIdle(){
  clearTimeout(renewTimer);
  if(renewing||$("workspace").hidden)return;
  if(Date.now()>=deadline)return gate(false);
  const generation=idleGeneration;
  $("stay").disabled=true;
  renewing=api("access",{action:"renew"}).then(r=>{
    if(generation!==idleGeneration)return;
    lastRenewal=Date.now();
    armIdle(r.remaining);
  }).catch(()=>{
    $("idleError").textContent="無法延長登入，請確認網路後再試。";
    $("idleError").hidden=false;
  }).finally(()=>{renewing=null;$("stay").disabled=false;});
}
function activeInput(e){
  if(!e.isTrusted||$("workspace").hidden||$("idleWarning").open||e.target.closest?.("#logout"))return;
  clearTimeout(renewTimer);
  const wait=lastRenewal+30000-Date.now();
  if(wait<=0)renewIdle();
  else renewTimer=setTimeout(renewIdle,wait);
}
for(const event of ["pointerdown","keydown","wheel","touchstart","input","click"])
  document.addEventListener(event,activeInput,{capture:true,passive:true});
$("idleWarning").oncancel=e=>e.preventDefault();
$("stay").onclick=renewIdle;
$("idleLogout").onclick=lock;
async function lock(){
  gate(false);
  $("unlock").disabled=true;
  try {await renewing;await api("access",{action:"lock"});} catch(e){error(e.message);}
  finally{$("unlock").disabled=false;}
}
let account=null,accountBusy=false;
const roleLabel={owner:"主承辦人",operator:"承辦操作",viewer:"只讀"};
function clearAccount(){
  $("changeForm").reset();
  $("userForm")?.reset();
  if($("userForm"))$("userForm").hidden=true;
  $("accountRows")?.replaceChildren();
  $("accountMessage").textContent=$("accountIdentity").textContent="";
}
function accountStatus(text){
  $("accountMessage").textContent=text;
}
async function showAccounts(){
  const signed=account;
  const {users}=await api("access",{action:"users"});
  if(account!==signed||!$("accountDialog").open)return;
  $("accountRows").replaceChildren(...users.map(user=>{
    const row=el("div"),name=el("strong",user.username);
    name.append(el("small",roleLabel[user.role]+" · "+(!user.enabled?"已停用":user.temporary?"待改密碼":"使用中")));
    const edit=el("button",user.enabled?"重設密碼與權限":"重新啟用");
    edit.onclick=()=>userEditor(user);
    row.append(name,edit);
    if(user.enabled){
      const disable=el("button","停用");
      disable.onclick=()=>{
        if(confirm("停用 "+user.username+" 並登出該帳號的所有裝置？"))
          updateUser({action:"disableUser",username:user.username});
      };
      row.append(disable);
    }
    return row;
  }));
}
function openAccounts(){
  clearAccount();
  $("accountIdentity").textContent=account.username+" · "+roleLabel[account.role];
  $("accountClose").textContent=account.temporary?"登出":"關閉";
  $("changeTitle").textContent=account.temporary?"首次登入，請變更臨時密碼":"變更我的密碼";
  const manage=account.role==="owner"&&!consoleEntry;
  if($("userAdmin"))$("userAdmin").hidden=!manage;
  $("accountDialog").showModal();
  if(account.temporary)$("currentPassword").focus();
  if(manage)showAccounts().catch(e=>accountStatus(e.message));
}
function userEditor(user){
  $("userForm").reset();$("userForm").hidden=false;
  $("userLogin").readOnly=!!user;
  $("userLogin").value=user?.username||"";
  $("userRole").value=user?.role||"viewer";
  $("userTitle").textContent=user?"重設副帳號並撤銷舊登入":"新增副承辦人";
  $("saveUser").textContent=user?"重設並啟用":"建立帳號";
  accountStatus("");
  $(user?"userPassword":"userLogin").focus();
}
async function updateUser(payload){
  if(accountBusy)return;
  accountBusy=true;
  try{
    await api("access",payload);
    $("userForm").reset();$("userForm").hidden=true;
    await showAccounts();
    accountStatus(payload.username+(payload.action==="disableUser"?" 已停用。":" 已啟用，首次登入須改密碼。"));
  }catch(e){accountStatus(e.message);}
  finally{accountBusy=false;}
}
if(!consoleEntry){
  $("newUser").onclick=()=>userEditor();
  $("cancelUser").onclick=()=>{$("userForm").reset();$("userForm").hidden=true;};
  $("userForm").onsubmit=e=>{
    e.preventDefault();
    const password=$("userPassword").value,username=$("userLogin").value.trim();
    if(password!==$("repeatTemporary").value)return accountStatus("兩次臨時密碼不同。");
    const reset=$("userLogin").readOnly;
    if(reset&&!confirm("重設並啟用 "+username+"？原密碼和現有登入將失效。"))return;
    updateUser({action:reset?"resetUser":"createUser",username,password,role:$("userRole").value});
  };
}
$("accountButton").onclick=openAccounts;
$("accountClose").onclick=()=>account?.temporary?lock():$("accountDialog").close();
$("accountDialog").oncancel=e=>{if(account?.temporary){e.preventDefault();lock();}};
$("accountDialog").onclose=clearAccount;
$("changeForm").onsubmit=async e=>{
  e.preventDefault();
  if(accountBusy)return;
  const password=$("nextPassword").value,current=$("currentPassword").value;
  if(password!==$("repeatPassword").value)return accountStatus("兩次新密碼不同。");
  if(password===current)return accountStatus("新密碼必須與目前密碼不同。");
  accountBusy=true;
  const generation=idleGeneration;
  try{
    await renewing;
    if(generation!==idleGeneration)return;
    const session=await api("access",{action:"changePassword",password,current});
    if(generation!==idleGeneration)return;
    if(account.temporary){$("accountDialog").close();enter(session);}
    else{$("changeForm").reset();armIdle(session.remaining);accountStatus("密碼已變更，其他裝置已登出。");}
  }catch(e){accountStatus(e.message);}
  finally{accountBusy=false;}
};
function enter(session){
  account=session;
  document.body.dataset.otRole=session.role;
  $("gate").reset();$("gate").hidden=true;
  armIdle(session.remaining||0);
  if(session.temporary){$("otViewport").content="width=device-width, initial-scale=1";openAccounts();return;}
  $("otViewport").content="width=1440";
  $("workspace").hidden=false;$("logout").hidden=false;
  $("accountButton").hidden=false;
  $("operationOpen").hidden=session.role==="viewer";
  $("accountButton").textContent=session.username+" · "+(session.role==="owner"&&!consoleEntry?"帳號管理":roleLabel[session.role]);
  $("accountButton").title="帳號設定與變更密碼";
  openMonth();officers();
}
$("logout").onclick=lock;
if(consoleEntry)document.querySelector(".brand").onclick=async event=>{
  event.preventDefault();
  if(!$("workspace").hidden)await lock();
  location.replace("/task-entry");
};
if(!consoleEntry)$("switch").onclick=()=>{error();gate(!setup);};
$("gate").onsubmit=async e=>{
  e.preventDefault();error();
  if (setup && $("password").value!==$("confirm").value) return error("兩次新密碼不同。");
  $("unlock").disabled=true;
  try {
    const session=await api("access",{action:setup?"setup":"login",username:$("username").value.trim(),password:$("password").value,admin:$("admin")?.value});
    configured=true;enter(session);
  }catch(e){error(e.message);}
  finally{$("unlock").disabled=false;}
};
const today=new Date();
for(let y=today.getUTCFullYear()-1911+1;y>=100;y--) $("year").add(new Option(y+" 年",y,false,y===today.getUTCFullYear()-1911));
for(let m=1;m<=12;m++) $("month").add(new Option(m+" 月",String(m).padStart(2,"0"),false,m===today.getUTCMonth()+1));
$("year").onchange=$("month").onchange=openMonth;
const liveSteps=[
  ["fetch","勤務表"],["driver","瀏覽器"],["login","登入"],["base","基準表"],["sheet","排休"],
  ["members","人員明細"],["statistics","停休統計"],["portal","本人差勤"],["notice","公假通報"],["finish","彙整"]
];
const progressClock=new Intl.DateTimeFormat("zh-TW",{
  hour12:false,timeZone:"Asia/Taipei",hour:"numeric",minute:"numeric",second:"numeric"
});
function progressTimeLabel(p,queued,failed,index){
  const seconds=Math.max(0,(failed?p.ended:p.now)-p.started);
  const time=progressClock.format(new Date(p.changed*1000));
  return (queued?"已等待 ":"耗時 ")+Math.floor(seconds/60)+" 分 "+seconds%60+
    " 秒　"+(queued?"排隊時間 ":index<0?"接單時間 ":"最後進展 ")+time;
}
function clearLive(){
  $("queryLive").hidden=true;
  for(const id of ["liveTitle","liveTime","liveSteps","liveWarning"])$(id).replaceChildren();
  $("resultCaption").textContent="全隊檢核完成度";
}
function liveProgress(row){
  monthActivity(row);
  clearLive();
  const p=row.progress;
  if(!p||!["queued","running","failed"].includes(row.state))return;
  const queued=row.state==="queued", failed=row.state==="failed";
  if(failed&&p.code==="legacy")return;
  $("queryLive").hidden=false;
  if(row.result)$("resultCaption").textContent="上次結果 · 檢核完成度";
  const stage=p.code==="syncBase"?"base":p.code;
  const index=liveSteps.findIndex(([code])=>code===stage);
  const at=p.code==="syncBase"?"同步基準表差勤":index<0?(queued?"等待接單":"等待首筆進度"):liveSteps[index][1];
  const unit=p.code==="notice"?" 個月份":" 人";
  const count=p.total?"　已處理 "+p.count+" / "+p.total+unit:"";
  const title=p.readback?(p.retry?"重新回查":"更新總表")+" · "+p.members+" 人 "+p.readback+" 筆 · ":"本次查詢 · ";
  $("liveTitle").textContent=(failed?"停止於 ":title)+at+count+
    (p.number?"　"+(failed?"最後 ":"正在查 ")+p.number+" 番":"");
  $("liveTime").textContent=progressTimeLabel(p,queued,failed,index);
  for(const [i,[,label]] of liveSteps.entries()){
    const step=el("li",label);
    if(i===index)step.setAttribute("aria-current","step");
    $("liveSteps").append(step);
  }
  $("liveWarning").hidden=failed||!p.stalled;
  if(!failed&&p.stalled)$("liveWarning").textContent=p.readback?
    "仍在等待總表回查，已登打的項目不會重送。":queued?
    "超過 90 秒未接單，請查看每日更新面板的超勤 Worker 狀態。":
    "已有 "+Math.max(0,p.now-p.changed)+" 秒沒有新進度。系統仍在等候，請勿重複送出。";
}
function openMonth(){
  resetActivity();
  clearLive();showTeamLive(null);
  $("business").value="all";audits=[];exportText="";
  clearStopReport();
  current={};selected=0;filter="all";tab=lastReport="1";$("search").value="";$("editor").close();error();
  renderDutySummary(null);
  $("results").hidden=$("empty").hidden=true;placeTools();$("status").textContent="讀取查詢狀態…";
  $("query").disabled=true; $("cancel").hidden=true;$("time").textContent="每月勤務查核";
  clearBooks();filingState();reload(false,true);
}
async function refreshPreviewSources(){
  const report=current.dutyPreview,period=month(),seq=version,selection=bookSeq;
  if(!report||data()||bookBusy||document.body.dataset.otRole==="viewer"||
     ["queued","running"].includes(current.state))return;
  const active=()=>seq===version&&period===month()&&selection===bookSeq&&current.dutyPreview===report;
  const show=(value,status)=>renderDutySummary({...value,sourceStatus:status});
  show(report,"正在核對當月 Excel 與 GSheet，暫時顯示上次預覽…");
  try{
    let request;
    for(let i=0;i<50&&active();i++){
      const result=await api("month",{month:period,action:"previewSources",updated:report.updated,request});
      if(!active())return;
      if(result.preview)show(result.preview,result.excel+" · "+result.sheet);
      if(!result.pending)return;
      request=result.request;
      await new Promise(resolve=>setTimeout(resolve,2000));
    }
  }catch{}
  if(active())show(report,"本次班表未能核對，保留上次預覽。請重新搜尋勤務表。");
}
function renderDutySummary(report){
  const box=$("dutySummary");
  box.replaceChildren();
  box.hidden=!report;
  if(!report)return;
  const {people,source,red,missing,referenceAt,referenceStale}=report;
  const basis=referenceStale&&source?"上次 "+source:source;
  const period=month(),[year,m]=period.split("-").map(Number);
  const stamp=new Date(report.updated*1000).toLocaleString("zh-TW",{timeZone:"Asia/Taipei",month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false});
  const records=people.map(p=>{
    const notes=new Map(),days=new Set();
    function note(text,d){
      if(!notes.has(text))notes.set(text,[]);
      if(d){notes.get(text).push(d);days.add(d);}
    }
    if(source&&!p.matched)note("姓名待核");
    if(p.sheetMissing)note("GSheet 名冊缺少此人");
    if(!p.top.some(Boolean))note("全月空白");
    p.top.forEach((v,i)=>{
      if(p.warnings[i+1])note(p.warnings[i+1],i+1);
      if(p.sheetDifferences?.[i+1])note("與 Excel 不同，GSheet 排 "+p.sheetDifferences[i+1],i+1);
      if(p.differences[i+1])note(basis+" 排 "+p.differences[i+1],i+1);
    });
    const reminders=new Map();
    for(const [key,leave] of Object.entries(p.resubmit||{})){
      const day=Number(key),prior=day===1?"上月末日":(day-1)+" 日";
      reminders.set(day,"停休需重送假表｜"+prior+"上班 → "+day+" 日"+leave);
    }
    return {p,notes,days,reminders};
  });
  for(const name of missing){
    const no=report.missingNumbers?.[name];
    records.push({p:{name,number:no},missing:true,notes:new Map([["未取得勤務第一列",[]]])});
  }
  if(missing.length)records.sort((a,b)=>(a.p.number??1000)-(b.p.number??1000));
  const flagged=records.filter(v=>v.notes.size),head=el("div",undefined,"dutyHeader");
  const intro=el("div"),title=el("h2",year+" 年 "+m+" 月　預排預覽");
  title.append(el("span",source==="Excel"?basis+" 正式班表":source?basis+" 暫排":"尚無基準表","sourcePill"));
  intro.append(title,el("small","勤務第一列 · "+stamp+" 回查　｜　前一天上班、當天 08:00 起請假時提醒，不列入待核對"));
  if(report.sourceStatus)intro.append(el("div",report.sourceStatus,"dutySources"));
  if(report.sheetExtra?.length)intro.append(el("div","僅 GSheet 名冊列出 "+report.sheetExtra.join("、"),"opWarn"));
  const controls=el("div",undefined,"dutySegment");
  const all=el("button","全隊 "+records.length),alert=el("button","待核對 "+flagged.length);
  const reminded=records.filter(v=>v.reminders?.size),unchecked=people.filter(p=>p.resubmit==null||p.leaveIncomplete);
  const stop=el("button","停休重送 "+(unchecked.length&&!reminded.length?"待查":reminded.length+" 人"),"dutyStop");
  controls.append(all,alert,stop);head.append(intro,controls);box.append(head);
  if(unchecked.length)box.append(el("p",unchecked.length+" 人缺少請假時段，請重新「查詢勤務系統」以核對停休重送提醒。","dutyHint"));
  if(people.some(p=>p.previousUnknown))box.append(el("p","缺少上月末日勤務，部分 1 日請假無法判斷是否需重送。","dutyHint"));
  if(!red)box.append(el("p","缺少辦公日曆，內勤連假待核。","opWarn"));
  if(referenceStale){
    const when=referenceAt?new Date(referenceAt*1000).toLocaleString("zh-TW",{timeZone:"Asia/Taipei",hour12:false}):"時間未知";
    box.append(el("p",source?"本次班表未能核對，暫用上次資料（"+when+"）比對。請重新讀取後再判斷差異。":
      "本次 GSheet 基準未能核對，僅顯示勤務資料。","opWarn"));
  }
  const scroll=el("div",undefined,"dutyScroll"),table=el("table"),tr=el("tr"),thead=el("thead"),body=el("tbody");
  table.setAttribute("aria-label",period+" 勤務第一列");
  tr.append(reportHeader());
  const length=people[0]?.top.length||0;
  for(let i=1;i<=length;i++){
    const dow=new Date(year+1911,m-1,i).getDay();
    const h=el("th",String(i),red?.includes(i)?"holiday":"");
    h.scope="col";h.append(el("small","日一二三四五六"[dow]));tr.append(h);
  }
  thead.append(tr);table.append(thead,body);scroll.append(table);box.append(scroll);
  const legend=el("div",undefined,"dutyLegend");
  for(const [key,text] of [["work","休息"],["off","輪休"],["leave","請假"],["check","需核對"],["resubmit","停休需重送假表"]])
    legend.append(el("span",text,key));
  legend.append(el("small","點選姓名或標示日期查看原因"));
  box.append(legend);
  function populate(active){
    for(const button of [all,alert,stop])button.setAttribute("aria-pressed",String(button===active));
    body.replaceChildren();
    const visible=active===stop?reminded:active===alert?flagged:records;
    for(const {p,notes,days,reminders,missing:absent} of visible){
      const expandable=!absent&&(notes.size||reminders.size);
      const row=el("tr"),name=el("th"),label=el(expandable?"button":"span",undefined,"dutyName");
      name.scope="row";
      label.append(el("b",memberNumber(p)),el("strong",p.name));
      name.append(label);row.append(name);body.append(row);
      if(absent){
        const cell=el("td",basis+" 名冊有列，未取得勤務第一列，請核對姓名與職稱。","opWarn");
        cell.colSpan=length;
        row.append(cell);
        continue;
      }
      if(expandable){
        const extra=el("tr"),td=el("td"),content=el("div",undefined,"dutyReasons");
        td.colSpan=length+1;td.append(content);extra.append(td);body.append(extra);
        for(const [text,dates] of notes)content.append(el("span",(dates.length?dates.join("、")+" 日　":"")+text));
        for(const text of reminders.values())content.append(el("span",text,"resubmit"));
        if(!notes.size)content.classList.add("stopOnly");
        if(notes.size)label.append(el("i",String(days.size||"!")));
        const expand=open=>{extra.hidden=!open;label.setAttribute("aria-expanded",String(open));};
        label.onclick=()=>expand(extra.hidden);
        expand(active!==all);
      }
      p.top.forEach((v,i)=>{
        const d=i+1,cell=el("td"),problem=days.has(d),reminder=reminders.get(d);
        const pill=el(problem||reminder?"button":"span",v||"·",problem?"check":/^[○⊙]|^連○/.test(v)?"off":/^休/.test(v)?"work":"leave");
        if(reminder)pill.classList.add("resubmit");
        pill.title=[p.name+" "+d+" 日",v||"空白",reminder,p.warnings[d],p.sheetDifferences?.[d]?"GSheet 排 "+p.sheetDifferences[d]:"",p.differences[d]?basis+" 排 "+p.differences[d]:""].filter(Boolean).join(" · ");
        if(problem||reminder){pill.setAttribute("aria-label",pill.title);pill.onclick=()=>label.click();}
        if(v.length>2)pill.classList.add("longCode");
        cell.append(pill);row.append(cell);
      });
    }
    if(!body.childElementCount){
      const empty=unchecked.length||people.some(p=>p.previousUnknown)?"資料尚未齊全，目前沒有已確認的提醒":"目前無停休重送提醒";
      const row=el("tr"),cell=el("td",active===stop?empty:active===alert?"目前無待核對項目":"沒有可顯示的勤務資料");
      cell.colSpan=length+1;row.append(cell);body.append(row);
    }
  }
  for(const button of [all,alert,stop])button.onclick=()=>populate(button);
  populate(all);
}

async function reload(poll=false,initial=false){
  const seq=++version;
  clearTimeout(timer);
  try{
    const knownReport=poll===true ? current.reportTag||"" : "";
    const next=await api("month",{month:month(),action:"read",knownReport});
    if(seq!==version)return;
    if(next.progressOnly&&(!knownReport||knownReport!==next.reportTag||
        current.job!==next.job||current.state!==next.state)){
      if(!knownReport)throw new Error("進度資料不完整，請重新讀取月份。");
      return reload();
    }
    if(next.progressOnly||(poll===true&&sameBusyReport(current,next))){
      current.progress=next.progress;
      liveProgress(current);
      timer=setTimeout(()=>reload(true),2500);
      return;
    }
    if(current.job!==next.job||current.stamp!==next.stamp)restCache=null;
    const focus=current.result?.people?.[selected];
    if(focus?.personId&&next.result){
      const index=next.result.people.findIndex(p=>p.personId===focus.personId&&p.name===focus.name);
      if(index<0){selected=0;tab=lastReport;}
      else selected=index;
    }
    const wasLocked=filingLocked();
    current=next;
    if(filingLocked()){
      clearBooks();
      restCache=current.frozenRest||null;
    }else if(initial||wasLocked)books();
    liveProgress(current);
    const busy=["queued","running"].includes(current.state);
    $("empty").querySelector("h2").textContent=current.state==="invalid"?"已隱藏舊查詢結果":"這個月尚未查詢";
    $("status").textContent=(current.info||"")+(data() && current.state!=="done"?" · 下方保留上次成功結果":"");
    $("state").classList.toggle("busy",busy);
    $("cancel").hidden=!busy;
    queryState();
    $("transfer").disabled=busy||!data();
    renderDutySummary(current.dutyPreview);
    if(!filingLocked()&&current.dutyPreview&&!poll)refreshPreviewSources();
    $("empty").hidden=!!data()||busy||!!current.dutyPreview;
    $("results").hidden=!data();placeTools();
    if(data()){
      $("time").textContent="勤務資料查詢於 "+data().queried.replace("T"," ")+
        (Number.isInteger(next.seconds)?" · 耗時 "+Math.floor(next.seconds/60)+" 分 "+next.seconds%60+" 秒":"");
      if(selected>=data().people.length)selected=0;
      overview();
    }
    if(busy||["queued","running"].includes(current.closure?.state))timer=setTimeout(()=>reload(true),2500);
  }catch(e){if(seq===version){error(e.message);$("query").disabled=true;$("status").textContent="讀取失敗，進度暫停更新";
    if(activity&&!activity.team&&!activity.finished&&activity.accepted){
      activity.network="進度暫時無法讀取，正在重新連線，請勿重複送出。";
      tickActivity();timer=setTimeout(reload,5000);
    }else if(["running","queued"].includes(current.state))timer=setTimeout(reload,5000);}}
}
async function submit(action,fields={}){
  if(working)return;
  if(activity&&!activity.finished&&(activity.team||action!=="cancel"))return expandActivity();
  if(action==="cancel"&&activity&&!activity.team)resetActivity();
  const task=taskTitles[action]?beginActivity(action):null;
  if(task)task.previous=current.job;
  working=true;queryState();error();clearTimeout(timer);
  const seq=++version;
  $("year").disabled=$("month").disabled=true;
  try{
    const index=fields.index??selected;
    const identity=["verify","duty","review","signed","travelReview"].includes(action)?
      {index,personId:data().people[index].personId}:{};
    const response=await api("month",{action,month:month(),...identity,job:current.job,...(action==="query"?{leader:$("leader").value}:{}),...fields});
    if(task){task.job=response.job;task.accepted=true;}
    if(seq===version){$("editor").close();await reload();
      if(response.saved)$("status").textContent="已儲存全隊查核規則。";}
  }catch(e){endActivity(task,false,e.message);error(e.message);if(seq===version&&!$("editor").open)await reload();}
  finally{working=false;queryState();$("year").disabled=$("month").disabled=!!activity&&!activity.finished;}
}
for(const id of ["query","missing","duty","verify"])$(id).onclick=()=>{
  const period=$("year").value+" 年 "+Number($("month").value)+" 月";
  let target="全隊 · 會使用本人帳號補查缺漏資料";
  if(id==="query"&&sheetOnly){
    if(confirm(period+" · "+$("leader").value+"\n先同步差勤，再查詢全隊勤務基準表與請假時段。不同步停休，不登打。確定查詢？"))openTeam(true);
    return;
  }
  if(id==="query"){
    target="查詢幹部："+$("leader").value+"\n先同步差勤再讀取基準表。符合日期時另同步全隊停補休時數。";
  }else if(id==="duty"||id==="verify"){
    const person=data().people[selected];
    target=(person.number?person.number+" 番 · ":"")+person.name+"（使用本人帳號）";
    if(id==="duty")target+="\n由幹部「"+$("leader").value+"」同步差勤，再用本人帳號讀取明細。";
  }
  if(confirm("確定要"+$(id).textContent+"？\n"+period+" · "+target))submit(id,id==="duty"?{syncLeader:$("leader").value}:{});
};
$("cancel").onclick=()=>submit("cancel");
let audits=[],through=0;
const states={all:"全部人員",error:"登打錯誤",review:"尚待處理",correct:"待執行校正",future:"待勤務日確認",done:"已完成"};
function futureNotes(row){
  const later=row.later.filter(s=>!s.startsWith("月休息缺 "));
  if(row.state==="future")return later.filter(s=>s!==states.future);
  return later.map(s=>s===states.future?s:states.future+" · "+s);
}
const business={
  all:["全部業務",()=>true],public:["公假紀錄",r=>r.leave.length],
  notices:["公假通報待確認",r=>r.evidence.some(e=>!["符合","訓練已登記"].includes(e.ref.state))],
  stops:["停休紀錄",r=>r.stops.length],pending:["停休用途待查",r=>r.pending],
  repayment:["待幹部補登",r=>Object.values(r.repayments).some(v=>v.label==="待幹部補登")],
  gaps:["休息時數不足",r=>r.restIssue],monthly:["月輪休異常",r=>r.monthIssue&&(!r.open||r.monthly>r.quota)]
};
const abnormal=r=>r.state==="error"||r.state==="review"||r.state==="correct";

function matchesStatus(r,key){
  return key==="all" || (key==="issues"?abnormal(r):key==="shortage"?!!r.shortage:key===r.state);
}
function overview(){
  const {people}=data(),end=people[0].top.length;
  loadRest();
  ({through,audits}=monthlyAudit(data(),restCache?.plans,current.publicReasons,current.restReasons,
    current.limits,restCache&&!restCache.failed&&!restCache.plans,restCache?.pendingRest));
  filingState();
  const done=audits.filter(r=>r.state==="done").length, total=people.length;
  $("progressCount").textContent=done+" / "+total+" 人";
  $("progressBar").max=total;
  $("progressBar").value=done;
  $("percent").textContent=Math.floor(done/total*100)+"%";
  $("cutoff").textContent=through===end?"整月查核":through?"查核至 "+Number($("month").value)+" 月 "+through+" 日":"查核月份尚未開始";
  const cards={all:"group",done:"ok",review:"clock",error:"error",correct:"moon",future:"calendar"};
  $("metrics").replaceChildren(...Object.entries(cards).map(([key,icon])=>{
    const label=key==="shortage"?"休息不足":key==="all"?"全隊人員":states[key];
    const btn=el("button");
    btn.dataset.filter=key;btn.className=key;
    const count=audits.filter(r=>matchesStatus(r,key)).length;
    const glyph=el("span"),caption=el("span");
    glyph.className="ic";
    const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
    const use=document.createElementNS(svg.namespaceURI,"use");
    use.setAttribute("href",icon==="calendar"?"#calendar":"#ot-"+icon);
    svg.append(use);glyph.append(svg);
    caption.append(el("small",label),el("strong",String(count).padStart(2,"0")));
    btn.append(glyph,caption);
    btn.onclick=()=>{filter=key;applyFilter();};
    return btn;
  }));
  const choice=$("business").value||"all";
  $("business").replaceChildren(...Object.entries(business).map(([key,[label]])=>new Option(label,key)));
  $("business").value=choice;
  showPage();
}

function mark(id,key,value){
  for(const btn of $(id).querySelectorAll("button"))btn.setAttribute("aria-pressed",String(btn.dataset[key]===value));
}
function leaveTimeText(p,d){
  const manual=p.leaveTimes?.[d];
  const prefix=manual?.text&&!manual.official.length?"手動 ":"";
  return prefix+(p.public_leave?.[d]?.join("、")||"未提供時段");
}
function editAnnotation(cell,p,item,stop=false,leave=false){
  if(leave){
    if(item.text)cell.append(el("small",item.official.length?"　手動 "+item.text+"（採本人資料）":"　手動設定"));
    if(item.official.length&&!item.text){cell.append(el("small","　本人差勤"));return;}
  }
  const edits=item?.edits,office=!stop&&!leave&&!edits;
  if(!edits?.length&&!item?.ref)return;
  if(stop&&item.use)cell.append(el("small","　手動："+item.use+(item.conflict?"（與來源衝突，請核對）":"")));
  if(document.body.dataset.otRole==="viewer")return;
  const button=el("button",leave?(item.text?"管理請假時段":"設定請假時段"):stop?(item.use?"管理用途":"設定用途"):"編輯備註","restReasonLink");
  if(edits||office){
    button.className="publicNoteEdit";
    button.setAttribute("aria-label","編輯備註，"+p.name+" "+item.span+(edits?" 公假":" 內勤連休"));
  }
  button.type="button";
  button.disabled=["queued","running"].includes(current.state);
  cell.append(" ",button);
  button.onclick=()=>{
    const dialog=$("annotation"),key=month(),input=edits?$("publicNoteText"):stop?$("stopUse"):$("officeText");
    const scope=$("publicNoteScope");
    const selected=()=>scope.value==="all"?edits:[edits[Number(scope.value)]];
    const payload={action:edits?"publicNote":leave?"leaveTimes":stop?"stopUse":"officeNote",month:key,job:current.job,stamp:current.stamp};
    if(!edits)Object.assign(payload,{ref:item.ref,revision:item.revision});
    $("annotationTitle").textContent=p.name+" · "+(stop?key+" 月 "+item.day+" 日停休 "+item.hours+" 小時":item.span+" 連休備註");
    $("annotationHint").textContent=stop?((item.span?"只設定本案 "+item.span:"只設定本日停休")+" 用途，不修改差勤。重新查到正式資料後會取代手動指定。"):"僅修改本月備註，原文為「"+item.default+"」";
    $("publicNoteFields").hidden=!edits;
    if(edits){
      $("annotationTitle").textContent=p.name+" · "+(edits.length===1?item.span+" ":"")+"公假備註";
      $("annotationHint").textContent="只更新備註與複製內容，保留原始公假、工時及通報。";
      $("publicNoteRange").hidden=edits.length===1;
      scope.replaceChildren(...edits.map((v,i)=>new Option(v.date,String(i))),new Option("全部 "+edits.length+" 日（"+item.span+"）","all"));
      scope.value="0";
      $("publicNoteOriginal").textContent="原文　"+edits[0].original;
    }
    if(leave){
      $("annotationTitle").textContent=p.name+" · "+key+" 月 "+item.day+" 日請假時段";
      $("annotationHint").textContent=item.official.length?"已有本人時段，僅可還原手動設定。":
        "輸入整點，例如 08-12、13-17 或 22-02。以 08 時至翌日 08 時為一天。"+
        (item.hours!=null?"合計應為 "+item.hours+" 小時。":"")+"僅供超勤比對，不回寫差勤。";
    }
    $("officeText").setAttribute("aria-label",leave?"請假時段":"連休備註文字");
    $("officeDates").hidden=!office;
    const start=$("officeStart"),end=$("officeEnd");
    if(office){
      start.value=item.start;
      end.value=item.end;
      $("annotationHint").textContent="只修改本月備註，不變更訓練登記或差勤。原起訖為 "+item.original.join(" 至 ")+"。";
    }
    if(item.sourceChanged||edits?.some(v=>v.sourceChanged))$("annotationHint").textContent+="　來源已變更，保留先前人工內容，請核對後儲存。";
    $("officeText").hidden=stop||!!edits;$("stopUse").hidden=!stop;
    input.value=stop?(item.use||estimatedStop(p,item.day)||"超勤加班費"):item.text;
    $("annotationError").textContent="";
    const reset=$("annotationReset"),save=$("annotationSave"),cancel=$("annotationCancel");
    let saving=false;
    const closeEditor=()=>{if(!saving)dialog.close();};
    cancel.onclick=closeEditor;
    dialog.oncancel=e=>{if(saving)e.preventDefault();};
    const enable=busy=>{
      saving=busy;
      cancel.disabled=scope.disabled=busy;
      reset.textContent=edits?"還原原文":"還原自動判定";
      save.textContent=busy?"儲存中…":edits&&scope.value==="all"?"儲存 "+edits.length+" 日":"儲存";
      start.disabled=end.disabled=busy||!office;
      reset.disabled=busy||!(edits?selected().some(v=>v.custom):leave?item.text:stop?item.use:item.custom);
      input.disabled=save.disabled=busy||(stop&&!item.fallback)||(leave&&!!item.official.length);
    };
    scope.onchange=edits?()=>enable(false):null;
    enable(false);
    const submit=async text=>{
      if(saving||!dialog.open)return;
      if(month()!==key||current.job!==payload.job||current.stamp!==payload.stamp||
         ["queued","running"].includes(current.state)){
        $("annotationError").textContent="月份或查核資料已變動，請重新開啟備註。";
        return;
      }
      if(edits)payload.items=selected().map(({ref,revision,original})=>({ref,revision,original}));
      enable(true);
      try{
        const dates=office&&text?{start:start.value,end:end.value}:{};
        await api("month",{...payload,...dates,text});
        if(!dialog.open||cancel.onclick!==closeEditor)return;
        dialog.close();
        if(month()===key)await reload();
      }catch(e){if(cancel.onclick===closeEditor)$("annotationError").textContent=e.message;}
      finally{if(cancel.onclick===closeEditor)enable(false);}
    };
    reset.onclick=()=>submit("");
    save.onclick=()=>{
      if(office&&(!start.value||!end.value||start.value>end.value)){
        $("annotationError").textContent="請填妥起訖日，結束日不得早於開始日。";
        return;
      }
      if(!input.value.trim()){$("annotationError").textContent=leave?"請填寫時段或選擇還原。":"請填寫備註文字。";return;}
      if(edits&&(/[\r\n\t]/.test(input.value)||input.value.trim().length>160)){
        $("annotationError").textContent="請填寫 160 字以內的單行備註。";
        return;
      }
      if(leave){
        const times=input.value.trim().replace(/[~～]/g,"-").split(/[、,，]/).map(t=>t.replace(/\s/g,""));
        const spans=dutyIntervals(times);
        if(!spans||item.hours!=null&&spans.reduce((sum,[a,b])=>sum+b-a,0)!==item.hours){
          $("annotationError").textContent="請檢查時段格式、重疊及合計時數。";return;
        }
        return submit(times.join("、"));
      }
      submit(input.value.trim());
    };
    dialog.showModal();input.focus();
  };
}
function reportHeader(){
  const th=el("th");
  th.scope="col";
  const title=el("span",undefined,"reportIdentity");
  title.append(el("span","番號"),el("span","姓名"));
  th.append(title);
  return th;
}
function reportMember(r){
  const button=personLink(r);
  button.classList.add("dutyName","reportIdentity");
  button.prepend(el("b",memberNumber(r.p)));
  return button;
}
function memberNumber(p){
  return p.number?String(p.number).padStart(2,"0"):"—";
}
function personLink(r,side=false){
  const {p,state,issues,index}=r;
  const button=el("button",p.name);
  button.onclick=()=>{
    selected=index;tab="daily";showPage();
    $("list").querySelector('[aria-pressed=true]')?.focus({preventScroll:true});
    if($("name").getBoundingClientRect().top<0)$("tabs").scrollIntoView({block:"start"});
  };
  button.className=side?state:"plain personLink";
  if(p.unitMonth&&!side){
    const badge=el("span","跨單位","unitBadge");
    badge.title="跨單位差勤｜本月無法查閱";
    badge.setAttribute("aria-label",badge.title);
    button.append(badge);
  }
  if(side){
    const hint=state==="error"?"登打錯誤":issues[0]||states[state];
    button.prepend(el("b",memberNumber(p)));
    button.setAttribute("aria-label",[p.number?p.number+" 番":"",p.name,hint].join(" "));
    if(r.shortage)button.classList.add("shortage");
    button.setAttribute("aria-pressed",String(tab==="daily"&&index===selected));
  }
  button.title=issues.concat(r.later).join("、")||states[state];
  return button;
}
function list(){
  mark("metrics","filter",filter);
  $("onlyIssues").setAttribute("aria-pressed",String(filter==="issues"));
  const needle=$("search").value.trim().normalize("NFKC");
  const numeric=/^\d+番?$/.test(needle);
  const kind=$("business").value;
  const items=audits.filter(r=>
    matchesStatus(r,filter)&&business[kind][1](r)&&
    (numeric?Number(r.p.number)===parseInt(needle,10):r.p.name.includes(needle)));
  $("resultCount").textContent="顯示 "+items.length+" / "+audits.length+" 人";
  $("resetFilter").disabled=!needle&&filter==="all"&&kind==="all";
  if(tab==="daily"&&!items.some(r=>r.index===selected))tab=lastReport;
  $("list").replaceChildren(...items.map(r=>personLink(r,true)));
  if(!items.length)$("list").append(el("p","沒有符合的人員"));
  return items;
}
function applyFilter(){tab=lastReport;showPage();}
$("search").oninput=$("business").onchange=applyFilter;
$("onlyIssues").onclick=()=>{filter=filter==="issues"?"all":"issues";applyFilter();};
$("resetFilter").onclick=()=>{filter="all";$("search").value="";$("business").value="all";applyFilter();};
$("tabs").onclick=e=>{const page=e.target.closest("button")?.dataset.page;if(page){tab=lastReport=page;showPage();}};
function showPage(){
  const group=list();
  mark("tabs","page",tab);
  $("persons").hidden=tab!=="daily";
  $("report").hidden=tab==="daily"||tab==="stops";
  $("stopReport").hidden=tab!=="stops";
  if(tab==="stops")return showStopReport();
  if(tab==="daily")render();
  else teamReport(group);
}
function noticeLink(ref){
  const a=el("a",ref.month+" 月 "+ref.tab+" 號第 "+ref.row+" 列 · "+ref.title);
  a.href="https://docs.google.com/spreadsheets/d/"+encodeURIComponent(ref.source)+
    "/gviz/tq?"+new URLSearchParams({tqx:"out:html",sheet:ref.tab+"號",range:"D"+ref.row+":E"+ref.row,headers:"0"});
  a.target="_blank";a.rel="noopener noreferrer";
  return a;
}
function noticeStatus(ref){
  if(ref.training)return ref.title+" · "+(ref.training.hours==null?"工時未固定":"每日核准 "+ref.training.hours+" 小時");
  if(ref.state==="差勤待核")return (ref.linkedDay?"通報與路程登打相符":"通報與勤務相符")+" · 依勤務核對";
  if(ref.linkedDay)return ref.travel?"路程假符合":"路程登打待確認";
  if(ref.travel)return ref.travel==="auto"?"路程假符合":"已確認路程假";
  if(ref.state==="路程待確認")return "路程待確認";
  const page=ref.excerpt?.match(/^簽准文第 (\d+) 頁核准工時 /);
  if(page)return "簽准文第 "+page[1]+" 頁 · "+ref.state;
  return (ref.signedPage?"簽准文第 "+ref.signedPage+" 頁 · ":"")+
    (ref.state==="符合"?"通報工時符合":ref.state);
}
function travelButton(r,d){
  const undo=r.p.travel[d]==="confirmed";
  const button=el("button",undo?"取消路程確認":"確認為路程假");
  button.type="button";button.className="plain";
  button.disabled=working||["queued","running"].includes(current.state);
  button.onclick=()=>{
    if(confirm(r.p.number+" 番 · "+month()+"-"+d+" · "+r.p.public_leave[d].join("、")+"\n"+button.textContent+"？只更新網站查核狀態。"))
      submit("travelReview",{index:r.index,day:d,confirm:!undo});
  };
  return button;
}
function noticeLine(ref,compact=false){
  const line=el("div");
  line.className="noticeLine";
  const addSource=control=>{
    if(compact)line.prepend(control," ");
    else line.append(control);
  };
  line.append(el("strong",noticeStatus(ref)));
  if(ref.hours?.length)line.append("　"+ref.hours.join("、"));
  if(ref.sheet){
    const link=noticeLink(ref.sheet);
    link.textContent="通報";
    addSource(link);
  }else if(ref.manual){
    const open=el("button","截圖");
    open.className="plain";
    open.onclick=()=>showNotices(ref.source);
    addSource(open);
  }else if(ref.source){
    const link=noticeLink(ref);
    if(compact){
      link.title=link.textContent;
      link.textContent="通報";
    }
    addSource(link);
  }
  return line;
}
let trainingBusy=false,trainingDraft=null;
function noticeMode(training){
  $("trainingPanel").hidden=!training;
  for(const id of ["noticeCount","noticeContent","printNotices","addNotice"])$(id).hidden=training;
  $("noticeTab").setAttribute("aria-pressed",String(!training));
  $("trainingTab").setAttribute("aria-pressed",String(training));
  if(training)trainingList();
}
function unitMonthList(){
  const people=data().people, key=month(), job=current.job, stamp=current.stamp;
  $("unitPanel").hidden=false;
  $("unitCount").textContent=key+" · "+people.filter(p=>p.unitMonth).length+" 人";
  $("unitMembers").replaceChildren(...people.map(p=>{
    const label=el("label"),box=el("input"),who=p.number+" 番 "+p.name;
    box.type="checkbox";box.checked=!!p.unitMonth;
    box.disabled=!Number.isInteger(p.unitRevision);
    if(box.disabled)label.title="姓名或身分無法唯一核對";
    box.onchange=()=>{
      const enabled=box.checked;
      box.checked=!!p.unitMonth;
      if(trainingBusy||key!==month()||job!==current.job||stamp!==current.stamp){
        $("trainingMessage").textContent="資料已變動，請重新開啟訓練管理。";return;
      }
      if(confirm(key+" · "+who+"\n"+(enabled?"本月跨單位差勤無法查閱，略過空白差勤提醒？":"恢復本月差勤缺漏提醒？"))){
        saveTraining("unitMonth",{member:p.trainingId||p.personId,revision:p.unitRevision,enabled});
      }
    };
    label.append(box,who);return label;
  }));
}
function trainingList(message=""){
  unitMonthList();
  trainingDraft=null;
  $("trainingForm").hidden=true;
  $("trainingList").hidden=$("newTraining").hidden=false;
  const records=data()?.trainings||[];
  $("trainingCount").textContent=month()+" · "+records.length+" 筆訓練";
  $("trainingMessage").textContent=message||"訓練可跨月。未列每日工時時，只核對假別與日期，不推算工時。";
  const list=$("trainingList");
  list.replaceChildren();
  if(!records.length)list.append(el("p","本月尚無訓練。可新增，或從公假通報帶入人員與通報資料。"));
  const roster=new Map(data().people.map(p=>[p.trainingId||p.personId,p.name]));
  for(const record of records){
    const card=el("article"),body=el("div"),edit=el("button","編輯"),archive=el("button","停用");
    body.append(el("strong",record.title),el("p",record.start+" ～ "+record.end+"　"+Object.values(record.members).join("、")),
      el("small",record.reference+" · "+(record.hours==null?"工時未固定":"每日 "+record.hours+" 小時")+(record.restricted?" · 跨單位":"")));
    if(record.rests.length)body.append(el("small","指定輪休 "+record.rests.join("、")));
    for(const [id,check] of Object.entries(record.checks))
      body.append(el("small",record.members[id]+" 人工確認 "+Object.keys(check.tops).join("、")+" · "+check.reason));
    if(Object.entries(record.members).some(([id,name])=>roster.get(id)!==name)){
      edit.disabled=true;
      body.append(el("small","本月名冊無法完整對應，請回原月份編輯。"));
    }
    edit.onclick=()=>editTraining(record);
    archive.onclick=()=>{
      if(confirm("停用「"+record.title+"」？各月份將停止套用，原勤務、差勤與通報不變。"))
        saveTraining("trainingArchive",{id:record.id,revision:record.revision});
    };
    card.append(body,edit,archive);list.append(card);
  }
}
function editTraining(record={}){
  noticeMode(true);
  trainingDraft={id:record.id,revision:record.revision,job:current.job,stamp:current.stamp,month:month()};
  $("trainingForm").reset();
  $("trainingForm").hidden=false;
  $("unitPanel").hidden=true;
  $("trainingList").hidden=$("newTraining").hidden=true;
  $("trainingHeading").textContent=record.id?"編輯訓練":"新增訓練";
  $("trainingMessage").textContent=record.prefill?"已依通報列出人員與本月相關日期，請核對實際訓練起迄日再儲存。":"";
  $("trainingError").textContent="";
  for(const [suffix,value] of Object.entries({Name:record.title,Ref:record.reference,Start:record.start,
    End:record.end,Hours:record.hours,Rests:record.rests?.join("、")}))
    $("training"+suffix).value=value??"";
  $("trainingRestricted").checked=!!record.restricted;
  $("trainingProof").hidden=!record.restricted;
  $("trainingChecks").replaceChildren();
  $("trainingMembers").replaceChildren(...data().people.map(p=>{
    const label=el("label"),box=el("input");
    const id=p.trainingId||p.personId;
    box.type="checkbox";box.disabled=!id;box.value=id||"";
    box.checked=!!id&&record.members?.[id]===p.name;
    if(id){
      const row=el("div"),days=el("input"),reason=el("input"),check=record.checks?.[id];
      row.dataset.member=id;
      days.placeholder="核實日期，例如 2026-12-21";reason.placeholder="人工確認依據";reason.maxLength=120;
      days.setAttribute("aria-label",p.name+" 核實日期");reason.setAttribute("aria-label",p.name+" 確認依據");
      days.value=check?Object.keys(check.tops).join("、"):"";
      reason.value=check?.reason||"";
      row.hidden=!box.checked;
      row.append(el("strong",p.number+" 番 "+p.name),days,reason);
      $("trainingChecks").append(row);
      box.onchange=()=>{row.hidden=!box.checked;};
    }
    label.append(box,(p.number||"—")+" "+p.name+(p.personId?"":id?"（姓名核對）":"（身分待核）"));
    return label;
  }));
  $("trainingName").focus();
}
function trainingFromNotice(ref,rows){
  const targets=rows.filter(e=>!e.ref.linkedDay&&!e.ref.travel);
  const dates=targets.map(e=>String(1911+Number($("year").value))+"-"+$("month").value+"-"+String(e.d).padStart(2,"0")).sort();
  const source=ref.sheet||ref;
  const location=source.month&&source.tab&&source.row?source.month+" "+source.tab+" 日第 "+source.row+" 列 · ":"補充通報 · ";
  editTraining({prefill:true,title:ref.title.slice(0,100),reference:(location+ref.title).slice(0,180),
    start:dates[0],end:dates.at(-1),members:Object.fromEntries(targets.map(({p})=>[p.trainingId||p.personId,p.name]))});
}
async function saveTraining(action,fields){
  if(trainingBusy)return;
  const target=action==="trainingSave"?$("trainingError"):$("trainingMessage");
  const key=month();
  if(working||["queued","running"].includes(current.state)){
    target.textContent="請等待查詢完成再儲存。";return;
  }
  trainingBusy=true;$("trainingSave").disabled=true;
  try{
    await api("month",{action,month:key,job:current.job,stamp:current.stamp,...fields});
    if(month()!==key)return;
    await reload();
    if($("noticeDialog").open&&data()&&month()===key){
      showNotices();noticeMode(true);
      trainingList(action==="trainingArchive"?"已停用訓練。":"已儲存，查核提示已更新。");
    }
  }catch(e){target.textContent=e.message;}
  finally{trainingBusy=false;$("trainingSave").disabled=false;}
}
$("trainingForm").onsubmit=e=>{
  e.preventDefault();
  if(!trainingDraft||trainingDraft.month!==month())return;
  const val=id=>$("training"+id).value.trim(),restricted=$("trainingRestricted").checked;
  const dates=value=>[...new Set(value.split(/[、,，\s]+/).filter(Boolean))];
  const members=[...$("trainingMembers").querySelectorAll("input:checked")].map(b=>b.value);
  const checks={};
  let problem="";
  if(restricted)for(const row of $("trainingChecks").children){
    if(row.hidden)continue;
    const [days,reason]=row.querySelectorAll("input");
    const selected=dates(days.value);
    if(selected.length!==0&&reason.value.trim())checks[row.dataset.member]={dates:selected,reason:reason.value.trim()};
    else if(selected.length||reason.value.trim())problem="請逐人填寫核實日期與確認依據，或兩欄均留空。";
  }
  if(!members.length)problem="請選擇參訓人員。";
  else if(val("Start")>val("End"))problem="結束日不得早於開始日。";
  $("trainingError").textContent=problem;
  if(problem)return;
  saveTraining("trainingSave",{...trainingDraft,title:val("Name"),reference:val("Ref"),members,
    start:val("Start"),end:val("End"),hours:val("Hours")?Number(val("Hours")):null,rests:dates(val("Rests")),restricted,checks});
};
$("trainingRestricted").onchange=()=>{$("trainingProof").hidden=!$("trainingRestricted").checked;};
$("noticeTab").onclick=()=>noticeMode(false);
$("trainingTab").onclick=()=>noticeMode(true);
$("newTraining").onclick=()=>editTraining();
$("trainingCancel").onclick=()=>trainingList();
function showNotices(focusToken){
  noticeMode(false);
  const panel=$("noticeContent");
  panel.replaceChildren();
  const all=audits.flatMap(r=>r.evidence.map(e=>({...e,p:r.p})));
  const pending=({ref})=>!ref.training&&(!ref.source||!["符合","差勤待核"].includes(ref.state));
  const grouped=new Map();
  for(const entry of all){
    const {ref}=entry;
    const key=ref.training?"training/"+ref.training.reference+"/"+ref.title:ref.source?[ref.source,ref.tab,ref.row].join("/"):"missing";
    if(!grouped.has(key))grouped.set(key,[]);
    grouped.get(key).push(entry);
  }
  $("noticeTitle").textContent=month()+" 公假與訓練管理";
  const dutyOnly=rows=>rows.filter(e=>e.ref.state==="差勤待核").length;
  const awaiting=dutyOnly(all);
  $("noticeCount").textContent=all.length+" 筆公假紀錄 · 通報待確認 "+(all.filter(pending).length)+
    " 筆（含缺來源 "+(grouped.get("missing")?.length||0)+" 筆） · 依勤務核對 "+awaiting+" 筆";
  $("printNotices").disabled=!all.length;
  if(!all.length)panel.append(el("p","所選月份未見公假。"));
  const priority=rows=>!rows[0].ref.source?0:rows.some(pending)?1:2;
  for(const rows of [...grouped.values()].sort((a,b)=>priority(a)-priority(b))){
    const ref=(rows.find(e=>!e.ref.linkedDay)||rows[0]).ref, block=el("details"),summary=el("summary");
    const names=[...new Set(rows.map(({p})=>p.number+" 番 "+p.name))];
    const count=rows.filter(pending).length;
    const badge=el("span",count?"待確認 "+count+" 筆":ref.training?"訓練已登記":"已核對");
    badge.className="badge "+(count?"review":"done");
    const title=el("div");
    title.append(el("strong",ref.source||ref.training?ref.title:"缺少通報來源"),el("small",names.join("、")));
    summary.append(title,badge);
    block.append(summary);
    const table=el("table"),head=table.createTHead().insertRow(),body=table.createTBody();
    for(const label of ["日期","人員","事由","差勤","工時","檢核結果"])head.append(el("th",label));
    for(const {p,d,reason,ref:item} of rows.sort((a,b)=>a.d-b.d)){
      const period=leaveTimeText(p,d);
      const hours=item.training?(item.training.hours??"未載明"):item.travel||item.linkedDay?"—":item.hours?.join("、")||"待確認";
      const tr=body.insertRow();
      for(const value of [d+" 日",p.number+" 番 "+p.name,item.linkedDay?"路程假":reason,period,hours,noticeStatus(item)])
        tr.insertCell().textContent=value;
    }
    block.append(table);
    if(ref.manual){
      const targets=rows.filter(e=>!e.ref.linkedDay);
      const bar=el("div"),edit=el("button","編輯"),remove=el("button","移除補充");
      bar.className="row noticeActions";
      edit.type=remove.type="button";
      edit.onclick=()=>editSupplement(ref,targets);
      remove.onclick=()=>removeSupplement(ref,targets,remove);
      if(targets.length!==ref.linked){
        bar.append(el("span","部分原始人員無法核對，請先確認當月名冊。"));
      }else bar.append(edit,remove);
      block.append(bar);
    }
    if(ref.sheet){
      block.append(el("p","電子通報 · 公假 "+ref.leave+" · 核予工時 "+ref.hours.join("、")),
                   el("p",ref.sheet.excerpt),noticeLink(ref.sheet));
      block.open=ref.source===focusToken;
    }else if(ref.manual){
      block.dataset.image=ref.source;
      const img=el("img");
      img.alt=ref.title+" 通報截圖";
      block.append(el("p","手動補充 · 公假 "+ref.leave+" · 核予工時 "+ref.hours.join("、")),img);
      for(const {p,d} of rows){
        for(const original of p.originalNotices?.[d]||[])if(original.source)
          block.append(noticeLink(original));
      }
      block.ontoggle=()=>{if(block.open)loadNoticeImage(block).catch(()=>error("無法載入通報截圖"));};
      block.open=ref.source===focusToken;
    }else if(ref.source){
      const link=noticeLink(ref),sheet=el("a","整月電子通報");
      link.title=link.textContent;
      link.textContent=ref.month+" 月 "+ref.tab+" 日 · 第 "+ref.row+" 列原文";
      sheet.href="https://docs.google.com/spreadsheets/d/"+encodeURIComponent(ref.source)+"/edit";
      sheet.target="_blank";sheet.rel="noopener noreferrer";
      const links=el("div");
      links.className="row";links.append(link,sheet);
      block.append(el("p",ref.excerpt||"通報未列工時計算，請查看原文及附件。"),links);
    }else if(ref.training)block.append(el("p","訓練依據 · "+ref.training.reference));
    else block.append(el("p","請補齊通報後再送件。"));
    if(ref.source&&rows.some(e=>!e.ref.linkedDay&&!e.ref.travel)){
      const add=el("button","從通報建立訓練");
      add.type="button";add.onclick=()=>trainingFromNotice(ref,rows);block.append(add);
    }
    panel.append(block);
  }
  if(!$("noticeDialog").open)$("noticeDialog").showModal();
  panel.querySelector("details[open]")?.scrollIntoView({block:"nearest"});
}
$("noticeOpen").onclick=showNotices;
$("closeNotices").onclick=()=>$("noticeDialog").close();
$("noticeDialog").onclose=()=>{
  trainingDraft=null;
  for(const id of ["noticeContent","trainingList","unitMembers","trainingMembers","trainingChecks"])$(id).replaceChildren();
  $("trainingForm").reset();
};
let supplement=null, sheetSearch=null;
function sourceMode(sheet){
  $("imageMode").setAttribute("aria-pressed",String(!sheet));
  $("sheetMode").setAttribute("aria-pressed",String(sheet));
  $("searchPanel").hidden=!sheet;
  $("imagePanel").hidden=sheet;
  if(sheet)$("searchWords").focus();
}
$("sheetMode").onclick=()=>sourceMode(true);
$("imageMode").onclick=()=>sourceMode(false);
function resetSearch(){
  clearTimeout(sheetSearch?.timer);
  sheetSearch=null;
  $("sheetHits").replaceChildren();
  $("searchState").textContent=$("sourceHint").textContent="";
  $("searchSheets").disabled=false;
}
function setupSearch(){
  resetSearch();
  sourceMode(false);
  const [year,mo]=month().split("-").map(Number);
  $("searchYear").replaceChildren();
  for(let y=year;y>=100;y--)$("searchYear").add(new Option(y+" 年",y));
  $("searchMonth").replaceChildren();
  for(let m=1;m<=12;m++)$("searchMonth").add(new Option(m+" 月",m));
  $("searchMonth").value=mo;
  $("searchState").textContent="可跨月搜尋，關鍵字以空格分隔。訓練日期仍以 "+month()+" 為準。";
}
function selectHit(search,hit,index,card){
  if(search!==sheetSearch||!supplement||supplement.saving)return;
  if(supplement.token&&!confirm("要以這份通報取代目前選取的來源並重新填入欄位嗎？"))return;
  clearTimeout(supplement.timer);
  const origin=supplement.origin;
  supplement={job:supplement.job,month:supplement.month,token:search.token,index,origin};
  $("noticePreview").removeAttribute("src");
  $("noticePreview").hidden=true;
  $("ocrState").textContent="可貼上或上傳截圖替換通報。";
  $("manualTitle").value=hit.title;
  $("manualDay").value=origin?.[2]||hit.day||"";
  $("manualLeave").value=hit.leave;
  $("manualHours").value=hit.hours.join("、");
  manualPeople(origin?[origin]:[]);showNoticeSum();
  for(const item of $("sheetHits").children)item.classList.toggle("selected",item===card);
  $("sourceHint").textContent="已選 "+hit.month+" 月 "+hit.tab+" 日第 "+hit.row+" 列 · "+hit.title;
  if(origin&&hit.day&&Number(hit.day)!==origin[2])
    $("sourceHint").append(el("p","通報辨識為 "+hit.day+" 日，與連公 "+origin[2]+" 日不同，請核對日期。"));
  $("supplementError").textContent="";
  $("saveSupplement").disabled=false;
}
async function pollSheets(search){
  if(sheetSearch!==search)return;
  const result=await api("month",{action:"noticeSearchStatus",month:search.month,token:search.token});
  if(sheetSearch!==search)return;
  if(["queued","running"].includes(result.state)){
    $("searchState").textContent=(result.state==="queued"?"等待公務機":"搜尋電子通報中")+" · "+search.months.join("、");
    search.timer=setTimeout(()=>pollSheets(search).catch(()=>searchError(search)),3000);
    return;
  }
  $("searchSheets").disabled=false;
  if(result.state!=="ready"){searchError(search);return;}
  const count=result.more?"僅顯示最新 60 筆，請縮小範圍":result.hits.length+" 筆";
  $("searchState").textContent="「"+search.keyword+"」 · "+search.months.join("、")+" · "+
    (result.missing.length===search.months.length?"未能搜尋":count)+
    (result.missing.length?" · 未讀取 "+result.missing.join("、"):"");
  result.hits.forEach((hit,index)=>{
    const card=el("article"),row=el("div"),link=noticeLink(hit),choose=el("button","帶入");
    row.className="row";
    link.textContent=hit.month+" 月 "+hit.tab+" 日 · 第 "+hit.row+" 列原文 ↗";
    choose.type="button";
    choose.onclick=()=>selectHit(search,hit,index,card);
    row.append(link,choose);
    card.append(el("strong",hit.title),el("p",hit.excerpt||"請開啟原文核對時段。"),row);
    $("sheetHits").append(card);
  });
}
function searchError(search){
  if(search!==sheetSearch)return;
  $("searchSheets").disabled=false;
  $("searchState").textContent="未取得搜尋結果，請確認超勤 Worker 連線後再試。";
}
$("searchWords").onkeydown=e=>{
  if(e.key==="Enter"&&!e.isComposing){e.preventDefault();$("searchSheets").click();}
};
$("searchSheets").onclick=async()=>{
  const keyword=$("searchWords").value.trim();
  if(!supplement||supplement.saving)return;
  if(keyword.length<2){$("searchState").textContent="請輸入至少兩個字。";return;}
  const months=[];
  let y=Number($("searchYear").value),m=Number($("searchMonth").value);
  for(let i=0;i<Number($("searchRange").value)&&y>=100;i++){
    months.push(y+"-"+String(m).padStart(2,"0"));
    if(--m===0){m=12;y--;}
  }
  if(!confirm("查詢 "+months.join("、")+" 的電子通報「"+keyword+"」？"))return;
  const search=sheetSearch={month:supplement.month,months,keyword};
  $("sheetHits").replaceChildren();
  $("searchSheets").disabled=true;
  $("searchState").textContent="正在送出查詢…";
  try{
    const result=await api("month",{action:"noticeSearch",month:search.month,months,keyword});
    search.token=result.token;
    await pollSheets(search);
  }catch{searchError(search);}
};
function editSupplement(ref,targets){
  $("addNotice").click();
  if(!supplement)return;
  supplement.token=ref.source;
  supplement.edit=ref;
  supplement.targets=targets;
  $("supplementTitle").textContent="編輯補充通報";
  $("sourceModes").hidden=true;
  $("chooseImage").parentElement.hidden=true;
  $("manualTitle").value=ref.title;
  $("manualDay").value=targets[0].d;
  $("manualLeave").value=ref.leave;
  $("manualHours").value=ref.hours.join("、");
  $("ocrState").textContent="沿用原始來源。取消勾選可解除個別日期或人員的關聯。";
  if(ref.sheet){
    $("imageWell").hidden=true;
    $("sourceHint").append(noticeLink(ref.sheet),el("p",ref.sheet.excerpt));
  }else{
    const draft=supplement;
    api("month",{action:"noticeImage",month:draft.month,token:ref.source}).then(result=>{
      if(draft!==supplement)return;
      $("noticePreview").src="data:"+result.mime+";base64,"+result.image;
      $("noticePreview").hidden=false;
    }).catch(()=>{if(draft===supplement)$("ocrState").textContent="原圖載入失敗，仍可編輯資料。";});
  }
  manualPeople(targets.map(e=>[e.p.personId,e.p.name,e.d]));
  showNoticeSum();
  $("saveSupplement").disabled=false;
}
async function removeSupplement(ref,targets,button){
  if(!confirm("移除「"+ref.title+"」的手動補充？\n"+targets.map(e=>e.d+" 日 "+e.p.name).join("、")+
    "\n將恢復自動查核結果，保留原始來源和勤務資料。"))return;
  button.disabled=true;
  try{
    await api("month",{action:"noticeRemove",month:month(),job:current.job,token:ref.source,
      revision:ref.revision,count:targets.length,confirmed:true});
    await reload();
    if($("noticeDialog").open&&data())showNotices();
  }catch{
    $("noticeCount").textContent="移除結果待核對，請重新載入最新資料。";
    button.disabled=false;
  }
}
function selectedTargets(){
  return [...$("supplementForm").querySelectorAll("input[data-day]:checked")].map(box=>
    [box.value,box.dataset.name,Number(box.dataset.day)]);
}
function manualPeople(selected=[]){
  const day=Number($("manualDay").value);
  $("manualPeople").replaceChildren();
  $("otherPeople").replaceChildren();
  $("moreDays").open=false;
  const choices=audits.flatMap(r=>r.evidence.filter(e=>r.p.personId&&!e.ref.linkedDay&&
    (!e.ref.travel||e.ref.manual)&&/[公□]/.test(r.p.top[e.d-1]+r.p.lower[e.d-1]))
    .map(e=>({p:r.p,d:e.d}))).sort((a,b)=>a.d-b.d);
  const seen=new Set();
  for(const {p,d} of choices){
    if(seen.has(p.personId+"/"+d))continue;
    seen.add(p.personId+"/"+d);
    const label=el("label"),box=el("input");
    box.type="checkbox";box.value=p.personId;box.dataset.name=p.name;box.dataset.day=d;
    box.checked=selected.some(([id,name,n])=>id===box.value&&name===p.name&&d===n);
    if(box.checked&&d!==day)$("moreDays").open=true;
    const prior=p.notices?.[d]?.some(r=>r.manual);
    const who=el("span",p.number+" 番 "+p.name),time=el("span",leaveTimeText(p,d));
    if(prior)who.append(el("small","已有補充"));
    label.append(box,el("span",d+" 日"),who,time);
    $(d===day?"manualPeople":"otherPeople").append(label);
  }
  $("moreDays").hidden=!$("otherPeople").children.length;
  if(day&&!$("manualPeople").children.length)$("manualPeople").append(el("p","當日沒有可選的公假人員。"));
}
function noticeTimes(value){
  return value.trim().replaceAll(":00","").replace(/[~～–至]/g,"-").replace(/\s*-\s*/g,"-")
    .split(/[、,，\s]+/).map(span=>span.replace(/\d+/g,n=>n.padStart(2,"0"))).sort();
}
function checkTimes(){
  const hours=noticeTimes($("manualHours").value),leave=noticeTimes($("manualLeave").value);
  if(leave.length!==1||![...hours,...leave].every(s=>/^([01]\d|2[0-3])-([01]\d|2[0-4])$/.test(s)))return null;
  let [start,end]=leave[0].split("-").map(Number),total=0;
  for(const span of hours){
    const [a,b]=span.split("-").map(Number);
    if(a<start||a>=b||b>end)return null;
    total+=b-a;start=b;
  }
  return {hours,leave:leave[0],total};
}
function showNoticeSum(){
  const times=checkTimes();
  $("manualSum").textContent=times?"合計 "+times.total+" 小時"+(times.total<8?" · 未達內勤公假 8 小時":""):
    "請填同日整點時段，多段以「、」分隔。";
}
$("manualDay").onchange=()=>manualPeople(selectedTargets());
$("manualLeave").oninput=$("manualHours").oninput=showNoticeSum;
$("addNotice").onclick=()=>{
  if(!data()||!(current.state==="done"||current.canPreviewSaved)){
    $("noticeCount").textContent="請先完成當月全隊查核。";return;
  }
  $("supplementForm").reset();
  $("manualDay").replaceChildren(new Option("請選擇日期",""));
  data().people[0].top.forEach((_,i)=>$("manualDay").add(new Option(month()+"-"+String(i+1).padStart(2,"0"),i+1)));
  supplement={month:month(),job:current.job};
  $("supplementTitle").textContent="補充公假通報";
  $("sourceModes").hidden=$("chooseImage").parentElement.hidden=$("imageWell").hidden=false;
  setupSearch();
  $("ocrState").textContent="取消勾選「公務機辨識」即可附圖手動填寫。";
  $("supplementError").textContent="";
  $("saveSupplement").disabled=true;
  manualPeople();showNoticeSum();
  $("supplement").showModal();
};
$("closeSupplement").onclick=()=>$("supplement").close();
$("supplement").onclose=()=>{
  clearTimeout(supplement?.timer);
  supplement=null;
  resetSearch();
  $("otherPeople").replaceChildren();
  $("supplementForm").reset();
  $("manualPeople").replaceChildren();
  $("noticePreview").removeAttribute("src");
  $("noticePreview").hidden=true;
};
$("noticePreview").onclick=()=>$("noticePreview").classList.toggle("zoom");
async function pollScreenshot(draft){
  if(draft!==supplement||!$("supplement").open)return;
  try{
    const result=await api("month",{action:"noticeStatus",month:draft.month,token:draft.token});
    if(draft!==supplement||!$("supplement").open)return;
    if(["queued","running"].includes(result.state)){
      $("ocrState").textContent=(result.state==="queued"?"等待公務機辨識":"公務機辨識中")+"，也可直接手動填寫。";
      draft.timer=setTimeout(()=>pollScreenshot(draft),3000);
      return;
    }
    const fields=result.fields;
    for(const [id,value] of [["manualTitle",fields.title],["manualLeave",fields.leave],
                              ["manualHours",fields.hours?.join("、")],["manualDay",fields.day]]){
      if(value&&!$(id).value){
        $(id).value=value;
        if(id==="manualDay")manualPeople();
      }
    }
    showNoticeSum();
    $("ocrState").textContent=result.state==="ready"?"已帶入辨識建議，請逐項對照截圖。":"未取得辨識結果，請看圖手動填寫。";
  }catch{if(draft===supplement)$("ocrState").textContent="辨識暫時無法使用，請手動填寫。";}
}
async function uploadScreenshot(file){
  if(!file||!supplement||supplement.saving||supplement.edit)return;
  if(!["image/png","image/jpeg"].includes(file.type)||file.size>6*1024*1024){
    $("supplementError").textContent="請選擇 6 MB 以內的 PNG 或 JPG。";return;
  }
  clearTimeout(supplement.timer);
  const replacing=!!supplement.token;
  if(replacing&&!confirm("要以截圖替換目前的來源並重新填入欄位嗎？"))return;
  sourceMode(false);
  $("sourceHint").textContent="";
  for(const item of $("sheetHits").children)item.classList.remove("selected");
  const draft=supplement={job:supplement.job,month:supplement.month};
  const ocr=$("autoRead").checked;
  $("saveSupplement").disabled=true;
  $("supplementError").textContent="";
  $("ocrState").textContent="正在上傳截圖…";
  $("noticePreview").hidden=true;
  $("noticePreview").classList.remove("zoom");
  if(replacing){
    for(const id of ["manualTitle","manualDay","manualLeave","manualHours"])$(id).value="";
    manualPeople();showNoticeSum();
  }
  try{
    const url=await new Promise((resolve,reject)=>{
      const reader=new FileReader();
      reader.onload=()=>resolve(reader.result);reader.onerror=reject;
      reader.readAsDataURL(file);
    });
    if(supplement!==draft)return;
    $("noticePreview").src=url;
    $("noticePreview").hidden=false;
    const result=await api("month",{action:"noticeUpload",month:draft.month,image:url.split(",")[1],ocr});
    if(supplement!==draft)return;
    draft.token=result.token;
    $("saveSupplement").disabled=false;
    if(ocr)pollScreenshot(draft);
    else $("ocrState").textContent="已附上截圖，請填寫右側欄位。";
  }catch{if(supplement===draft)$("ocrState").textContent="上傳未完成，請確認檔案格式、尺寸及連線。";}
}
$("chooseImage").onclick=()=>$("noticeFile").click();
$("noticeFile").onchange=e=>{uploadScreenshot(e.target.files[0]);e.target.value="";};
$("supplement").onpaste=e=>{
  const image=[...e.clipboardData.files].find(file=>file.type.startsWith("image/"));
  if(image){e.preventDefault();uploadScreenshot(image);}
};
$("supplementForm").onsubmit=async event=>{
  event.preventDefault();
  const draft=supplement, times=checkTimes(), day=Number($("manualDay").value);
  const members=selectedTargets();
  const title=$("manualTitle").value.trim();
  if(!draft?.token||draft.saving)return;
  if(!title||!times||!members.length){
    $("supplementError").textContent="請填主旨並勾選人員，核予工時須在公假時段內且不可重疊。";return;
  }
  const removed=(draft.targets||[]).filter(e=>!members.some(([id,,d])=>id===e.p.personId&&d===e.d));
  if(!confirm(draft.month+"　"+title+"\n套用："+members.map(m=>m[2]+" 日 "+m[1]).join("、")+
    (removed.length?"\n解除："+removed.map(e=>e.d+" 日 "+e.p.name).join("、"):"")+
    "\n公假 "+times.leave+"　核予 "+times.hours.join("、")+"（"+times.total+" 小時）\n確認套用並取代所選人員當日的手動補充？"))return;
  draft.saving=true;
  clearTimeout(draft.timer);
  $("saveSupplement").disabled=true;
  try{
    await api("month",{action:draft.edit?"noticeEdit":draft.index===undefined?"noticeSave":"noticeSheetSave",index:draft.index,
      revision:draft.edit?.revision,count:draft.targets?.length,
      token:draft.token,job:draft.job,month:draft.month,
      day,title,leave:times.leave,hours:times.hours,members,confirmed:true});
    if(supplement!==draft)return;
    $("supplement").close();
    await reload();
    if($("noticeDialog").open&&data())showNotices(draft.token);
  }catch{
    if(supplement===draft){
      $("supplementError").textContent="未確認儲存結果，請重新載入總表核對後再操作。";
      draft.saving=false;
    }
  }
};
async function loadNoticeImage(block){
  const img=block.querySelector("img");
  if(!img.src){
    const result=await api("month",{action:"noticeImage",month:month(),token:block.dataset.image});
    img.src="data:"+result.mime+";base64,"+result.image;
  }
  await img.decode();
}
$("printNotices").onclick=async()=>{
  $("printNotices").disabled=true;
  try{
    for(const block of $("noticeContent").querySelectorAll("[data-image]"))await loadNoticeImage(block);
  }catch{
    $("noticeCount").textContent="截圖載入失敗，請重新開啟後再列印。";
    return;
  }finally{$("printNotices").disabled=false;}
  if(!$("noticeDialog").open)return;
  const printout=el("section");
  printout.id="noticePrint";
  printout.append($("noticeTitle").cloneNode(true),$("noticeContent").cloneNode(true));
  for(const group of printout.querySelectorAll("details"))group.open=true;
  document.body.append(printout);
  $("noticeDialog").close();
  try{
    await Promise.all([...printout.querySelectorAll("img")].map(img=>img.decode()));
    if(!$("workspace").hidden)window.print();
  }finally{printout.remove();}
};
function openManualNote(person=null,note=null,remove=false){
  const dialog=$("manualNote"),form=$("manualNoteForm"),member=$("manualNoteMember"),day=$("manualNoteDay");
  const reason=$("manualNoteReason"),message=$("manualNoteError"),save=$("manualNoteSave"),cancel=$("manualNoteCancel");
  const key=month(),{job,stamp}=current;
  const people=audits.map(r=>r.p).filter(p=>p.manualMember);
  if(!people.length||current.state!=="done"||document.body.dataset.otRole==="viewer")return;
  const [year,m]=key.split("-").map(Number);
  member.replaceChildren(new Option("選擇人員",""),...people.map(p=>new Option(p.number+" 番　"+p.name,p.manualMember)));
  day.replaceChildren(new Option("選擇日期",""),...Array.from({length:new Date(year+1911,m,0).getDate()},
    (_,i)=>new Option(m+" 月 "+(i+1)+" 日",String(i+1))));
  const title=remove?"刪除手動備註":note?"修改手動備註":"手動新增備註";
  $("manualNoteTitle").textContent=title+" · "+year+" 年 "+m+" 月";
  $("manualNoteHint").textContent=remove?"請確認要刪除這筆備註。刪除後，複製的內容也會移除這一筆。":
    "只更新超勤備註及複製內容，不更動勤務與工時。";
  member.value=person?.manualMember||"";
  day.value=note?String(note.day):"";
  reason.value=note?.text||"";
  reason.hidden=remove;
  $("manualDeleteReason").hidden=!remove;
  $("manualDeleteReason").textContent=remove?reason.value:"";
  message.textContent="";
  form.classList.toggle("confirmDelete",remove);
  save.classList.toggle("manualDelete",remove);
  let busy=false;
  const enable=locked=>{
    busy=save.disabled=cancel.disabled=locked;
    member.disabled=day.disabled=reason.disabled=locked||remove;
    save.textContent=remove?(locked?"刪除中…":"確認刪除"):locked?"儲存中…":note?"儲存修改":"儲存備註";
  };
  enable(false);
  dialog.oncancel=e=>{if(busy)e.preventDefault();};
  cancel.onclick=()=>dialog.close();
  form.onsubmit=async e=>{
    e.preventDefault();
    if(busy||!dialog.open)return;
    if(key!==month()||job!==current.job||stamp!==current.stamp||current.state!=="done"){
      message.textContent="查核資料已變動，請重新開啟備註。";return;
    }
    const text=reason.value.trim(),n=Number(day.value);
    if(!text){message.textContent="請填寫原因。";return;}
    if(!remove&&people.find(p=>p.manualMember===member.value)?.manualNotes?.some(v=>
      v.ref!==note?.ref&&v.day===n&&v.text===text)){
      message.textContent="同一人當天已有這筆備註。";return;
    }
    enable(true);
    try{
      const action=remove?"manualNoteDelete":note?"manualNoteEdit":"manualNote";
      const payload={action,month:key,job,stamp};
      if(note)Object.assign(payload,{ref:note.ref,revision:note.revision});
      if(!remove)Object.assign(payload,{member:member.value,day:n,text});
      await api("month",payload);
      if(!dialog.open||key!==month())return;
      dialog.close();
      await reload();
    }catch(e){if(dialog.open)message.textContent=e.message;else error(e.message);}
    finally{enable(false);}
  };
  dialog.showModal();
  if(remove)cancel.focus();
}
function monthCells(r){
  const cells=r.p.top.map((upper,i)=>({upper,lower:r.p.lower[i]||"",messages:[],tone:i>=through?"future":""}));
  function flag(day,text,error=false){
    const cell=cells[day-1];
    if(!cell)return;
    if(!cell.messages.includes(text))cell.messages.push(text);
    if(cell.tone!=="error")cell.tone=error?"error":"check";
  }
  for(const [day,checks] of r.dayChecks)for(const text of checks)flag(day,text);
  for(const text of [...r.issues,...r.differences]){
    const match=/^(\d+(?:、\d+)*)\s*日\s*(.+)$/.exec(text);
    if(match)for(const d of match[1].split("、"))flag(+d,match[2],r.errors.includes(text));
  }
  for(const day of r.p.correctableDays||[])flag(day,"待執行校正");
  for(const stop of r.stops)if(stop.source==="資料不符")flag(stop.day,"停休資料不符",true);
  return cells;
}

function monthDetail(r,day,cell){
  const {p}=r,plan=personPlan(p);
  const details=el("div",undefined,"monthDetail");
  const title=el("strong",p.name+"　"+Number(data().month.slice(-2))+"/"+day);
  const summary=el("div",undefined,"monthFacts");
  const {actual,expected}=restComparison(p,day,plan);
  const planned=restCache?.pendingRest?.includes(day)?"待排班":plan?.[day]==="公假"?"公假":restText(expected);
  const recorded=actual?(actual.length?restText(actual):"未休"):"—";
  for(const [label,value] of [["基準表",cell.upper],
      ["差勤",attendanceText(p,day)],["班表休息",planned],["實登休息",recorded]]){
    const item=el("span");
    item.append(el("small",label),value||"—");
    summary.append(item);
  }
  details.append(title,summary);
  const messages=[...cell.messages];
  if(cell.tone==="future")messages.push(states.future);
  for(const text of [r.sourceDays.get(day),r.leaveInfo.get(day)?.text,r.repayments[day]?.text]){
    if(text&&!messages.includes(text))messages.push(text);
  }
  if(messages.length)details.append(el("div",messages.join("　"),cell.tone));
  appendDayStops(details,day,r.stops,stopChecks(p,day,r.stops,through));
  return details;
}

function holidayDays(report,days){
  return report?.redDays?.length?report.redDays:(days||[]);
}
function excelDayStatus(day,cache,problem){
  if(problem){
    const date=problem.match(/^(\d{1,2})號/);
    const row=problem.match(/^輪休基準表 [A-Z]+(\d+) 人數公式錯誤/);
    return (date&&Number(date[1])===day)||(row&&Number(row[1])-5===day)?"公式異常":"";
  }
  if(!cache?.plans||cache.failed||!Array.isArray(cache.pendingRest))return "";
  return cache.pendingRest.includes(day)?"待排":"已排";
}
function renderMonthOverview(group){
  const {month:period,people}=data();
  const redDays=holidayDays(data(),current.displayDays);
  const [year,m]=period.split("-").map(Number);
  const table=el("table"),header=el("thead"),dates=el("tr");
  table.setAttribute("aria-label",period+" 勤務基準表整月總覽");
  dates.append(reportHeader());
  const length=people[0].top.length;
  for(let day=1;day<=length;day++){
    const h=el("th",day,redDays?.includes(day)?"holiday":"");
    h.scope="col";h.append(el("small","日一二三四五六"[new Date(year+1911,m-1,day).getDay()]));
    const status=excelDayStatus(day,restCache,bookProblem);
    if(status)h.dataset.excel=status;
    const future=day>through;
    const notes=[status?"Excel "+status:"",future?states.future:""].filter(Boolean);
    if(notes.length){
      h.title=m+" 月 "+day+" 日 · "+notes.join(" · ");
      h.setAttribute("aria-label",h.title+" · 星期"+h.lastChild.textContent);
    }
    dates.append(h);
  }
  header.append(dates);table.append(header);
  let close;
  for(const r of group){
    const rows=el("tbody"),top=el("tr"),bottom=el("tr"),name=el("th");
    const label=reportMember(r);
    name.scope="rowgroup";name.rowSpan=2;name.append(label);top.append(name);
    rows.append(top,bottom);table.append(rows);
    monthCells(r).forEach((cell,i)=>{
      const day=i+1,buttons=[];
      const select=open=>{
        for(const button of buttons)button.setAttribute("aria-expanded",String(open));
      };
      const toggle=()=>{
        const expanded=buttons[0].getAttribute("aria-expanded")==="true";
        close?.();
        if(expanded)return;
        const row=el("tr"),td=el("td");
        td.colSpan=length+1;td.append(monthDetail(r,day,cell));row.append(td);rows.append(row);
        select(true);
        close=()=>{row.remove();select(false);close=null;};
      };
      for(const [row,value] of [[top,cell.upper],[bottom,cell.lower]]){
        const td=el("td");
        if(row===top||value){
          const kind=/^[○⊙]|^連○/.test(value)?"off":/^休/.test(value)?"work":"leave";
          const tone=cell.tone==="future"?"":cell.tone;
          const button=el("button",value||"·",tone||(row===top?kind:"lower"));
          button.type="button";button.onclick=toggle;
          button.title=[r.p.name+" "+day+" 日",cell.upper||"空白",cell.lower,...cell.messages].filter(Boolean).join(" · ");
          button.setAttribute("aria-label",button.title);
          if(value.length>2)button.classList.add("longCode");
          buttons.push(button);td.append(button);
        }
        row.append(td);
      }
      select(false);
    });
  }
  $("monthOverview").replaceChildren(...(group.length?[table]:[]));
}

let reportMode="hours";
try{if(localStorage.getItem("sinpo.overtime.reportMode")==="month")reportMode="month";}catch{}
$("reportMode").onclick=e=>{
  const mode=e.target.closest("button")?.dataset.mode;
  if(!mode||mode===reportMode)return;
  reportMode=mode;
  try{localStorage.setItem("sinpo.overtime.reportMode",mode);}catch{}
  showPage();
};

function teamReport(group){
  const notes=tab==="0",monthly=!notes&&reportMode==="month";
  $("reportMode").hidden=notes;
  $("monthOverview").hidden=!monthly;
  $("reportTable").hidden=monthly;
  if(!notes)mark("reportMode","mode",reportMode);
  if(monthly){
    $("reportTitle").textContent="基準表總表 · "+group.length+" 人";
    $("destination").textContent=group.length?"上列為勤務，下列為差勤。點選日期查看休息、停休及查核明細。":"沒有符合的人員";
    $("sheetWarning").hidden=$("copy").hidden=$("addManualNote").hidden=true;
    exportText="";
    renderMonthOverview(group);
    return;
  }
  $("monthOverview").replaceChildren();
  const headings=notes?["姓名","日期","備註"]:
    ["休假與休息","勤務時數","公假","停休","查核結果"];
  const head=el("thead"),tr=el("tr"),body=el("tbody");
  if(!notes)tr.append(reportHeader());
  for(const title of headings)tr.append(el("th",title));
  head.append(tr);
  const append=(row,value,span=1)=>{
    const cell=el("td");
    cell.rowSpan=span;cell.append(value||"—");row.append(cell);
  };
  const metric=(label,actual,limit,alert="")=>{
    const line=el("div"), value=el("span",actual+" / "+limit);
    line.className="metricLine";
    if(alert)value.className=alert;
    line.append(el("span",label),value);
    return line;
  };
  for(const r of group){
    if(notes){
      const rows=noteRows(r);
      rows.forEach(([day,bodyText,date,label,edits,inferred,manual,source],i)=>{
        const row=el("tr");
        if(!i)append(row,personLink(r),rows.length);
        if(date)append(row,date);
        const actions=el("div",undefined,"noteActions");
        if(manual){
          actions.append(el("small","手動新增"));
          if(document.body.dataset.otRole!=="viewer"&&manual.ref&&manual.revision){
            for(const remove of [false,true]){
              const title=remove?"刪除":"修改";
              const button=el("button",title,remove?"publicNoteEdit manualDelete":"publicNoteEdit");
              button.type="button";
              button.disabled=current.state!=="done";
              button.setAttribute("aria-label",title+"手動備註，"+r.p.name+" "+date+" "+bodyText);
              button.onclick=()=>openManualNote(r.p,manual,remove);
              actions.append(button);
            }
          }
        }
        if(source||inferred)actions.append(stopSourceBadge(source||"工時推算"));
        if(edits)editAnnotation(actions,r.p,{span:date,text:bodyText,edits});
        else if(label?.ref)editAnnotation(actions,r.p,label);
        if(actions.childElementCount){
          const line=el("div",undefined,"noteWithActions");
          line.append(el("span",bodyText),actions);
          append(row,line);
        }else append(row,bodyText);
        if(!date)row.lastElementChild.colSpan=2;
        body.append(row);
      });
      continue;
    }
    const row=el("tr");
    append(row,reportMember(r));
    const rest=el("div"), hours=el("div");
    rest.append(metric("月輪休",r.monthly,r.quota),
                metric("休息",r.hours,r.expected??"待核",r.shortage?"shortage":""));
    for(const [key,label] of [["duty","服勤"],["overtime","超勤"]]){
      const actual=r.p[key+"_hours"], limit=current.limits?.[key];
      const exceeded=actual!=null&&limit!=null&&actual>limit;
      const line=metric(label,actual??"待查",limit??"未設定",exceeded?"exceeded":"");
      if(key==="overtime"&&current.limits?.monthlyOvertime?.[$("month").value]!=null){
        line.firstChild.append(el("span",Number($("month").value)+" 月例外","limitException"));
      }
      hours.append(line);
    }
    const calculation=el("details");
    const toggle=el("summary","工時驗算");
    if(r.calc.differences.length)toggle.className="shortage";
    calculation.append(toggle);
    for(const line of r.calc.lines)calculation.append(el("div",line));
    hours.append(calculation);
    append(row,rest);append(row,hours);
    append(row,r.leave.length?el("div",r.leave.join("\n")):"—");
    const stops=el("div");
    for(const stop of r.stops){
      const time=stop.time.replace("("," ").replace(/\)$/,"").replace(/(\d)-(?=\d)/g,"$1–");
      const use=stop.source?stop.use.replace(/(\d+)小時$/," $1 小時"):stopUseText(r.p,stop);
      const line=el("div",[time,stop.reason,use].join("｜"));
      line.className="stopItem";
      if(stop.source)line.append(stopSourceBadge(stop.source));
      const index=r.stops.filter(s=>s.day===stop.day).indexOf(stop);
      const single=r.p.stopCases?.[stop.day]?.find(s=>s.index===index);
      if(single)editAnnotation(line,r.p,{...single,day:stop.day},true);
      const choice=r.p.stopChoices?.[stop.day];
      if(choice&&r.stops.find(s=>s.day===stop.day)===stop)editAnnotation(line,r.p,{...choice,day:stop.day},true);
      stops.append(line);
    }
    if(r.calc.estimateText&&r.pending)stops.append(el("small",r.calc.estimateText));
    append(row,r.stops.length?stops:"—");
    const waiting=r.state==="review"&&business.repayment[1](r);
    const status=el("div"),tag=el("strong",waiting?"待幹部補登":states[r.state]);
    tag.className="badge "+r.state;status.append(tag);
    const reasons=r.issues.filter(s=>!s.startsWith("月休息缺 ")).flatMap(s=>s==="排休待核"&&r.differences.length?r.differences:[s])
      .concat(futureNotes(r));
    for(const text of reasons.filter(s=>s.endsWith("校正後再次異動"))){
      const flag=el("strong",text);
      flag.className="badge error";
      status.append(flag);
    }
    const other=reasons.filter(s=>!s.endsWith("校正後再次異動"));
    if(other.length)status.append(el("small",other.join("\n")));
    for(const {d,ref} of r.evidence){
      if(ref.travel&&ref.state==="符合")continue;
      const line=noticeLine(ref,true);
      line.prepend(d+" 日 ");
      if(["manual","confirmed"].includes(r.p.travel?.[d]))line.append(travelButton(r,d));
      if(ref.source&&ref.state==="工時待確認"&&!ref.hours?.length){
        const check=el("button","查簽准文");
        check.type="button";check.className="plain";
        check.disabled=working||["running","queued"].includes(current.state);
        check.onclick=()=>submit("signed",{index:r.index,day:d});
        line.append(check);
      }
      status.append(line);
    }
    append(row,status);
    body.append(row);
  }
  $("preview").classList.toggle("notesTable",notes);
  $("preview").replaceChildren(head,body);
  $("reportTitle").textContent=(notes?"備註":"基準表總表")+" · "+group.length+" 人";
  $("destination").textContent=!group.length?"沒有符合的人員":
    notes?"公假、內勤連休、停休及休息遞補，沒有項目時顯示「無」":"月輪休與休息為已登 / 應登，服勤與超勤為實際 / 每月上限（小時）。";
  const incomplete=[];
  if(notes)for(const r of group){
    const seen=new Set(), problems=new Set();
    if(r.p.noteChanges?.length)problems.add(r.p.noteChanges.join("、")+" 日原始資料變動，已保留人工備註");
    for(const [,body,date,label] of noteRows(r)){
      if(!body)continue;
      if(/待核|待補|未確認|未補回/.test(body))problems.add(date+" "+body);
      if(seen.has(date+" "+body))problems.add(date+" 重複備註");
      seen.add(date+" "+body);
      if(label?.original&&label.original[0]?.slice(0,7)!==label.original[1]?.slice(0,7)&&!date.includes("-"))problems.add("跨月日期待確認");
    }
    for(const s of r.stops||[])if(/待核|待補/.test(s.reason+s.use))problems.add(s.day+"日停休原因或用途待核");
    for(const [day,h] of Object.entries(r.remaining||{}))if(h>0&&!r.scheduledReturns.has(+day))problems.add(day+"日未休補回待核");
    if(problems.size)incomplete.push(r.p.name+"　"+[...problems].join("、"));
  }
  $("sheetWarning").hidden=!incomplete.length;
  $("sheetWarning").textContent=incomplete.join("\n");
  $("copy").onclick=()=>{
    if(!incomplete.length)return copyNotes(exportText,$("copy"));
    const check=$("copyCheck"),snapshot=exportText;
    $("copyIssues").textContent=incomplete.join("\n");
    $("copyBack").onclick=()=>check.close();
    $("copyAnyway").onclick=()=>{
      check.close();
      if(snapshot===exportText)copyNotes(snapshot,$("copy"));
      else error("備註已變更，請重新檢查。");
    };
    check.showModal();
  };
  exportText=notes?notesText(group):"";
  const add=$("addManualNote");
  add.hidden=!notes||document.body.dataset.otRole==="viewer";
  add.disabled=current.state!=="done"||!audits.some(r=>r.p.manualMember);
  add.onclick=()=>openManualNote();
  $("copy").hidden=!notes;
  $("copy").disabled=!exportText;
  $("copy").textContent=$("resetFilter").disabled?"複製全部備註":"複製篩選備註";
}
let reasonTarget;
function editReason(day,previous,isPublic=false){
  const stored=isPublic?current.publicReasons:current.restReasons;
  $("reasonTitle").textContent=isPublic?"連公 · 公假事由":"未休原因";
  $("reasonLabel").textContent=isPublic?"公假事由":"原因";
  $("reasonChoices").hidden=isPublic;
  $("reasonSearch").hidden=!isPublic||!(current.state==="done"||current.canPreviewSaved);
  $("reasonValue").maxLength=isPublic?64:40;
  $("reasonValue").placeholder=isPublic?"例如：救助複訓":"選擇上方事由或自行輸入";
  reasonTarget={month:month(),job:current.job,index:selected,personId:person().personId,day,action:isPublic?"publicReason":"restReason",previous:stored?.[selected]?.[day]||""};
  $("reasonDate").textContent=person().name+" · "+month().replace("-"," 年 ")+" 月 "+day+" 日";
  $("reasonValue").value=previous;
  $("reasonClear").hidden=!reasonTarget.previous||(!isPublic&&person().moves.some(([from])=>from===day));
  $("reasonError").textContent="";
  $("restReason").showModal();
  $("reasonValue").focus();
}
$("reasonChoices").onclick=e=>{
  if(e.target.tagName==="BUTTON")$("reasonValue").value=e.target.textContent;
};
$("reasonCancel").onclick=()=>$("restReason").close();
$("restReason").onclose=()=>{
  reasonTarget=null;
  $("reasonValue").value=$("reasonDate").textContent="";
};
$("reasonForm").onsubmit=e=>{
  e.preventDefault();
  const value=$("reasonValue").value.trim();
  const search=e.submitter===$("reasonSearch");
  if(search&&value.length<2)$("reasonError").textContent="查找通報至少需要兩個字。";
  else if(value)saveReason(value,search);
  else $("reasonError").textContent="請輸入原因。";
};
$("reasonClear").onclick=()=>saveReason("");
async function saveReason(reason,search=false){
  const target=reasonTarget;
  if(!target)return;
  const form=$("reasonForm");
  form.inert=true;
  try{
    await api("month",{...target,reason});
    const launch=search&&target===reasonTarget;
    if(target===reasonTarget)$("restReason").close();
    if(month()!==target.month||current.job!==target.job)return;
    await reload();
    if(!launch||month()!==target.month||current.job!==target.job||
       current.publicReasons?.[target.index]?.[target.day]!==reason)return;
    const p=data()?.people[target.index];
    if(!p||p.personId!==target.personId||$("supplement").open)return;
    $("addNotice").click();
    if(!supplement)return;
    supplement.origin=[p.personId,p.name,target.day];
    $("manualDay").value=target.day;
    manualPeople([supplement.origin]);
    $("searchWords").value=reason;
    sourceMode(true);
    $("searchSheets").click();
  }catch(e){
    if(target===reasonTarget)$("reasonError").textContent=e.message+" 請關閉並重新整理後再試。";
  }finally{form.inert=false;}
}
function chooseRepayment(day,reason){
  const p=person(), job=current.job, index=selected;
  const hours=p.gaps[day]||0;
  const options=repaymentDays(p,day,hours,data().rule.extra,personPlan(p));
  const prior=p.moves.find(([from])=>from===day);
  if((prior&&prior[2]!==hours)||!options.length||p.rest_sheet?.some(([from])=>from===day))return edit("transfer");
  const list=$("repayDay");
  list.replaceChildren(new Option(prior?"取消這天的補回紀錄":"選擇補回日期",""));
  for(const d of options)list.add(new Option($("month").value+"/"+String(d).padStart(2,"0"),d));
  if(prior&&options.includes(prior[1]))list.value=prior[1];
  $("repayText").textContent=delayText($("month").value,day,reason);
  $("repayNote").textContent=options.length?"本次補回 "+hours+" 小時，可與其他未休日共用同一天的剩餘時數。":
    "目前沒有可用的補回日。請先確認實際加休和每月固定加休。";
  list.onchange=()=>{$("repaySave").disabled=(!prior&&!list.value)||Number(list.value)===prior?.[1];};
  $("repaySave").disabled=true;
  $("repaySave").onclick=()=>{
    $("repay").close();
    if(current.job!==job||index!==selected)return error("資料已更新，請重新選擇日期。");
    const moves=p.moves.filter(([from])=>from!==day);
    if(list.value)moves.push([day,Number(list.value),hours,reason]);
    submit("review",{moves,restDay:day,reason});
  };
  $("repay").showModal();
}
$("repayCancel").onclick=()=>$("repay").close();
$("repay").onclose=()=>{
  $("repayText").textContent="";
  $("repaySave").onclick=null;
};
function personPlan(p){
  return matchingPlan(p,restCache?.plans);
}
function loadRest(){
  if(filingLocked())return;
  const name=$("bookPick").value;
  if(!name||bookBusy||!bookReady||restCache)return;
  const cache=restCache={name};
  api("month",{action:"restPlan",name,month:month()}).then(result=>{
    cache.plans=result.plans;
    cache.pendingRest=result.pendingRest;
    if(cache===restCache)$("bookState").textContent=pendingRestNotice(month(),result.pendingRest);
  }).catch(()=>{cache.failed=true;}).finally(()=>{
    if(cache===restCache&&data())overview();
  });
}
function correctionLabel(slots){
  if(slots==="none")return "無休息紀錄";
  if(slots==null)return "明細待核";
  return slots.length?"休"+slots.length+"（"+restText(slots).replaceAll("\n","、")+"）":"休0";
}

function showCorrections(cell,records){
  const [last]=records;
  if(correctionChanged(last)){
    const flag=el("strong","校正後再次異動");
    flag.className="badge error";
    const detail=el("div",last.at+" 已校正為"+correctionLabel(last.after)+"，目前為"+correctionLabel(last.current));
    cell.prepend(flag,detail);
  }else if(last.current==null){
    cell.prepend(el("div","校正後明細待核，請重新查詢勤務"));
  }
  const list=el("details");
  list.append(el("summary","校正紀錄（"+records.length+"）"));
  for(const record of records){
    const mode=record.mode==="schedule"?"班表差異校正":record.mode==="rotation"?"輪休錯誤修正":"休息時間校正";
    const label=slots=>record.mode!=="schedule"?correctionLabel(slots):slots==="none"?"輪休":"上班 · "+correctionLabel(slots);
    list.append(el("div",record.at+" · "+mode),el("div",label(record.before)+" → "+label(record.after)));
    if(record.checked)list.append(el("small",record.checked+" 查核 · "+correctionLabel(record.current)));
  }
  cell.append(list);
}

function showLeaveError(cell,text,source=false){
  if(!text)return;
  if(cell.textContent==="—")cell.replaceChildren();
  const flag=el("strong",source?"班表來源差異":"整日假別登打錯誤");
  flag.className=source?"badge review":"badge error";
  cell.prepend(flag,el("div",text));
}

function render(){
  const p=person();
  for(const id of ["duty","verify"])$(id).hidden=p.role==="分隊長";
  $("name").textContent=p.name+(p.number?"（"+p.number+" 番）":"");
  if(p.unitMonth)$("name").append(el("span","跨單位差勤｜本月無法查閱","unitBadge"));
  $("role").textContent=p.role+"　·　"+month().replace("-"," 年 ")+" 月";
  const audit=audits[selected];
  const hours=el("span","休息 "+audit.hours+"／"+(audit.expected??"待核")+" 小時");
  if(audit.shortage)hours.className="shortage";
  if(audit.cap?.need)hours.append("　依工時上限尚須加休 "+audit.cap.need+" 小時（依 Excel 排定）");
  if(audit.cap?.allocations.length)hours.append("　已核對加休 "+audit.cap.allocations.map(([d,h])=>d+" 日 "+h+" 小時").join("、"));
  $("summary").replaceChildren([states[audit.state],...audit.issues.filter(s=>!s.startsWith("月休息缺 ")),...futureNotes(audit),
    "月輪休 "+audit.monthly+"／"+audit.quota+" 天"].join("　")+"　",hours);
  if(p.correctableDays?.length)$("summary").append("　待執行校正 "+p.correctableDays.join("、")+" 日");
  const meta=p.verification;
  if(audit.canVerify&&meta?.record){
    const v=meta.record;
    $("summary").append(el("div","確認無誤 · "+v.actor+" · "+new Date(v.at*1000).toLocaleString("zh-TW",{timeZone:"Asia/Taipei"})+"　"+v.reason));
  }else if(audit.canVerify&&meta&&document.body.dataset.otRole!=="viewer"){
    const verify=el("button","確認無誤");
    verify.type="button";
    verify.onclick=()=>{
      const reason=prompt(p.name+"　請填寫確認原因（限 160 字），資料變更後須重新確認。");
      if(reason?.trim()&&reason.length<=160)submit("acknowledge",{index:selected,stamp:current.stamp,ref:meta.ref,revision:meta.revision,reason:reason.trim()});
    };
    $("summary").append(verify);
  }
  const outstanding=Object.values(audit.repayments).filter(v=>v.owed);
  if(audit.moves.length&&!audit.gap&&!outstanding.length)$("summary").append("　遞補已完成");
  if(p.office)$("summary").append("　內勤連休 · 紅字來源 "+p.office.source);
  for(const day of Object.keys(p.returnTravel||{}))$("summary").append(el("div",day+" 日公假已核對返程，工時依通報"));
  for(const text of audit.trainingSummary)$("summary").append(el("div",text));
  if(audit.calc.estimateText)$("summary").append("　"+audit.calc.estimateText);
  $("warnings").replaceChildren(...audit.warnings.filter(visibleWarning).map(v=>el("p",v)));
  for(const range of p.office?.ranges||[])
    $("warnings").append(el("p",`${range.span} 連續 ${range.days} 天，應使用內勤請法，請核對下方標示日期。`));
  for(const [,slots,,why,from] of p.priorRest||[])
    $("warnings").append(el("p",from+" "+why+" 未休 "+slots.length+" 小時，跨月待補（依上月查核）"));
  loadRest();
  const plan=personPlan(p);
  $("restSource").textContent=plan?"休息時間比對 · "+restCache.name+" · 依勤務日列出，凌晨時段標示翌日":
    restCache?.failed?"原排讀取失敗，請重新搜尋勤務表。":restCache?.plans?"姓名、番號未唯一對應，無法比對原排。":
    restCache?"正在讀取班表原排…":"請選擇當月勤務表以比對休息時間。";
  const redDays=holidayDays(data(),current.displayDays);
  $("days").replaceChildren(...p.top.map((upper,i)=>{
    const d=i+1, row=el("tr"), msg=[], unassigned=restCache?.pendingRest?.includes(d);
    if(!upper.trim())msg.push("基準表空白");
    else if(!/[○⊙]/.test(upper)&&!/休\s*\d/.test(upper)&&/[公△補●]\s*\d/.test(upper))msg.push("缺休息紀錄");
    const training=p.training?.[d];
    if(p.office?.coveredRests?.includes(d))msg.push(training.title+" · 差勤公假涵蓋，勤務輪休，不另計公假工時");
    else if(training?.rest)msg.push(training.title+" · 訓練指定輪休");
    if(training?.confirmed)msg.push("跨單位人工確認 · "+training.reason);
    else if(!p.unitMonth&&training?.restricted&&training.public&&!p.lower[i])msg.push("跨單位差勤未見紀錄");
    const office=p.office;
    if(office?.errors[d]){msg.push(office.errors[d]);row.className="warn";}
    if(office?.pending[d])msg.push(office.pending[d]);
    if(audit.suggestDays.includes(d))msg.push("分段公假接連補，建議改為連公");
    for(const label of office?.labels||[])if(label.day===d)msg.push(label.span+" "+label.text);
    const adjustment=changeTarget(p,d,plan);
    for(const [day,slots,kind,why,from,to] of p.rest_changes||[]){
      if(day===d&&!adjustment?.monthEnd&&(kind==="return"||kind==="away"))
        msg.push(from+" 因"+why+"未休 "+slots.length+" 小時，"+(to?"跨月補於 "+to:"跨月待補")+"（本月依原排登打）");
    }
    const repayment=audit.repayments[d];
    const covered=repayment||Object.values(audit.repayments).some(v=>v.targets.includes(d));
    if(repayment){
      msg.push(repayment.text);
      if(repayment.label==="待幹部補登")row.className="warn";
    }
    const reason=current.restReasons?.[selected]?.[d]||audit.moves.find(([src])=>src===d)?.[3]||
      (adjustment?.rows||[]).filter(r=>r[2]==="missed").map(r=>r[3]).join("、");
    if(adjustment?.pending)msg.push("異動表與原班表不符，請核對勤務日及時段");
    else if(adjustment&&!covered){
      if(!adjustment.verified)msg.push("異動表應登 "+(adjustment.target.length?restText(adjustment.target):"休0"));
    }
    const away=verifiedDeparture(p,d);
    const leaveProblem=leaveIssue(p,d);
    if(leaveProblem)msg.push(leaveProblem);
    for(const [day,h,why,to] of p.rest_sheet||[])if(day===d&&!adjustment?.monthEnd&&!repayment&&!audit.moves.some(([src])=>src===day))
      msg.push("異動表 · "+why+" "+h+" 小時"+(to?"，"+to+" 日補回待核":"，待補回"));
    const linked=audit.moves.filter(([from])=>from===d);
    const delayed=reason&&!adjustment?.monthEnd&&!carried(p,d)&&!audit.rotationDays.has(d)&&(!adjustment||adjustment.verified);
    const remaining=audit.remaining[d]||0;
    const unscheduled=audit.unscheduled[d]||0;
    if(!unassigned&&p.gaps[d]&&!repayment&&!audit.rotationDays.has(d)){
      if(d>through)msg.push("休息 · "+states.future);
      else if(unscheduled)msg.push("尚缺 "+unscheduled+" 小時");
      else if(!remaining)msg.push("已補足");
    }
    if(audit.rotationDays.has(d))msg.push("登打錯誤：輪休日不可登記休息");
    else if(!unassigned&&!(audit.restExempt.has(d)&&p.notes[d]==="空白或混合假別，待核")&&
      !travelPassed(p,d)&&plan?.[d]!=="公假"&&!hourlyDay(p,d)&&p.notes[d]&&!/^原排\d+，實登\d+$/.test(p.notes[d])&&!(plan?.[d]&&p.notes[d]==="無 Excel 原排"))msg.push(p.notes[d]);
    for(const [a,b,h] of audit.moves){
      if(a===d&&!delayed)msg.push((b>through?"預計補於 ":"補於 ")+b+" 日 "+h+" 小時");
      if(b===d)msg.push("補 "+a+" 日 "+h+" 小時");
    }
    for(const [kind,time,h,why] of p.details[d]||[])if(!away&&!["休息","輪休","月輪休","停休"].includes(kind))msg.push((kind.includes("公假")?"基準表登打 ":"")+kind+" "+time+" "+why);
    const inferred=trainingBreaks(p,d);
    if(inferred)msg.push(inferred);
    const stopLines=stopChecks(p,d,audit.stops,through);
    if(audit.rotationDays.has(d)||(d<=through&&(p.pending.includes(d)||unscheduled>0)))row.className="warn";
    const travel=travelPassed(p,d);

    if(p.travel?.[d]==="mismatch"&&!p.notices?.[d]?.some(ref=>ref.linkedDay))msg.push("路程假與登打不符");
    const publicDay=plan?.[d]==="公假";
    const {actual,expected,different,split,start,included}=restComparison(p,d,plan);
    if(different&&!delayed&&!covered)msg.unshift(split?"一般休息與班表不同，班表待核對":"休息時段不同");
    else if(expected&&!actual)msg.unshift("無登打時段可比對");
    else if(!unassigned&&!travel&&!publicDay&&!hourlyDay(p,d)&&!expected&&actual?.length&&plan&&!msg.includes("無 Excel 原排"))msg.unshift("無原排時段可比對");
    const planned=travel&&!split?"路程假":hourlyDay(p,d)&&p.duty_slots?.[d]?.length?restText(p.duty_slots[d])+" 服勤":publicDay?"公假":unassigned?"待排班":restText(expected,adjustment?.monthEnd?[]:adjustment?.rows);
    const recorded=included?restText(actual)+"（含"+restText(actual.filter(h=>h>=start))+" 路程）":
      split?restText(actual.filter(h=>h<start))+"\n"+restText(actual.filter(h=>h>=start))+"（路程）":
      actual?(actual.length?restText(actual):"未休"):/休\s*\d/.test(upper)?"時段待核":"—";
    for(const v of [d,upper||"—",attendanceText(p,d),planned,recorded,msg.join("\n")||(stopLines.length?"":"—")])row.append(el("td",v));
    if(redDays.includes(d)){
      row.cells[0].classList.add("holiday");
      row.cells[0].title=d+" 日 · 假日";
    }
    appendDayStops(row.cells[5],d,audit.stops,stopLines);
    if(p.leaveTimes?.[d])editAnnotation(row.cells[2],p,p.leaveTimes[d],false,true);
    for(const item of p.stopCases?.[d]||[])editAnnotation(row.cells[5],p,{...item,day:d},true);
    if(p.stopChoices?.[d])editAnnotation(row.cells[5],p,{...p.stopChoices[d],day:d},true);
    if(upper.trim()==="連公"){
      const entered=current.publicReasons?.[selected]?.[d]||"";
      const button=el("button",entered?"連公（"+entered+"）":"連公");
      button.type="button";
      button.className="restReasonLink";
      button.title="填寫公假事由或查找通報";
      button.disabled=["queued","running"].includes(current.state);
      button.onclick=()=>editReason(d,entered,true);
      row.cells[1].replaceChildren(button);
    }
    const short=actual?.length===1||(!actual&&/^\s*休\s*1\s*$/.test(upper));
    if(recorded==="未休"||short||(p.gaps[d]>0&&/^休[23]$/.test(upper))){
      const label=short&&!actual?"休1":recorded;
      const button=el("button",label+(reason?"（"+reason+"）":""));
      button.type="button";
      button.className="restReasonLink";
      button.title="設定未休原因";
      button.disabled=["queued","running"].includes(current.state);
      button.onclick=()=>editReason(d,reason);
      row.cells[4].replaceChildren(button);
    }
    for(const e of audit.evidence)if(e.d===d){
      if(row.cells[5].textContent==="—")row.cells[5].replaceChildren();
      row.cells[5].append(noticeLine(e.ref));
    }
    if(delayed){
      const note=el("button",linked.length?linked.map(([,to,,why])=>delayText($("month").value,d,why||reason,to,through)).join("\n"):
        delayText($("month").value,d,reason));
      note.className="restReasonLink";
      note.type="button";
      note.title="選擇補回日期";
      note.disabled=["queued","running"].includes(current.state);
      note.onclick=()=>linked.length>1?edit("transfer"):chooseRepayment(d,reason);
      if(row.cells[5].textContent==="—")row.cells[5].replaceChildren();
      row.cells[5].prepend(note,el("br"));
    }
    if(["manual","confirmed"].includes(p.travel?.[d]))row.cells[5].append(travelButton(audit,d));
    if(p.corrections?.[d]?.length)showCorrections(row.cells[5],p.corrections[d]);
    const info=audit.leaveInfo.get(d);
    if(info){
      const flag=el("strong",info.title);
      flag.className=info.title==="臨時請假"?"badge future":"badge review";
      if(row.cells[5].textContent==="—")row.cells[5].replaceChildren();
      row.cells[5].prepend(flag,el("div",info.text));
    }
    showLeaveError(row.cells[5],audit.sourceDays.get(d),true);
    showLeaveError(row.cells[5],audit.leaveErrors.get(d));
    if(different&&!delayed&&!covered)for(const i of split?[3]:[3,4])row.cells[i].className="different";
    return row;
  }));
}

function appendDayStops(target,d,stops,stopLines){
  const dayStops=stops.filter(s=>s.day===d);
  stopLines.forEach((line,i)=>{
    const source=dayStops[i]?.source;
    const entry=el("div",source?line.replace("（"+source+"）",""):line);
    if(source)entry.append(stopSourceBadge(source));
    target.append(entry);
  });
}

async function copyNotes(text,button){
  if(!text||button.textContent==="已複製")return;
  const label=button.textContent;
  try{await navigator.clipboard.writeText(text);}
  catch{
    const field=el("textarea");field.value=text;document.body.append(field);field.select();
    try{if(!document.execCommand("copy"))return error("無法複製，請允許剪貼簿存取。");}
    finally{field.remove();}
  }
  button.textContent="已複製";setTimeout(()=>{
    if(button.textContent==="已複製")button.textContent=label;
  },1800);
}
const labels={monthly:"⊙ 月輪休（天／月）",extra:"每月加休（小時）",member:"隊員每日休息（小時）",officer:"幹部每日休息（小時）"};
let ruleSnapshot;
function field(label,value,min,max){
  const box=el("label",label), input=el("input");
  input.type="number";input.required=true;input.min=min;input.max=max;input.value=value;
  box.append(input);return box;
}
function edit(mode){
  error();$("editError").textContent="";
  const p=mode==="rules"?null:person();editing=mode;
  $("editTitle").textContent=mode==="rules"?$("year").value+" 年 · 全隊查核規則":p.name+" · 休息遞補";
  $("settings").hidden=mode!=="rules";$("moves").hidden=mode==="rules";
  $("fields").replaceChildren();
  if(mode==="rules"){
    $("limits").replaceChildren();
    const {duty,overtime,annualOvertime=overtime,monthlyOvertime}=current.limits||{};
    const period=month(),keyMonth=$("month").value;
    ruleSnapshot={period,keyMonth,previousMonthlyOvertime:{...monthlyOvertime}};
    for(const [key,label,value] of [["duty","每月服勤上限（小時）",duty],
        ["overtime","每月超勤上限（小時）",annualOvertime],
        ["monthlyOvertime","所選月份超勤上限（小時）",monthlyOvertime?.[keyMonth]]]){
      const box=field(label,value??"",0,744);
      Object.assign(box.lastChild,{name:key,required:false,step:"0.01",placeholder:"未設定"});
      if(key==="monthlyOvertime"){
        box.lastChild.placeholder="沿用年度上限";
        box.lastChild.setAttribute("aria-describedby","monthlyLimitHint");
        const hint=el("small","僅套用於 "+$("year").value+" 年 "+Number(keyMonth)+" 月。清空後儲存，即沿用年度上限。");
        hint.id="monthlyLimitHint";
        const row=el("div",undefined,"monthlyLimit");
        row.append(hint,box);
        $("limits").append(row);
      }else $("limits").append(box);
    }
    for(const [key,label,value,max] of [["leaveDays","內勤連假門檻（天）",7,31],["publicMin","公假完整日門檻（小時）",8,24],
        ["dailyCredit","日假折抵（小時）",8,24],["compCredit","補休折抵（小時）",12,24],["officeCredit","內勤假折抵（小時）",8,24]]){
      const box=field(label,current.limits?.[key]??value,1,max);
      box.lastChild.name=key;
      $("limits").append(box);
    }
    const year=Number($("year").value);
    const rule=current.annual||{monthly:year>=116?3:2,extra:year>=116?0:2,member:2,officer:year>=116?4:2};
    for(const [key,label] of Object.entries(labels)){
      const box=field(label,rule[key],["member","officer"].includes(key)?1:0,key==="monthly"?31:24);
      box.lastChild.name=key;
      $("fields").append(box);
    }
  }
  $("pairs").replaceChildren();
  if(mode==="rules"){
    $("candidates").textContent="";
    $("save").textContent="儲存並重新核對全隊";
    $("editor").showModal();
    return;
  }
  $("save").textContent="儲存遞補並重新核對";
  p.moves.forEach(addPair);
  const suggested=suggestedMoves(p,data().rule.extra,personPlan(p),current.restReasons?.[selected]);
  suggested.forEach(addPair);
  $("candidates").textContent="多天可補在同一天，也可分次補回。每列填一筆原日與補回日。\n"+(suggested.length?"已帶入 "+suggested.length+" 筆建議，優先採用異動表。請核對後儲存。\n":"")+
    (Object.values(audits[selected].repayments).filter(v=>v.owed).map(v=>v.text).join("\n")||
    (audits[selected].gap?"查核日尚待補回 "+audits[selected].gap+" 小時。":"查核日無待補時數。"));
  $("editor").showModal();
}
function addPair(values){
  const p=person(),box=el("div");box.className="pair";
  const [from,to,h,reason]=values||["","","",""];
  box.append(field("原日",from,1,p.top.length),field("補回日",to,1,p.top.length),field("小時",h,1,24));
  if(!values)box.firstChild.lastChild.onchange=e=>{
    const day=+e.target.value;
    const used=[...$("pairs").children].filter(r=>r!==box&&+r.firstChild.lastChild.value===day)
      .reduce((n,r)=>n+Number(r.children[2].lastChild.value),0);
    box.children[2].lastChild.value=Math.max(0,(p.gaps[day]||0)-used)||"";
  };
  const why=el("label","延誤原因"), input=el("input");input.value=reason;input.maxLength=80;why.append(input);
  const remove=el("button","移除此筆");remove.type="button";remove.onclick=()=>box.remove();box.append(why,remove);
  $("pairs").append(box);
}
$("rules").onclick=()=>edit("rules");$("transfer").onclick=()=>edit("transfer");
$("close").onclick=()=>$("editor").close();$("add").onclick=()=>addPair();
$("changes").onsubmit=e=>{
  e.preventDefault();
  const rule=Object.fromEntries([...$("fields").querySelectorAll("input")].map(x=>[x.name,+x.value]));
  if(editing==="rules"){
    const {period,keyMonth,previousMonthlyOvertime}=ruleSnapshot;
    if(period!==month()){$("editError").textContent="月份已切換，請重新開啟查核規則。";return;}
    const limits=Object.fromEntries([...$("limits").querySelectorAll("input")].map(x=>[x.name,x.value===""?null:+x.value]));
    const override=limits.monthlyOvertime;
    limits.monthlyOvertime={...previousMonthlyOvertime};
    if(override==null)delete limits.monthlyOvertime[keyMonth];
    else limits.monthlyOvertime[keyMonth]=override;
    return submit("rules",{rule,limits,previousMonthlyOvertime});
  }
  const moves=[...$("pairs").children].map(box=>[...box.querySelectorAll("input")].map(x=>x.type==="number"?+x.value:x.value.trim()));
  const issue=moveError(person(),moves,data().rule.extra,personPlan(person()));
  if(issue){$("editError").textContent=issue;return;}
  submit("review",{moves});
};
window.addEventListener("pagehide",()=>gate(false));
window.addEventListener("pageshow",e=>{if(e.persisted)location.reload();});
api("access",{action:"status"}).then(r=>{configured=r.configured;if(r.unlocked)enter(r);else gate(!configured);}).catch(e=>error(e.message));

// Stop reports are independent of the person filters and never enqueue a query.
let stopRequest=0,stopCache=null,stopAnnual=false;
function clearStopReport(){
  stopRequest++;
  stopCache=null;
  stopAnnual=false;
  $("stopReport").replaceChildren();
}
function stopOverrides(){
  try{
    const value=JSON.parse(localStorage.getItem("sinpo.stop.categories")||"{}");
    return Object.fromEntries(Object.entries(value).filter(([k,v])=>/^[a-f0-9]{64}$/.test(k)&&typeof v==="string"));
  }catch{return {};}
}
function stopButton(label,action,style="plain"){
  const b=el("button",label,style);
  b.type="button";b.onclick=action;
  return b;
}
async function showStopReport(force=false){
  const root=$("stopReport"),snapshot=current,period=month(),annual=stopAnnual;
  if(!force&&stopCache?.snapshot===snapshot&&stopCache.annual===annual)return;
  const seq=++stopRequest;
  stopCache={snapshot,annual};
  root.replaceChildren(el("p","讀取已保存的勤務資料及 Excel 班別…"));
  const options={action:"stopReport",month:period,annual,categories:stopOverrides()};
  const valid=()=>seq===stopRequest&&current===snapshot&&period===month()&&annual===stopAnnual;
  try{
    const {report}=await api("month",options);
    if(!valid())return;
    renderStopReport(root,report,options,valid);
  }catch(e){
    if(!valid())return;
    stopCache=null;
    root.replaceChildren(el("p",e.message,"warn"),stopButton("重新讀取",()=>showStopReport(true)));
  }
}
function renderStopReport(root,r,options,valid){
  root.replaceChildren();
  const annual=options.annual,period=options.month;
  const pct=(n,total)=>total?Number((100*n/total).toFixed(1))+"%":"—";
  const avg=p=>p.days?(p.hours/p.days).toFixed(2):"—";
  const byHours=values=>Object.entries(values).sort((a,b)=>b[1]-a[1]);
  const personText=p=>(p.number?p.number+" 番 ":"")+p.name;
  const reasonText=p=>byHours(p.reasons).map(([k,v])=>k+" "+v+"h").join("、")||"—";
  function box(parent,title,cls=""){
    const part=el("section",undefined,"stopBox "+cls);
    part.append(el("h3",title));parent.append(part);
    return part;
  }
  function table(parent,head,rows){
    const scroller=el("div",undefined,"stopScroll"),t=el("table");
    for(const [i,values] of [head,...rows].entries()){
      const row=el("tr");
      for(const v of values){
        const td=el(i?"td":"th");
        td.append(v??"—");row.append(td);
      }
      t.append(row);
    }
    scroller.append(t);parent.append(scroller);
    return scroller;
  }
  const header=el("div",undefined,"stopHead");
  header.append(el("h2",period+(annual?" 年度累計":" 停休統計表")));
  const periods=el("div",undefined,"segments reportSwitch");
  periods.setAttribute("role","group");
  periods.setAttribute("aria-label","停休統計期間");
  for(const [scope,label] of [[false,"當月"],[true,"年度累計"]]){
    const b=stopButton(label,()=>{stopAnnual=scope;showStopReport();},"");
    b.setAttribute("aria-pressed",String(annual===scope));periods.append(b);
  }
  header.append(periods);
  const download=stopButton("匯出 Excel",async()=>{
    download.disabled=true;
    try{
      const x=await api("month",{...options,export:true});
      if(!valid())return;
      const a=el("a");
      a.href=URL.createObjectURL(new Blob([Uint8Array.from(atob(x.workbook),c=>c.charCodeAt(0))],
        {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
      a.download="停休統計表_"+period+(annual?"_年度累計":"")+".xlsx";
      a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    }catch(e){if(valid())error(e.message);}
    finally{download.disabled=false;}
  });
  header.append(download);
  const last=r.months.at(-1);
  root.append(header,el("p","已查 "+r.people.length+" 人 · 不套用左側篩選 · "+
    (annual?"已取得 "+r.months.length+" 個月份":"查核至 "+last.through+" 日")+" · 最後資料 "+last.queried.replace("T"," "),"stopHint"));
  if(r.missing.length)root.append(el("p","缺少 "+r.missing.map(m=>m.slice(-2)).join("、")+" 月，累計僅包含已取得資料。","warn"));
  for(const msg of r.notes)root.append(el("p",msg,"warn"));
  const hasSummary=r.rows.some(v=>v.source==="基準表日計");
  if(hasSummary)root.append(el("p","部分日期只有日計，每人每日算一筆。缺少的事由及時段沒有推估。","warn"));
  const details=el("section",undefined,"stopBox");
  function drill(title,match){
    const rows=r.rows.filter(match);
    details.replaceChildren(el("h3",title+" · "+rows.length+" 筆"));
    details.append(stopButton("全部明細",()=>drill("全部停休",()=>true)),
      stopButton("僅看待核",()=>drill("待核明細",e=>e.warning)));
    details.append(el("p","分類依基準表原始事由。調整後在本瀏覽器套用相同事由，保留原文。","stopHint"));
    function classify(e){
      if(!e.key)return e.category;
      const select=el("select");
      select.setAttribute("aria-label",e.date+" "+personText(e)+" 停休分類");
      select.add(new Option("自動 · "+e.category,""));
      for(const k of r.groups)select.add(new Option(k,k));
      select.value=options.categories[e.key]||"";
      select.onchange=()=>{
        const map=stopOverrides();
        if(select.value)map[e.key]=select.value;else delete map[e.key];
        try{
          if(Object.keys(map).length>256)throw new Error();
          localStorage.setItem("sinpo.stop.categories",JSON.stringify(map));
          showStopReport(true);
        }catch{select.value=options.categories[e.key]||"";error("瀏覽器無法儲存分類，請檢查儲存權限或分類筆數。");}
      };
      return select;
    }
    if(!rows.length)details.append(el("p","沒有符合的停休紀錄。"));
    else table(details,["勤務日","人員","班別","時段","計入","用途","基準表事由","分類","核對","用途來源"],rows.map(e=>[
      e.date,personText(e),e.team,e.span||"待核",e.hours?e.hours+"h":"未計入（原 "+e.raw+"h）",
      e.use,e.reason||"待補",classify(e),e.warning||"符合",stopSourceBadge(e.purposeSource)
    ])).classList.add("stopDetails");
    details.scrollIntoView({block:"nearest"});
  }
  const cards=el("div",undefined,"stopCards");
  for(const [title,value,match] of [
    ["全隊停休",r.hours+" h",()=>true],["停休筆數",r.count,e=>e.hours],["停休人數",r.active,e=>e.hours],
    ["超勤加班費",r.paid+" h",e=>e.use==="超勤加班費"],["補休",r.comp+" h",e=>e.use==="補休"],
    ["用途待核",r.pending+" h",e=>e.use==="用途待核"]]){
    const b=stopButton(title,()=>drill(title,match),"stopMetric");
    b.append(el("strong",value));cards.append(b);
  }
  root.append(cards);
  const warnings=r.rows.filter(e=>e.warning);
  const inspect=stopButton("查核提醒 "+warnings.length+" 筆 · 未計入 "+r.rows.filter(e=>!e.hours).length+" 筆",
    ()=>drill("查核提醒",e=>e.warning),warnings.length?"warn":"plain");
  root.append(inspect);
  if(!annual){
    const prev=r.previous;
    root.append(el("span",prev?"上月 "+prev.hours+" h（截至 "+prev.through+" 日） · 差額 "+
      (r.hours>prev.hours?"+":"")+(r.hours-prev.hours)+" h"+(last.through!==last.end||prev.through!==prev.end?" · 非完整月":""):"上月無可比資料","stopHint"));
  }
  const grid=el("div",undefined,"stopGrid");root.append(grid);
  const reasons=box(grid,"原因分布"),rank=box(grid,"停休時數前三名");
  if(!r.hours){reasons.append(el("p","無已確認時數"));rank.append(el("p","尚無排名"));}
  for(const [key,h] of byHours(r.reasons)){
    const bar=stopButton(key,()=>drill(key,e=>e.category===key),"stopBar");
    const track=el("span"),fill=el("i");fill.style.width=pct(h,r.hours);track.append(fill);
    bar.append(track,el("b",h+" h"),el("small",pct(h,r.hours)));reasons.append(bar);
  }
  if(r.hours){
    const raw=el("details"),sum=el("summary","基準表原始事由總時數");
    raw.append(sum);
    const totals=new Map();
    for(const e of r.rows)if(e.hours)totals.set(e.reason,(totals.get(e.reason)||0)+e.hours);
    for(const [key,h] of [...totals].sort((a,b)=>b[1]-a[1])){
      const label=key||"事由待補";
      raw.append(stopButton(label+" · "+h+" h",()=>drill(label,e=>e.reason===key)));
    }
    reasons.append(raw);
  }
  let place=0;
  const pick=p=>drill(personText(p),e=>e.id===p.id);
  r.people.forEach((p,i)=>{
    if(!i||p.hours!==r.people[i-1].hours)place=i+1;
    if(!p.hours||place>3)return;
    const line=stopButton("",()=>pick(p),"stopRank");
    line.title="第 "+place+" 名 · 查看個人停休明細";
    line.append(el("strong",place),el("b",personText(p)),el("b",p.hours+" h"),
      el("small",reasonText(p)+" · "+p.count+" 筆 · 加班費 "+p.paid+"h / 補休 "+p.comp+"h"));
    rank.append(line);
  });
  const shifts=box(root,"兩班比較");
  table(shifts,["班別","時數","筆數","勤務人日","每勤務日","救護占比","加班費","補休","用途待核"],
    ["A班","B班","幹部","待核"].filter(k=>r.teams[k]).map(k=>{
      const g=r.teams[k];
      return [stopButton(k,()=>drill(k,e=>e.team===k)),g.hours,g.count,g.days,avg(g),pct(g.rescue,g.hours),g.paid,g.comp,g.pending];
    }));
  shifts.append(el("p","依各月 Excel 輪休基準表歸班。每勤務日＝停休時數 ÷ 截至查核日有休息登記的上班人日，含休 0。","stopHint"));
  if(annual){
    const months=box(root,"歷月趨勢");
    table(months,["月份","查核至","停休時數","與上月差額","救護","火警","事由待補","加班費","補休","用途待核"],r.months.map((m,i)=>{
      const prev=r.months[i-1];
      const diff=prev&&+prev.month.slice(-2)===+m.month.slice(-2)-1?m.hours-prev.hours:"—";
      return [stopButton(m.month,()=>drill(m.month,e=>e.date.startsWith(m.month))),m.through+" 日",m.hours,diff,
        m.rescue,m.reasons["火警"]||0,m.reasons["事由待補"]||0,m.paid,m.comp,m.pending];
    }));
  }
  const trend=box(root,"每日停休 · 全部與救護");
  const daily=el("div",undefined,"stopDaily");trend.append(daily);
  function drawDays(m){
    daily.replaceChildren();
    const ds=r.daily.filter(d=>d.date.startsWith(m)),peak=Math.max(1,...ds.map(d=>d.hours));
    for(const d of ds){
      const b=stopButton("",()=>drill(d.date,e=>e.date===d.date),"stopDay");
      b.title=d.date+" · 全部 "+d.hours+" h · 救護 "+d.rescue+" h";
      b.setAttribute("aria-label",b.title);
      const track=el("i"),bar=el("span"),rescue=el("span");
      bar.style.height=pct(d.hours,peak);rescue.style.height=pct(d.rescue,peak);track.append(bar,rescue);
      const day=el("small",d.date.slice(-2));if(d.holiday)day.className="stopRed";
      b.append(el("small",d.hours),track,day);daily.append(b);
    }
  }
  if(annual){
    const select=el("select");select.setAttribute("aria-label","每日趨勢月份");
    for(const m of r.months)select.add(new Option(m.month,m.month));
    select.value=last.month;select.onchange=()=>drawDays(select.value);trend.firstChild.append(select);
  }
  drawDays(last.month);
  const split=[false,true,null].map((flag,i)=>{
    const ds=r.daily.filter(d=>d.holiday===flag);
    if(!ds.length)return "";
    const h=ds.reduce((n,d)=>n+d.hours,0);
    return ["平日","紅字日","日曆待核"][i]+" "+h+"h / "+ds.length+" 天";
  }).filter(Boolean);
  trend.append(el("p","藍色為全部，青色為其中救護時數。"+(annual?"累計期間":"本月")+" · "+split.join(" · "),"stopHint"));
  const heat=box(root,"停休時段 · 每小時累計"),strip=el("div",undefined,"stopHeat");
  const max=Math.max(1,...r.heat);
  for(let i=0;i<24;i++){
    const hour=(i+8)%24,label=String(hour).padStart(2,"0"),h=r.heat[hour];
    const cell=stopButton(label+"時",()=>drill(label+" 時",e=>e.hours&&e.slots.includes(hour)),"stopHour");
    cell.style.setProperty("--level",pct(h,max));cell.append(el("b",h));strip.append(cell);
  }
  heat.append(strip,el("p","08 時至翌日 08 時 · 跨時段逐小時分配 · 缺時段未分配 "+r.unplaced+" h","stopHint"));
  const persons=box(root,"全隊個人統計");
  const sort=el("select");sort.setAttribute("aria-label","個人統計排序");
  for(const [k,label] of [["hours","總時數"],["count","次數"],["average","每勤務日平均"],["number","番號"]])
    sort.add(new Option(label,k));
  persons.firstChild.append(sort);
  const search=el("input");search.placeholder="搜尋番號或姓名";search.type="search";search.setAttribute("aria-label",search.placeholder);
  persons.firstChild.append(search);
  const target=el("div");persons.append(target);
  function drawPeople(){
    const needle=search.value.normalize("NFKC").trim();
    const value=p=>sort.value==="average"?(p.days?p.hours/p.days:-1):sort.value==="number"?-Number(p.number):p[sort.value];
    const people=r.people.filter(p=>/^\d+番?$/.test(needle)?+p.number===parseInt(needle,10):p.name.includes(needle))
      .sort((a,b)=>value(b)-value(a)||+a.number-+b.number);
    target.replaceChildren();
    const cats=byHours(r.reasons).map(([k])=>k);
    table(target,["人員","班別","筆數","總時數","勤務日","日均",...cats,"加班費","補休","待核"],people.map(p=>[
      stopButton(personText(p),()=>pick(p)),p.teams.join("、"),p.count,p.hours,p.days,avg(p),
      ...cats.map(k=>p.reasons[k]||0),p.paid,p.comp,p.pending]));
  }
  search.oninput=sort.onchange=drawPeople;drawPeople();
  root.append(details);
  details.append(stopButton("查看全部停休明細與分類",()=>drill("全部停休",()=>true)));
}

// The operation page has a separate month and never starts a duty query.
let opSequence=0, opData=[], opPeriod="";
const opFields=["Person","Day","Actor","Kind","Status"];
function operationFilters(){
  return Object.fromEntries(opFields.map(k=>[k.toLowerCase(),$("op"+k).value]));
}
function operationMatches(row,query){
  if(!query)return true;
  const person=query.trim();
  if(!person)return false;
  const normalize=value=>String(value).trim().replace(/[０-９]/g,c=>String(c.charCodeAt(0)-0xFF10))
    .match(/^([0-9]+)\s*番?$/)?.[1].replace(/^0+/,"");
  const number=normalize(person);
  return number===undefined?row.name.includes(person):!!number&&normalize(row.number)===number;
}
function operationText(value){
  if(!value)return "—";
  if(!/^[{[]/.test(value))return value;
  try{
    const labels={title:"名稱",reference:"依據",start:"起日",end:"迄日",hours:"時數",rests:"輪休",
      members:"人員",active:"啟用",restricted:"限制",checks:"確認",leave:"假別",rule:"規則",limits:"上限"};
    const show=v=>Array.isArray(v)?v.map(show).join("、")||"無":
      typeof v==="boolean"?(v?"是":"否"):v&&typeof v==="object"?
      Object.entries(v).map(([k,x])=>(labels[k]||k)+"　"+show(x)).join("\n"):String(v??"未設定");
    return show(JSON.parse(value));
  }catch{return value;}
}
function operationCard(r){
  const item=el("article"), title=el("div",undefined,"opTitle");
  const person=[r.number?r.number+" 番":"",r.name,r.day?r.day+" 日":""].filter(Boolean).join("　");
  title.append(el("strong",person||r.kind),el("span",r.status,
    ["失敗","待確認","未確認"].includes(r.status)?"opWarn":"opBadge"));
  item.append(title,el("small",[r.at,r.actor,person?r.kind:"",r.source,r.finished?"結束 "+r.finished:""].filter(Boolean).join(" · ")));
  if(r.before||r.target||r.after){
    const grid=el("div",undefined,"opValues");
    for(const [key,label] of [["before","修改前"],["target","預計修改"],["after","實際結果"]]){
      const field=el("div");
      field.append(el("small",label),el("div",operationText(r[key])||"—"));
      grid.append(field);
    }
    item.append(grid);
  }
  if(r.reason)item.append(el("p",r.reason,"opWarn"));
  return item;
}
function renderOperations(){
  const f=operationFilters(),list=$("opList"),batches=new Map();
  let count=0,attention=0;
  for(const r of opData){
    if(!operationMatches(r,f.person))continue;
    if(["day","actor","kind","status"].some(k=>f[k]&&String(r[k])!==f[k]))continue;
    if(!batches.has(r.batch))batches.set(r.batch,[]);
    batches.get(r.batch).push(r);
    count++;
    if(["待確認","失敗","未確認"].includes(r.status))attention++;
  }
  $("opSummary").textContent=opPeriod+"　"+batches.size+" 批 · "+count+" 筆"+(attention?"　"+attention+" 筆需核對":"");
  $("opExport").disabled=!count;
  list.replaceChildren();
  if(!count)list.append(el("p",opData.length?"沒有符合篩選條件的紀錄。":"這個月尚無操作紀錄。"));
  let index=0;
  for(const rows of batches.values()){
    const group=el("details"),summary=el("summary"),first=rows[0];
    const kinds=[...new Set(rows.map(r=>r.kind))],actors=[...new Set(rows.map(r=>r.actor))];
    const warn=rows.some(r=>["待確認","未確認","失敗"].includes(r.status));
    summary.append(el("time",first.at),el("strong",kinds.join("、")),el("span",actors.join("、")),
      el("span",rows.length+" 筆"+(warn?" · 待核對":""),warn?"opWarn":""));
    group.append(summary);
    let built=false;
    group.ontoggle=()=>{
      if(!group.open||built)return;
      built=true;
      for(const r of rows)group.append(operationCard(r));
    };
    group.open=index++===0&&rows.length<=12;
    list.append(group);
  }
  list.scrollTop=0;
}
async function loadOperations(download=false){
  const dialog=$("operationPage"),seq=++opSequence;
  const [year,m]=$("opMonth").value.split("-");
  $("opExport").disabled=true;
  if(!download){
    opData=[];$("opList").replaceChildren();
    for(const id of opFields)$("op"+id).value="";
  }
  if(!m||+year<2011||+year>2110){$("opSummary").textContent="請選擇有效月份";return;}
  opPeriod=(+year-1911)+"-"+m;
  $("opSummary").textContent=download?"正在建立 Excel…":"正在讀取紀錄…";
  try{
    const result=await api("month",{action:"operations",month:opPeriod,export:download,filters:download?operationFilters():{}});
    if(seq!==opSequence||!dialog.open)return;
    if(download){
      const a=el("a");
      a.href=URL.createObjectURL(new Blob([Uint8Array.from(atob(result.workbook),c=>c.charCodeAt(0))],
        {type:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}));
      a.download="超勤操作紀錄_"+opPeriod+".xlsx";
      a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    }else{
      opData=result.rows;
      for(const [key,label] of [["day","全部日期"],["actor","全部帳號"],["kind","全部類型"],["status","全部狀態"]]){
        const values=[...new Set(opData.map(r=>r[key]).filter(Boolean))].sort((a,b)=>String(a).localeCompare(String(b),"zh-TW",{numeric:true}));
        $("op"+key[0].toUpperCase()+key.slice(1)).replaceChildren(new Option(label,""),...values.map(v=>new Option(v+(key==="day"?" 日":""),v)));
      }
    }
    renderOperations();
  }catch(e){
    if(seq===opSequence){$("opSummary").textContent=e.message;$("opExport").disabled=!opData.length;}
  }
}
function closeOperations(){
  ++opSequence;opData=[];opPeriod="";
  const dialog=$("operationPage");
  if(dialog.open)dialog.close();
  $("opList").replaceChildren();$("opSummary").textContent="";
  $("opPerson").value="";
  for(const id of opFields.slice(1))$("op"+id).replaceChildren();
  if(account&&!account.temporary)$("otViewport").content="width=1440";
}
$("operationOpen").onclick=()=>{
  const [year,m]=month().split("-");
  $("opMonth").value=(+year+1911)+"-"+m;
  $("otViewport").content="width=device-width, initial-scale=1";
  $("operationPage").showModal();
  loadOperations();
};
$("opClose").onclick=closeOperations;
$("operationPage").oncancel=e=>{e.preventDefault();closeOperations();};
$("opMonth").onchange=$("opRefresh").onclick=()=>loadOperations();
$("opExport").onclick=()=>loadOperations(true);
for(const k of opFields)$("op"+k).oninput=renderOperations;
$("opReset").onclick=()=>{for(const k of opFields)$("op"+k).value="";renderOperations();};

// A reported person or stage is progress, never a receipt for an individual date.
function activityPhase(text,state){
  if(/回查|回讀|重新讀取勤務基準表/.test(text))return "readback";
  if(/同步/.test(text))return "sync";
  if(/等待|排隊/.test(text))return "wait";
  if(/登入|瀏覽器|下載|取得|讀取/.test(text))return "read";
  return state==="writing"?"write":"read";
}
function activityRow(entry,text){
  if(entry.status!=="處理中")return entry.status;
  const person=text.match(/(\d+)\s*番(.*)/);
  if(!person||+person[1]!==+entry.number)return "等待中";
  const days=person[2].match(/\d+/g);
  if(days&&!days.some(d=>+d===entry.day))return "等待中";
  return /校正|登打|送出/.test(text)?"登打中":"核對中";
}
function activityWarning(quiet,age,finished,idle=false,readback=false){
  if(finished)return "";
  if(age>=90)return "公務機連線尚未確認，請勿重複送出。";
  if(readback&&quiet>=30)return "正在等待總表回查，已登打的項目不會重送。";
  if(quiet>=90&&idle)return "公務機已回報待命，尚未收到登打結果。請勿重送，等候回查。";
  if(quiet>=90)return "已超過 90 秒沒有新進度，請檢查公務機狀態，勿重複送出。";
  return quiet>=30?"這個步驟已超過 30 秒，仍在等候回報。":"";
}
let activity=null;
const taskTitles={scheduled:"每日更新",running:"勤務查詢",selectedRest:"回查原勾選日期",query:"全隊勤務查詢",duty:"個人勤務查詢",verify:"本人差勤輔助查詢",missing:"補查缺漏",
  excelOnly:"重新讀取 Excel",initial:"月初預排",sheetInitial:"GSheet 預排",sheet:"GSheet 預覽",
  dutyView:"查詢勤務",revision:"智慧校正",rest:"休息校正",rotation:"輪休校正",schedule:"班表校正"};
function resetActivity(){
  if(!activity)return;
  clearInterval(activity.clock);
  $("year").disabled=$("month").disabled=working;
  activity=null;
  $("taskPanel").close();
  $("taskDock").hidden=true;
  $("taskRows").replaceChildren();
  for(const id of ["taskName","taskStep","taskHint","taskPulse","taskAlert","dockName","dockStep"])$(id).textContent="";
}
function expandActivity(){
  if(!activity)return;
  $("taskDock").hidden=true;
  if(!$("taskPanel").open)$("taskPanel").showModal();
}
function foldActivity(){
  if(!activity)return;
  if(activity.finished){resetActivity();return;}
  $("taskPanel").close();
  if(activity.team&&$("teamDialog").open)$("teamDialog").close();
  $("taskDock").hidden=false;
}
$("taskDock").onclick=expandActivity;
$("taskPanel").oncancel=e=>{e.preventDefault();foldActivity();};
$("taskFold").onclick=foldActivity;
$("taskResult").onclick=()=>{
  const mode=activity?.mode;
  resetActivity();
  if(mode&&!$("teamDialog").open)openTeam(false,mode);
};
function beginActivity(mode,team=false,writing=false){
  resetActivity();
  const start=Date.now();
  $("year").disabled=$("month").disabled=true;
  const a=activity={mode,team,writing,start,changed:start,seen:new Set(),phase:"wait"};
  $("taskDetails").hidden=$("taskResult").hidden=true;
  $("taskFold").textContent="縮小";
  $("taskPeriod").textContent=month().replace("-"," 年 ")+" 月";
  $("taskName").textContent=$("dockName").textContent=(taskTitles[mode]||"勤務作業")+(writing?" · 正式登打":"");
  $("taskHint").textContent=writing?"確認回查結果前請勿重複送出。縮小後仍會繼續執行。":"縮小後可以繼續查看其他資料。";
  a.clock=setInterval(tickActivity,1000);
  setActivity(a,"正在送出要求…","wait");
  expandActivity();
  return a;
}
function tickActivity(){
  const a=activity;
  if(!a)return;
  const now=a.ended||Date.now(),secs=Math.max(0,Math.floor((now-a.start)/1000));
  const duration=String(Math.floor(secs/60)).padStart(2,"0")+":"+String(secs%60).padStart(2,"0");
  $("taskClock").textContent=(a.finished?"耗時 ":"已經過 ")+duration;
  $("dockTime").textContent=duration;
  const age=a.beat?Math.max(0,Math.floor((now-a.beat)/1000)):null;
  $("taskPulse").textContent=a.finished?"作業結束":age===null?"等候公務機回報":"公務機最後回報 · "+age+" 秒前";
  const warning=a.network||activityWarning((now-a.changed)/1000,age,a.finished,a.idle,a.phase==="readback");
  $("dockStep").textContent=warning||$("taskStep").textContent;
  $("taskAlert").hidden=!warning;
  $("taskAlert").textContent=warning;
  for(const id of ["taskPanel","taskDock"]){
    $(id).dataset.phase=warning?"slow":a.phase;
    $(id).dataset.complete=String(!!a.finished);
  }
}
function setActivity(a,text,phase,count="",fraction=null,pulse=null){
  if(!a||activity!==a||a.finished)return;
  const key=[text,count,phase].join("|");
  if(a.key!==key){a.changed=Date.now();a.key=key;}
  if(pulse?.now){
    const since=t=>Date.now()-Math.max(0,pulse.now-t)*1000;
    a.idle=a.writing&&pulse.worker==="idle"&&phase!=="readback";
    if(pulse.reported)a.beat=since(pulse.reported);
    if(pulse.changed&&(pulse.code||!a.changedAt||a.changedAt!==text)){
      a.changed=since(pulse.changed);a.changedAt=text;
    }
    if(pulse.started)a.start=Math.min(a.start,since(pulse.started));
  }
  a.network="";
  a.phase=phase;
  $("taskStep").textContent=$("dockStep").textContent=text;
  $("taskCount").textContent=count;
  if(fraction==null)$("taskMeter").removeAttribute("value");
  else $("taskMeter").value=fraction;
  tickActivity();
}
function endActivity(a,ok,text,preview=false){
  if(!a||activity!==a||a.finished)return;
  setActivity(a,text,ok?"ok":"problem","",ok?1:0);
  a.finished=true;a.ended=Date.now();
  clearInterval(a.clock);
  $("year").disabled=$("month").disabled=working;
  $("taskFold").textContent="關閉";
  $("taskHint").textContent=ok?(preview?"預覽完成，請核對結果。":"已完成本次作業。"):
    a.writing?"有未確認的登打，請先核對結果，勿重複送出。":"請核對作業狀態。";
  $("taskResult").hidden=!a.team||$("teamDialog").open;
  tickActivity();
  if(preview&&ok&&$("teamDialog").open)resetActivity();
}
function activityValue(raw){
  if(!raw)return "—";
  if(!raw.startsWith("{"))return raw;
  try{
    return Object.entries(JSON.parse(raw)).filter(([,v])=>v&&v!=="空白").map(([k,v])=>k+" "+v).join(" · ")||"空白";
  }catch{return raw;}
}
function activityDetails(a,entries,text){
  if(!entries?.length)return;
  $("taskDetails").hidden=false;
  const list=$("taskRows"),rows=[];
  let verified=0,uncertain=0;
  for(const e of entries){
    const key=e.number+"-"+e.day;
    let state=activityRow(e,text);
    if(state==="已確認")verified++;
    const problem=state==="未確認"||state==="回查不符";
    if(problem)uncertain++;
    if(state==="核對中"||state==="登打中")a.seen.add(key);
    else if(state==="等待中"&&a.seen.has(key))state="等待回查";
    const tr=el("tr");
    tr.dataset.status=state==="已確認"?"ok":problem?"problem":state.endsWith("中")&&state!=="等待中"?"active":"";
    const receipt=activityValue(e.actual);
    const result=(state==="已確認"||state==="回查不符")&&e.actual&&!receipt.startsWith("逐筆回查相符")?state+" · "+receipt:state;
    for(const v of [e.number+" 番",e.day+" 日",activityValue(e.prior),e.target||"空白",result])tr.append(el("td",v));
    rows.push(tr);
  }
  list.replaceChildren(...rows);
  $("taskTally").textContent="已確認 "+verified+"／"+entries.length+" 筆"+(uncertain?" · 未確認 "+uncertain+" 筆":"");
}

function readActivity(a,p,text,phase){
  const count=p?.total?p.count+"／"+p.total+(p.code==="notice"?" 個月":" 人"):"";
  const step=p?.code==="syncBase"?"同步基準表差勤":liveSteps.find(s=>s[0]===p?.code)?.[1];
  const label=step&&p.code!=="finish"?text+" · "+step:text;
  setActivity(a,label+(p?.number?" · "+p.number+" 番":""),phase||activityPhase(label),count,
              p?.total?p.count/p.total:null,p);
}
function monthActivity(row){
  const a=activity;
  if(!a||a.team||a.finished||!a.accepted)return;
  if(a.job&&a.job!==row.job)return endActivity(a,false,"已切換查核作業，請查看最新總表");
  if(!row.job||row.job===a.previous)return;
  a.job=row.job;
  if(["queued","running"].includes(row.state)){
    const label=row.state==="queued"?"等待公務機接單":a.mode==="excelOnly"?"重新讀取 Excel":"正在查詢";
    readActivity(a,row.progress,label);
  }else endActivity(a,row.state==="done",row.state==="done"?"查詢完成，已更新總表":row.info||"查詢未完成");
}
async function followTeam(a,target,job){
  let misses=0;
  while(a===activity){
    let r;
    try{
      r=await api("team",{action:"read",activity:true});
      misses=0;
    }catch(e){
      if(a!==activity)return;
      if(++misses>3)throw e;
      a.network="暫時無法讀取進度，正在重新連線，請勿重複送出。";
      tickActivity();
      await new Promise(resolve=>setTimeout(resolve,3000));
      continue;
    }
    if(a!==activity)return;
    if(!r.job||(job&&r.job!==job)||r.month!==target.month||r.mode!==target.mode||r.leader!==target.leader)
      throw new Error("作業已變更，請核對最新結果。");
    job=r.job;
    const pulse=r.activity,entries=pulse?.entries||[],follow=pulse?.follow;
    const pending=["queued","running"].includes(follow?.state);
    const busy=["queued","previewing","confirmed","writing"].includes(r.state);
    const text=r.state==="confirmed"?"等待公務機接單":r.info==="公務機正在逐人登打"?
      "等待公務機回報首筆登打進度":r.info||teamLabel(r);
    const signature=[r.state,r.updated,follow?.state,entries.length,text].join("|");
    if(signature!==a.last){
      activityDetails(a,entries,busy?text:"");
      a.last=signature;
    }
    if(!busy&&!pending){
      const ok=["ready","done"].includes(r.state)&&(!follow||follow.state==="done")&&
               entries.every(e=>e.status==="已確認");
      const label=follow&&follow.state!=="done"?"明細回查未完成，請核對總表":
        entries.some(e=>e.status==="回查不符")?"回查與登打目標不符，請核對明細":
        !ok?"作業未完成，請核對結果":a.writing?"登打及回查完成":r.state==="ready"?"預覽完成，等待確認":"比對完成";
      endActivity(a,ok,label,!a.writing);
      if(!$("teamDialog").open){showTeamLive(r);reload();}
      return r;
    }
    if(pending){
      const confirmed=entries.filter(e=>e.status==="等待回查").length;
      const prefix=confirmed?"登打已確認 "+confirmed+" 筆 · ":"";
      const step=follow.progress?.retry?"重新回查總表":follow.state==="queued"?"等待回查勾選日期":"正在回查勤務明細";
      readActivity(a,follow.progress,prefix+step,"readback");
    }else{
      const current=text.match(/(?:預覽|核對)\s*(\d+)[／/](\d+)/);
      const count=current?"第 "+current[1]+"／"+current[2]+" 人":entries.length?"共 "+entries.length+" 筆":"";
      setActivity(a,text,activityPhase(text,r.state),count,null,pulse);
    }
    await new Promise(resolve=>setTimeout(resolve,2500));
  }
}
