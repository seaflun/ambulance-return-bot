"use strict";
const $ = id => document.getElementById(id);
const el = (tag, value) => {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  return node;
};
let current = {}, selected = 0, lastReport = "1", tab = "1", filter = "all", editing, setup, configured;
let timer, expiry, version = 0, working = false, officerTimer, rosterVersion=0, exportText="";
let assigned="",savingDaily=false;
function dailyState(){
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
function queryState(){
  dailyState();
  const busy=["queued","running"].includes(current.state);
  $("rules").disabled=busy||working||!current.state;
  $("leader").disabled=busy||working||!$("leader").options.length;
  $("query").disabled=busy||working||!$("leader").value||!current.state;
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
  }catch(e){if(seq===rosterVersion)error(e.message);}
  if(seq!==rosterVersion)return;
  if(response){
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
  const r = await fetch("/admin/overtime/"+path, {method:"POST",cache:"no-store",
    headers:{"Content-Type":"application/json","X-Sinpo-Overtime":"1"},body:JSON.stringify(payload)});
  if (!r.ok) {
    if ((path==="month"||path==="team") && r.status===403) gate(false);
    throw new Error(code[r.status] || "無法連線至超勤服務，請稍後再試。");
  }
  return r.json();
}
let teamTimer, teamSeq=0, reviewed=null, teamBusy=false;
const teamTarget=()=>({month:month(),leader:$("leader").value,mode:$("teamMode").value});
function resetTeam(){
  clearTimeout(teamTimer);teamSeq++;reviewed=null;
  $("cleanupList").replaceChildren();
  $("teamConfirm").disabled=true;
  $("teamPreview").disabled=true;
  $("teamOutput").hidden=true;
  for(const id of ["teamOutput","teamState","teamError","teamTarget"])$(id).textContent="";
}
function showTeamTarget(){
  const target=teamTarget();
  $("teamTarget").textContent=target.month.replace("-"," 年 ")+" 月　"+(target.leader||"請先選擇幹部");
  const cleanup=target.mode==="cleanup";
  $("teamPreview").textContent=cleanup?"查找輪休錯誤":"預覽全隊差異";
  $("teamConfirm").classList.toggle("destructive",cleanup);
  $("teamConfirm").textContent=cleanup?"確認刪除 0 筆":"確認逐人登打";
  $("teamHelp").textContent=cleanup?
    "勾選後按一次確認即執行。只刪除 ○、⊙ 當天誤登的休息（含休 0），保留輪休及停休。逐筆回查，資料變動就跳過。":target.mode==="initial"?
    "只補空白。08:00 起暫排 2 小時，116 年起幹部 4 小時。排除實習生。":
    "只替換值班台已記錄且仍一致的暫排。保留休 0、人工更正及未排日期。";
}
const selectedIds=()=>Array.from($("cleanupList").querySelectorAll("input:checked"),box=>box.value);
$("cleanupList").onchange=()=>{
  const count=selectedIds().length;
  $("teamConfirm").disabled=!reviewed||!count;
  $("teamConfirm").textContent="確認刪除 "+count+" 筆";
};
async function teamRequest(action){
  if(teamBusy&&action!=="read")return;
  const target=teamTarget(), job=reviewed, seq=++teamSeq;
  clearTimeout(teamTimer);
  const selected=selectedIds();
  if(action==="confirm"&&target.mode==="cleanup"&&!selected.length)return;
  $("cleanupList").replaceChildren();
  reviewed=null;teamBusy=true;
  $("teamConfirm").disabled=$("teamPreview").disabled=$("teamMode").disabled=true;
  $("teamError").textContent="";
  showTeamTarget();
  try{
    if(action!=="read")await api("team",{...target,action,job,selected});
    const r=await api("team",{action:"read"});
    if(seq!==teamSeq||!$("teamDialog").open)return;
    const busy=["queued","previewing","confirmed","writing"].includes(r.state);
    const same=r.month===target.month&&r.leader===target.leader&&r.mode===target.mode;
    $("teamState").textContent=r.state==="empty"?"尚未預覽":
      r.month+" · "+r.leader+" · "+(r.mode==="cleanup"?"輪休錯誤修正":r.mode==="initial"?"月初預排":"校正休息")+
      (r.state==="ready"?" · 預覽有效 10 分鐘":"");
    $("teamOutput").hidden=!r.info;
    $("teamOutput").textContent=r.info||"";
    if(same&&r.can_confirm&&JSON.stringify(target)===JSON.stringify(teamTarget()))reviewed=r.job;
    $("teamConfirm").disabled=!reviewed||target.mode==="cleanup";
    if(reviewed&&target.mode==="cleanup"){
      for(const [id,text] of Object.entries(r.choices||{})){
        const label=document.createElement("label"), box=document.createElement("input");
        box.type="checkbox";box.value=id;
        label.append(box,text);
        $("cleanupList").append(label);
      }
    }
    $("teamPreview").disabled=busy||!target.leader;
    $("teamMode").disabled=busy;
    if(busy)teamTimer=setTimeout(()=>teamRequest("read"),3000);
  }catch(e){
    if(seq===teamSeq){
      $("teamError").textContent=e.message+" 請關閉後重新查看狀態，勿重複送出。";
      $("teamMode").disabled=false;
    }
  }finally{if(seq===teamSeq)teamBusy=false;}
}
$("cleanupOpen").onclick=()=>{$("teamMode").value="cleanup";$("teamDialog").showModal();teamRequest("read");};
$("teamOpen").onclick=()=>{if($("teamMode").value==="cleanup")$("teamMode").value="initial";$("teamDialog").showModal();teamRequest("read");};
$("teamMode").onchange=()=>teamRequest("read");
$("teamClose").onclick=()=>$("teamDialog").close();
$("teamDialog").onclose=()=>{resetTeam();teamBusy=false;};
$("teamPreview").onclick=()=>teamRequest("preview");
$("teamConfirm").onclick=()=>{if(reviewed)teamRequest("confirm");};
function gate(initial) {
  resetTeam();$("teamDialog").close();
  version++;
  clearTimeout(timer);
  clearTimeout(expiry);
  clearTimeout(officerTimer);rosterVersion++;exportText="";
  assigned="";$("dailyState").textContent="";
  $("leader").replaceChildren();delete $("leader").dataset.names;
  $("preview").replaceChildren();$("destination").textContent="";
  current={}; $("editor").close(); $("workspace").hidden=true; $("logout").hidden=true;
  for(const id of ["list","days","warnings","text","name","role","summary","status","pairs","candidates","metrics","resultCount","reportTitle","time","editTitle"]) $(id).replaceChildren();
  $("search").value=""; tab="1"; $("gate").reset();
  setup=initial;
  $("gate").hidden=false;
  $("adminGroup").hidden=$("confirmGroup").hidden=!setup;
  $("admin").required=$("confirm").required=setup;
  $("password").autocomplete=setup?"new-password":"current-password";
  $("gateHint").textContent=setup?"使用後台管理密碼驗證，再設定獨立的超勤承辦密碼。至少 10 個字元。":"解鎖後可查閱全隊假別、停休與休息紀錄。";
  $("passLabel").textContent=setup?"新的承辦密碼":"超勤承辦密碼";
  $("unlock").textContent=setup?"設定並解鎖":"解鎖";
  $("switch").hidden=!configured;
  $("switch").textContent=setup?"返回解鎖":"重設承辦密碼";
  $(setup?"admin":"password").focus();
}
async function lock(){
  gate(false);
  try {await api("access",{action:"lock"});} catch(e){error(e.message);}
}
function enter(){
  $("gate").reset(); $("gate").hidden=true; $("workspace").hidden=false; $("logout").hidden=false;
  clearTimeout(expiry); expiry=setTimeout(lock,1800000);
  openMonth();officers();
}
$("logout").onclick=lock;
$("switch").onclick=()=>{error();gate(!setup);};
$("gate").onsubmit=async e=>{
  e.preventDefault();error();
  if (setup && $("password").value!==$("confirm").value) return error("兩次新密碼不同。");
  $("unlock").disabled=true;
  try {
    await api("access",{action:setup?"setup":"login",password:$("password").value,admin:$("admin").value});
    configured=true;enter();
  }catch(e){error(e.message);}
  finally{$("unlock").disabled=false;}
};
const today=new Date();
for(let y=today.getFullYear()-1911+1;y>=100;y--) $("year").add(new Option(y+" 年",y,false,y===today.getFullYear()-1911));
for(let m=1;m<=12;m++) $("month").add(new Option(m+" 月",String(m).padStart(2,"0"),false,m===today.getMonth()+1));
$("year").onchange=$("month").onchange=openMonth;
function openMonth(){
  current={};selected=0;filter="all";tab=lastReport="1";$("search").value="";$("editor").close();error();
  $("results").hidden=$("empty").hidden=true;$("status").textContent="讀取查詢狀態…";
  $("query").disabled=true; $("cancel").hidden=true;$("time").textContent="每月勤務查核";
  reload();
}
async function reload(){
  const seq=++version;
  clearTimeout(timer);
  try{
    const next=await api("month",{month:month(),action:"read"});
    if(seq!==version)return;
    current=next;
    const busy=["queued","running"].includes(current.state);
    $("empty").querySelector("h2").textContent=current.state==="invalid"?"已隱藏舊查詢結果":"這個月尚未查詢";
    $("status").textContent=(current.info||"")+(data() && current.state!=="done"?" · 下方保留上次成功結果":"");
    $("state").classList.toggle("busy",busy);
    $("cancel").hidden=!busy;
    queryState();
    for(const id of ["missing","verify","transfer"])$(id).disabled=busy||!data();
    $("empty").hidden=!!data()||busy;
    $("results").hidden=!data();
    if(data()){
      $("time").textContent="勤務資料查詢於 "+data().queried.replace("T"," ")+
        (Number.isInteger(next.seconds)?" · 耗時 "+Math.floor(next.seconds/60)+" 分 "+next.seconds%60+" 秒":"");
      if(selected>=data().people.length)selected=0;
      overview();
    }
    if(busy)timer=setTimeout(reload,3500);
  }catch(e){if(seq===version){error(e.message);$("query").disabled=true;$("status").textContent="讀取失敗";}}
}
async function submit(action,fields={}){
  if(working)return;
  working=true;queryState();error();clearTimeout(timer);
  const seq=++version;
  $("year").disabled=$("month").disabled=true;
  try{
    const response=await api("month",{action,month:month(),...(action==="verify"||action==="review"?{index:selected}:{}),job:current.job,...(action==="query"?{leader:$("leader").value}:{}),...fields});
    if(seq===version){$("editor").close();await reload();
      if(response.saved)$("status").textContent="已儲存全隊年度規則。";}
  }catch(e){error(e.message);if(seq===version&&!$("editor").open)await reload();}
  finally{working=false;queryState();$("year").disabled=$("month").disabled=false;}
}
for(const id of ["query","missing","verify","cancel"])$(id).onclick=()=>submit(id);
const outstanding=p=>Object.values(p.gaps).reduce((a,b)=>a+b,0)-p.moves.reduce((a,m)=>a+m[2],0);
const categories=[
  ["all","全部人員",()=>true],
  ["public","公假紀錄",p=>Object.values(p.details).some(rows=>rows.some(([kind])=>kind.includes("公假")))||
    [...p.top,...p.lower].some(s=>/[公□●路]/.test(s))],
  ["pending","停休待查",p=>p.pending.length>0],
  ["gaps","休息待補",p=>outstanding(p)>0]
];
function overview(){
  $("metrics").replaceChildren(...categories.map(([key,label])=>{
    const btn=el("button");
    btn.dataset.filter=key;
    btn.append(el("span",label),el("strong"));
    btn.onclick=()=>{filter=key;applyFilter();};
    return btn;
  }));
  showPage();
}
function mark(id,key,value){
  for(const btn of $(id).querySelectorAll("button"))btn.setAttribute("aria-pressed",String(btn.dataset[key]===value));
}
function list(){
  mark("metrics","filter",filter);
  const needle=$("search").value.trim().normalize("NFKC");
  const numeric=/^\d+番?$/.test(needle);
  const found=data().people.map((p,i)=>({p,i})).filter(({p})=>
    numeric?Number(p.number)===parseInt(needle,10):p.name.includes(needle));
  const groups=categories.map(([,label,test],i)=>{
    const group=found.filter(({p})=>test(p));
    $("metrics").children[i].querySelector("strong").textContent=group.length+" 人";
    return group;
  });
  const items=groups[categories.findIndex(([key])=>key===filter)];
  $("resultCount").textContent="顯示 "+items.length+" / "+data().people.length+" 人";
  $("resetFilter").disabled=!needle&&filter==="all";
  if(tab==="daily"&&!items.some(entry=>entry.i===selected))tab=lastReport;
  $("list").replaceChildren(...items.map(({p,i})=>{
    const btn=el("button",p.name+(p.number?"（"+p.number+" 番）":""));
    const tag=el("span",p.pending.length?"待查 "+p.pending.length:outstanding(p)>0?"待補 "+outstanding(p)+"h":p.warnings.length?"待核":"");
    btn.append(tag);btn.setAttribute("aria-pressed",String(tab==="daily"&&i===selected));
    btn.onclick=()=>{selected=i;tab="daily";showPage();$("list").querySelector('[aria-pressed=true]')?.focus({preventScroll:true});};
    return btn;
  }));
  $("detail").hidden=!items.length;
  if(!items.length)$("list").append(el("p","沒有符合的人員"));
  return items.map(({p})=>p);
}
function applyFilter(){
  tab=lastReport;
  showPage();
}
$("search").oninput=applyFilter;
$("resetFilter").onclick=()=>{filter="all";$("search").value="";applyFilter();};
$("tabs").onclick=e=>{if(e.target.dataset.page){tab=lastReport=e.target.dataset.page;showPage();}};
function showPage(){
  const group=list();
  mark("tabs","page",tab);
  $("persons").hidden=tab!=="daily";
  $("report").hidden=tab==="daily";
  if(tab==="daily")render();
  else teamReport(group);
}
function teamReport(group=data().people){
    const filtered=filter!=="all"||!!$("search").value.trim();
    const title=$("tabs").querySelector('[aria-pressed=true]').textContent;
    $("reportTitle").textContent=filtered?title+" · "+group.length+" 人":"全隊"+title;
    const out=sheetPreview(group,tab,$("month").value);
    exportText=out.tsv;
    const label=tab!=="0";
    const head=el("thead"),tr=el("tr"),body=el("tbody");
    for(const title of [...(label?["人員（對照）"]:[]),...out.headers])tr.append(el("th",title));
    head.append(tr);
    out.rows.forEach((values,i)=>{
      const row=el("tr");
      const lines=values.map(value=>value.split("\n"));
      const count=tab==="2"?Math.max(...lines.map(col=>col.length)):1;
      if(label){
        const name=el("td",out.labels[i]);
        name.rowSpan=count;row.append(name);
      }
      for(let j=0;j<count;j++){
        const line=j?el("tr"):row;
        values.forEach((value,k)=>line.append(el("td",tab==="2"?lines[k][j]||"":value)));
        body.append(line);
      }
    });
    $("preview").classList.toggle("stopLines",tab==="2");
    $("preview").replaceChildren(head,body);
    $("destination").textContent=!group.length?"沒有符合的人員":!out.rows.length?"沒有符合的紀錄":
      (filtered?"僅複製篩選結果，請依姓名對照貼上":"從 "+out.start+" 貼上")+
      " · "+out.rows.length+" 列 × 3 欄"+(tab==="2"?" · 每人一列，儲存格內分行":"")+(label?" · 不複製對照欄，請先確認番號及排列":"");
    $("sheetWarning").hidden=!out.uncertain;
    $("sheetWarning").textContent="有暫列、待核或來源警示，請核對後再貼上。";
    $("copy").disabled=!exportText;
    $("copy").textContent=filtered?"複製篩選結果":"複製表格";
    $("text").textContent=tab==="0"?out.rows.map(row=>row.join("　")).join("\n")||"本月無紀錄":
      group.map(o=>o.reports[+tab]).filter(Boolean).join("\n\n")||"本月無紀錄";
}
function render(){
  const p=person();
  $("name").textContent=p.name+(p.number?"（"+p.number+" 番）":"");
  $("role").textContent=p.role+"　·　"+month().replace("-"," 年 ")+" 月";
  $("summary").textContent=p.summary;
  $("warnings").replaceChildren(...p.warnings.map(v=>el("p",v)));
  $("days").replaceChildren(...p.top.map((upper,i)=>{
    const d=i+1, row=el("tr"), msg=[];
    if(p.pending.includes(d))msg.push("停休待查");
    const remaining=(p.gaps[d]||0)-p.moves.reduce((sum,[a,b,h])=>sum+(a===d?h:0),0);
    if(p.gaps[d])msg.push(remaining>0?"尚缺 "+remaining+" 小時":"已補足");
    if(p.notes[d])msg.push(p.notes[d]);
    for(const [a,b,h] of p.moves){
      if(a===d)msg.push("補於 "+b+" 日 "+h+" 小時");
      if(b===d)msg.push("補 "+a+" 日 "+h+" 小時");
    }
    for(const [kind,time,h,why] of p.details[d]||[])if(!["休息","輪休","月輪休"].includes(kind))msg.push(kind+" "+time+" "+why);
    for(const [h,use,t,why] of p.approvals[d]||[])msg.push("本人核准 "+use+h+" 小時 "+t+" "+why);
    for(const [h,paid] of p.stats[d]||[])msg.push("停休 "+h+"，統計報支 "+(paid??"待核"));
    if(p.pending.includes(d)||remaining>0)row.className="warn";
    for(const v of [d,upper||"—",p.lower[i]||"—",p.plan[d]??"—",msg.join("\n")||"—"])row.append(el("td",v));
    return row;
  }));
}
$("copy").onclick=async()=>{
  if(!exportText)return;
  try{await navigator.clipboard.writeText(exportText);}
  catch{
    const field=el("textarea");field.value=exportText;document.body.append(field);field.select();
    try{if(!document.execCommand("copy"))return error("無法複製，請允許剪貼簿存取。");}
    finally{field.remove();}
  }
  $("copy").textContent="已複製";setTimeout(()=>{
    if($("copy").textContent==="已複製")$("copy").textContent=$("resetFilter").disabled?"複製表格":"複製篩選結果";
  },1800);
};
const labels={monthly:"⊙ 月輪休（天／月）",extra:"每月加休（小時）",member:"隊員每日休息（小時）",officer:"幹部每日休息（小時）"};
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
  $("candidates").textContent=p.reports[1].split("休息遞補").pop().trim()||"未見一般班休息缺額。";
  $("editor").showModal();
}
function addPair(values){
  const p=person(),box=el("div");box.className="pair";
  const [from,to,h,reason]=values||["","",2,""];
  box.append(field("原日",from,1,p.top.length),field("補回日",to,1,p.top.length),field("小時",h,1,24));
  const why=el("label","延誤原因"), input=el("input");input.value=reason;input.maxLength=80;why.append(input);
  const remove=el("button","移除此筆");remove.type="button";remove.onclick=()=>box.remove();box.append(why,remove);
  $("pairs").append(box);
}
$("rules").onclick=()=>edit("rules");$("transfer").onclick=()=>edit("transfer");
$("close").onclick=()=>$("editor").close();$("add").onclick=()=>addPair();
$("changes").onsubmit=e=>{
  e.preventDefault();
  const rule=Object.fromEntries([...$("fields").querySelectorAll("input")].map(x=>[x.name,+x.value]));
  if(editing==="rules")return submit("rules",{rule});
  const moves=[...$("pairs").children].map(box=>[...box.querySelectorAll("input")].map(x=>x.type==="number"?+x.value:x.value.trim()));
  if(moves.some(m=>m[0]>=m[1]))return error("補回日須晚於原日。");
  submit("review",{moves});
};
window.addEventListener("pagehide",()=>gate(false));
window.addEventListener("pageshow",e=>{if(e.persisted)location.reload();});
api("access",{action:"status"}).then(r=>{configured=r.configured;if(r.unlocked)enter();else gate(!configured);}).catch(e=>error(e.message));
