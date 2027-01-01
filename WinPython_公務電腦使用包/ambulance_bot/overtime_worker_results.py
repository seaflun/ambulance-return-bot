"""Validate Worker progress and results before updating the current lease or team record."""

import calendar
import json
import re
import secrets
from datetime import date, datetime, timedelta, timezone

from flask import abort

from .overtime_queue import (
    stats_sync_info,
    hour_limits,
    enqueue,
    annual_rule,
    apply_annual_rule,
    attachment_target,
    team_status,
)
from .overtime_attendance import keep_public_notice, office_leave
from .overtime_corrections import log_corrections, compare_corrections, correction_source
from .overtime_rules import staff_key, safe_result, valid_result, project_stops
from .overtime_corrections import operation, observe_duty, log_value, hour_spans, duty_cell


def merge_smart(items,blocked):
    """One action per name and day. Only equivalent board changes may overlap."""
    groups = {}
    locked = {(r["name"],r["day"]) for r in blocked if not r.get("advisory")}
    for token,item in items.items():
        groups.setdefault((item["name"],item["day"]),[]).append((token,item))
    choices = {}
    notes = [r for r in blocked if not r.get("advisory") or (r["name"],r["day"]) not in groups]
    for key,group in groups.items():
        if key in locked:
            continue
        if len(group)>1:
            if (len(group)!=2 or {v["kind"] for _,v in group}!={"schedule","revision"}
                    or len({(v["no"],v["top"],v["target"]) for _,v in group})!=1):
                notes.append(dict(name=key[0],day=key[1],reason="多項校正目標衝突，請核對"))
                continue
            schedule=next(v for _,v in group if v["kind"]=="schedule")
            token,revision=next(pair for pair in group if pair[1]["kind"]=="revision")
            before=schedule.get("before",[])
            if (([] if before=="none" else before)!=revision.get("before",[])
                    or schedule.get("hours",[])!=revision.get("hours",[])):
                notes.append(dict(name=key[0],day=key[1],reason="預排與班表休息時段衝突，請核對"))
                continue
            # Only the revision ticket carries a first-row receipt. Keep the
            # board review for the correction log, never for a second write.
            item=dict(revision,schedule=schedule)
        else:
            token,item=group[0]
        choices[token]=item
    return choices,notes


def smart_direct_issue(item,observed):
    """Reconcile an older monthly candidate with the live two-row preview."""
    if item.get("lockReason"):
        return item["lockReason"]
    row=observed.get(item["name"])
    d=item["day"]-1
    if (not isinstance(row,list) or len(row)!=5 or row[:2]!=[item["no"],item["role"]]
            or not all(isinstance(cells,list) and 0<=d<len(cells) and isinstance(cells[d],str)
                       for cells in row[2:])):
        return "姓名、番號或職稱無法唯一核對"
    top,lower,target=("".join(cells[d].split()) for cells in row[2:])
    if top!=item["top"] or lower!=item["lower"]:
        return "勤務或差勤已異動，請重新查詢全隊"
    if item["kind"]=="rotation":
        if target not in ("○","⊙") or not top.startswith(target):
            return "輪休與最新班表不同，請先核對班別，勿單獨刪除休息"
    elif target!=item.get("target",""):
        return "最新班表假別不符，請重新核對班別"
    return ""


def future_swap_current(db,month,item,now,*,baseline=None):
    """A new baseline may only start on a still-unowned day after today in Taiwan."""
    year,m=map(int,month.split("-"))
    d=item["day"]
    today=(datetime.fromtimestamp(now,timezone(timedelta(hours=8)))-timedelta(hours=8)).date()
    if not 1<=d<=month_length(month) or date(1911+year,m,d)<=today:
        return False
    if baseline is None:
        baseline=preplan_baseline(db,month)
    return str(d) not in baseline.get(item["name"],{})


def before_cutoff(bundle,now):
    return not bundle.get("book") and type(bundle.get("cutoff"))==int and now<=bundle["cutoff"]


SHEET_LEAVE = {"○","⊙","△","補","公","消","喪","病","❤","連△","連○","連補","連公","連喪","連病","連❤"}


WHOLE_LEAVE = SHEET_LEAVE - {"○","⊙","連○"}


def attendance_matches(item,observed,month,now):
    row=observed.get(item["name"])
    day=item["day"]
    if (not isinstance(row,list) or len(row)!=5 or type(row[0])!=int or row[0]!=item["no"]
            or not 1<=row[0]<=999 or row[1] not in ("隊員","小隊長","副小隊長","分隊長","副分隊長")
            or sum(isinstance(v,list) and bool(v) and v[0]==row[0] for v in observed.values())!=1
            or not 1<=day<=month_length(month)
            or not all(isinstance(c,list) and len(c)==month_length(month) for c in row[2:])
            or item["top"] not in WHOLE_LEAVE or item["target"] not in WHOLE_LEAVE
            or item["top"]==item["target"] or item.get("before") or item.get("hours")):
        return False
    year,m=map(int,month.split("-"))
    today=(datetime.fromtimestamp(now,timezone(timedelta(hours=8)))-timedelta(hours=8)).date()
    return (date(year+1911,m,day)>=today and row[2][day-1]==item["top"]
            and row[3][day-1]==item["target"])


def open_sheet_matches(item,observed,month):
    return future_swap_matches(item,observed,month,open_sheet=True)


def future_swap_matches(item,observed,month,*,open_sheet=False):
    row=observed.get(item["name"])
    if (not isinstance(row,list) or len(row)!=5 or type(row[0])!=int or not 1<=row[0]<=999
            or not re.fullmatch(r"[\w·・]{1,24}",item["name"])
            or sum(1 for v in observed.values() if isinstance(v,list) and v and v[0]==row[0])!=1
            or row[1] not in ("隊員","小隊長","副小隊長","分隊長","副分隊長")
            or not all(isinstance(cells,list) and len(cells)==month_length(month) for cells in row[2:])
            or smart_direct_issue(dict(item,role=row[1],lower=""),observed)):
        return False
    hours=[8,9] if int(month.split("-")[0])<116 or row[1]=="隊員" else [8,9,10,11]
    if open_sheet:
        top,target=item["top"],item["target"]
        if not target and top in ("休2","休4"):
            prior = [8,9,10,11] if len(hours)==2 else [8,9]
            return (int(month.split("-")[0])>=116 and top==f"休{len(prior)}"
                    and item["before"]==prior and item["hours"]==hours)
        return (top!=target and (top in SHEET_LEAVE or top==f"休{len(hours)}")
                and (target in SHEET_LEAVE or target=="" and top in SHEET_LEAVE)
                and item["before"]==(hours if top.startswith("休") else [])
                and item["hours"]==([] if target else hours))
    return (item["top"],item["target"],item["before"],item["hours"]) in (
        ("○","",[],hours),(f"休{len(hours)}","○",hours,[]))


def rest_rechecks(people,observed):
    """Flag changed rest days even if the saved detail previously needed no correction."""
    pending={}
    for p in people:
        name=p["name"]
        row=observed.get(name)
        if (not p.get("personId") or p["role"]=="分隊長" or not isinstance(row,list) or len(row)!=5
                or type(row[0])!=int or str(row[0])!=str(p["number"]) or row[1]!=p["role"]
                or not all(isinstance(c,list) and len(c)==len(p["top"]) for c in row[2:])):
            continue
        for day,*_ in p.get("rest_changes",[]):
            i=day-1
            if not all(isinstance(c[i],str) for c in row[2:]):
                continue
            live=["".join(c[i].split()) for c in row[2:4]]
            saved=["".join(p[k][i].split()) for k in ("top","lower")]
            if live!=saved:
                pending[name,day]=row[0]
    return pending


def smart_preview(db,review,data,month,now):
    bundle=json.loads(review["items"])
    items=bundle.pop("direct")
    opened=before_cutoff(bundle,now)
    if "cutoff" in bundle and (not opened or data.get("source")!="GSheet" or review["source"] or items):
        return None
    rows=data.get("smartRows")
    if not isinstance(rows,dict) or data.get("smartDigest")!=review["digest"]:
        return None
    if set(rows)!=set(data.get("choices",{})) or items.keys() & rows.keys():
        abort(400)
    observed=data.get("smartObserved",{})
    if not isinstance(observed,dict):
        abort(400)
    if review["source"]:
        prior=db.execute("SELECT * FROM months WHERE month=? AND job=?",(month,review["source"])).fetchone()
        if not correction_source(prior) or not (saved:=safe_result(prior)):
            return None
        rechecks=rest_rechecks(saved["people"],observed)
    else:
        rechecks={}
    for (name,day),no in rechecks.items():
        bundle["blocked"].append(dict(name=name,day=day,recheckNo=no,source=review["source"],
                                      reason="休息異動日的勤務或差勤與總表不同，請回查本人後重新比對"))
    baseline=None
    for item in items.values():
        if (item["name"],item["day"]) in rechecks:
            continue
        reason=smart_direct_issue(item,observed)
        if reason:
            bundle["blocked"].append(dict(name=item["name"],day=item["day"],reason=reason))
    for token,v in rows.items():
        if (not isinstance(v,dict) or not isinstance(v.get("name"),str) or type(v.get("no"))!=int
                or type(v.get("day"))!=int or not 1<=v["day"]<=31
                or not isinstance(v.get("top"),str) or not isinstance(v.get("target"),str)
                or v["target"] not in (SHEET_LEAVE|{""} if opened or v.get("attendance") is True else ("","○","△","⊙","連△","連○","連公"))):
            abort(400)
        for field in ("before","hours"):
            slots=v.get(field,[])
            if not isinstance(slots,list) or any(type(h)!=int or not 8<=h<32 for h in slots):
                abort(400)
        item=dict(kind="revision",label=data["choices"][token],before=v.get("before",[]),hours=v.get("hours",[]),
                  **{k:v[k] for k in ("no","name","day","top","target")})
        if v.get("openSheet",False) is not opened:
            abort(400)
        if v.get("attendance") is True:
            if v.get("futureSwap") or not attendance_matches(item,observed,month,now):
                bundle["blocked"].append(dict(name=item["name"],day=item["day"],reason="差勤第二列或整日假別已變動"))
                continue
            item.update(attendance=True,category="整日假別",openSheet=opened)
        elif opened:
            if v.get("futureSwap") or not open_sheet_matches(item,observed,month):
                bundle["blocked"].append(dict(name=item["name"],day=item["day"],reason="結單前預排與勤務明細不符"))
                continue
            item["openSheet"]=True
            item["category"]="結單前預排"
        elif v["target"]=="連公":
            proof=bundle.get("publicConversions",{}).get(v["name"],{}).get(str(v["day"]))
            if (not proof or v["no"]!=proof["no"] or v["top"]!="連補" or item["hours"] or item["before"]
                    or v.get("futureSwap") or smart_direct_issue(dict(proof,kind="revision"),observed)):
                abort(400)
            item["category"]="公假轉換"
        if type(v.get("futureSwap",False))!=bool:
            abort(400)
        if v.get("futureSwap"):
            if baseline is None:
                baseline=preplan_baseline(db,month)
            if (not future_swap_current(db,month,item,now,baseline=baseline)
                    or not future_swap_matches(item,observed,month)):
                bundle["blocked"].append(dict(name=item["name"],day=item["day"],reason="未來調假條件不符，請重新比對"))
                continue
            item["futureSwap"]=True
        items[token]=item
    if data.get("ready") is not bool(rows):
        abort(400)
    for r in data.get("smartBlocked",[]):
        if not isinstance(r.get("name"),str) or not isinstance(r.get("reason"),str) or type(r.get("day"))!=int:
            abort(400)
        bundle["blocked"].append(r)
    merged,notes=merge_smart(items,bundle["blocked"])
    partners={(v["name"],v["day"]):v.get("partners",[v.get("partner")]) for v in merged.values()}
    for token,v in list(merged.items()):
        if any(v["day"] not in partners.get((v["name"],d),[]) for d in partners[v["name"],v["day"]] if d):
            del merged[token]
            notes.append(dict(name=v["name"],day=v["day"],reason="未休及補回另一日有衝突，請人工核對"))
    bundle.update(items=merged,blocked=notes)
    db.execute("UPDATE team_review SET items=? WHERE job=?",(json.dumps(bundle,ensure_ascii=False),review["job"]))
    return {k:v["label"] for k,v in merged.items()}


def smart_readback(chosen,data,month):
    """Only exact confirmed cells may advance the verified plan or correction history."""
    expected={(v["no"],v["day"]):v for v in chosen}
    pairs=data.get("verified",[])
    if len(expected)!=len(chosen) or not isinstance(pairs,list) or len(pairs)>len(chosen):
        return False
    seen=set()
    for pair in pairs:
        if not isinstance(pair,list) or len(pair)!=2 or any(type(n)!=int for n in pair):
            return False
        key=tuple(pair)
        if key not in expected or key in seen:
            return False
        seen.add(key)
    revisions={(expected[k]["name"],k[1]):expected[k] for k in seen if expected[k]["kind"]=="revision"}
    confirmed=data.get("confirmedDays",[])
    if not isinstance(confirmed,list) or len(confirmed)!=len(revisions):
        return False
    if not revisions:
        return not data.get("firstRows") and not data.get("reference")
    if (not valid_rows(data.get("firstRows"),month)
            or not valid_rows(data.get("reference"),month,reference=True)):
        return False
    actual={(no,name):row for no,name,row in data["firstRows"]}
    reference={(no,name):row for no,name,row in data["reference"]}
    for cell in confirmed:
        if not isinstance(cell,list) or len(cell)!=3:
            return False
        name,day,hours=cell
        if (not isinstance(name,str) or type(day)!=int or not 1<=day<=month_length(month)
                or not isinstance(hours,list) or any(type(h)!=int or h<8 or h>=32 for h in hours)):
            return False
        item=revisions.pop((name,day),None)
        if (not item or (item["no"],name) not in actual or (item["no"],name) not in reference
                or hours!=item.get("hours",[])):
            return False
        target=item["target"]
        if (target and hours) or (not target and (len(hours) not in (2,3,4)
                or hours!=list(range(hours[0],hours[0]+len(hours))))):
            return False
        if actual[item["no"],name][day-1]!=(target or f"休{len(hours)}"):
            return False
        code=reference[item["no"],name][day-1]
        if item.get("attendance") and target in WHOLE_LEAVE and not hours:
            continue
        if code!=target and not (converted_leave(code,target)):
            return False
    return not revisions


def initial_label(day,symbol,hours):
    """Recreate the exact approval label for one initial day (one provisional rest or one symbol)."""
    if not isinstance(symbol,str) or not isinstance(hours,list):
        return None
    if symbol:
        return f"{day}日 {symbol}" if not hours and not re.search(r"\s|[–-]|休\d",symbol) else None
    if (len(hours) not in (2,3,4) or any(type(h)!=int or not 8<=h<32 for h in hours)
            or hours!=list(range(hours[0],hours[0]+len(hours)))):
        return None
    start,end=hours[0],hours[-1]+1
    return (f"{day}日 "+("翌日 " if start>=24 else "")+f"{start%24:02}–"
            +("翌日 " if start<24<=end else "")+f"{end%24:02}")


def initial_receipts(db,team,data):
    """Only the entries approved before dispatch can become a new baseline."""
    approved={(r[0],r[1],r[2]):r[3] for r in db.execute(
        "SELECT name,day,number,target FROM ot_operations WHERE job=? AND day>0 AND status='處理中'",(team["job"],))}
    month=team["month"]
    if (not approved or not valid_rows(data.get("firstRows"),month)
            or not valid_rows(data.get("reference"),month,reference=True)):
        return [],False
    actual={(name,str(no)):row for no,name,row in data["firstRows"]}
    reference={(name,str(no)):row for no,name,row in data["reference"]}
    receipts={(name,d):hours for name,d,hours in data.get("confirmedDays",[])}
    accepted=[]
    for (name,d,no),label in approved.items():
        if (name,d) not in receipts or (name,no) not in actual or (name,no) not in reference:
            continue
        hours=receipts[name,d]
        top=actual[name,no][d-1]
        planned=reference[name,no][d-1]
        if hours:
            if planned or top!=f"休{len(hours)}":
                continue
        elif not top or (planned!=top and not (converted_leave(planned,top))):
            continue
        if initial_label(d,"" if hours else top,hours)==label:
            accepted.append([name,d,hours])
    return accepted,len(accepted)==len(approved)


def record_team_result(db, team, data, now, job, lease, *, response):
    if team["state"] not in ("previewing","writing") or team["lease"] != lease:
        abort(409)
    if data["action"]=="failed":
        if team["mode"]=="sheet" and team["state"]=="previewing":
            capture_preview(db,team,{},now)
        db.execute("UPDATE team SET state='failed',lease='',updated=?,info=?",
                   (now,"超勤 Worker 中斷，請先回查，勿重送"))
        return response()
    text = data.get("text")
    if not isinstance(text,str) or len(text)>80000 or re.search(r"[a-z][1289]\d{8}|tyfd\d+",text,re.I):
        abort(400)
    if data["action"] == "team_progress":
        if text!="公務機核對中，請稍候":
            db.execute("UPDATE team SET updated=?,info=?", (now,text))
    elif data["action"] == "team_result":
        incomplete=False
        ready = team["mode"] not in ("sheet","dutyView") and team["state"] == "previewing" and data.get("ready") is True
        smart = db.execute("SELECT * FROM team_review WHERE job=?",(job,)).fetchone() if team["mode"]=="revision" else None
        outcome=data.get("outcome")
        if team["state"]=="previewing":
            # Older clients did not send outcome. Only a ready ticket, checked
            # rows or a structured board review are evidence of a usable result.
            mode=team["mode"]
            checked=data.get("checkedPeople")
            if mode in ("sheet","dutyView"):
                sheet=mode=="sheet"
                rows=data.get("reference") if sheet else data.get("firstRows") or legacy_rows(team["month"],text)
                incomplete=outcome not in (None,"read") or not valid_rows(rows,team["month"],reference=sheet)
                if incomplete and sheet:
                    capture_preview(db,team,{},now)
            elif ready:
                incomplete=outcome not in (None,"ready")
            elif smart and outcome is None:
                incomplete=not data.get("smartObserved")
            else:
                incomplete=outcome!="unchanged" or type(checked)!=int or not 1<=checked<=100
            if incomplete:
                db.execute("UPDATE team SET state='failed',updated=?,lease='',info=?",
                           (now,text+" · 預覽或查詢未確認，未登打。"))
                return response()
        if not smart and "confirmedDays" in data:
            cells=data["confirmedDays"]
            if not isinstance(cells,list) or len(cells)>3100:
                abort(400)
            allowed={(r[0],r[1]) for r in db.execute(
                "SELECT name,day FROM ot_operations WHERE job=? AND day>0 AND status='處理中'",(job,))}
            seen=set()
            for cell in cells:
                if not isinstance(cell,list) or len(cell)!=3:
                    abort(400)
                name,d,hours=cell
                if (not isinstance(name,str) or type(d)!=int or not 1<=d<=month_length(team["month"])
                        or (name,d) in seen or (allowed and (name,d) not in allowed)
                        or not isinstance(hours,list) or any(type(h)!=int or not 8<=h<32 for h in hours)
                        or len(hours)!=len(set(hours))):
                    abort(400)
                seen.add((name,d))
        if team["mode"] in ("initial","sheetInitial") and team["state"]=="writing":
            accepted,complete=initial_receipts(db,team,data)
            data=dict(data,confirmedDays=accepted)
            if accepted:
                capture_preview(db,team,data,now)
            if not complete:
                incomplete=True
                text+=f"\n僅確認 {len(accepted)} 筆。其餘預排缺少回查或與核准內容不符，請先回查，勿重送。"
        elif smart and team["state"]=="writing":
            bundle=json.loads(smart["items"])
            items=bundle["items"]
            ids=json.loads(db.execute("SELECT selected FROM team_selection WHERE job=?",(job,)).fetchone()[0])
            chosen=[items[k] for k in ids]
            source="Excel" if bundle["book"] else "GSheet"
            if not smart_readback(chosen,data,team["month"]) or (data.get("confirmedDays") and data.get("source")!=source):
                data={"verified":[]}
                text="回查與勾選人員、日期或登打結果不符，未更新快照。請先回查，勿重送。"
            elif data.get("confirmedDays"):
                swaps={(v["name"],v["day"]):v for v in chosen if v.get("futureSwap") is True or v.get("openSheet") is True}
                capture_preview(db,team,data,now,future_swaps=swaps)
            incomplete=len(data.get("verified",[]))!=len(chosen)
            if incomplete:
                text+=f"\n已確認 {len(data.get('verified',[]))}／{len(chosen)} 筆，其餘請先回查，勿重送。"
        elif capture_preview(db,team,data,now) is False:
            incomplete=True
            text += "\n第一列資料未能唯一核對，未更新預覽，請唯讀查詢，勿重送。"
        if smart and team["state"]=="previewing":
            choices=smart_preview(db,smart,data,team["month"],now)
            ready=bool(choices)
            if choices is None:
                incomplete=True
                text+=" · 來源或預覽未確認，請重新比對。"
            else:
                data["choices"]=choices
                text="智慧校正比對完成，請核對下方清單。"
        if team["state"]=="previewing" and not incomplete:
            if mode in ("sheet","dutyView"):
                summary=f"已讀取 {len(rows)} 人"
            elif ready:
                summary="已產生預覽，待確認"
            else:
                summary="無可直接校正項目" if smart else "無可登打項目"
            db.execute("UPDATE ot_operations SET actual=? WHERE job=? AND status='處理中'",(summary,job))
        if ready and team["mode"] in ("initial","sheetInitial") and "auditTargets" in data and "auditCells" not in data:
            abort(400)
        if ready and team["mode"] in ("initial","sheetInitial","correct") and "auditCells" in data:
            cells=data["auditCells"]
            if not isinstance(cells,list) or not 1<=len(cells)<=3100:
                abort(400)
            targets=data.get("auditTargets")
            if "auditTargets" in data and (not isinstance(targets,list) or len(targets)!=len(cells)):
                abort(400)
            seen=set()
            for index,cell in enumerate(cells):
                if not isinstance(cell,list) or len(cell)!=6:
                    abort(400)
                no,name,d,top,lower,target=cell
                if (type(no)!=int or not 1<=no<=999 or type(d)!=int or not 1<=d<=month_length(team["month"])
                        or not all(isinstance(s,str) and len(s)<=180 for s in (name,top,lower,target))
                        or not name or (name,d) in seen or re.search(r"[a-z][1289]\d{8}|tyfd\d+",name+top+lower+target,re.I)):
                    abort(400)
                if targets is not None:
                    change=targets[index]
                    if (not isinstance(change,list) or len(change)!=5 or change[:3]!=cell[:3]
                            or type(change[0])!=int or type(change[2])!=int
                            or initial_label(d,change[3],change[4])!=target):
                        abort(400)
                seen.add((name,d))
            db.execute("INSERT OR REPLACE INTO team_review VALUES(1,?,'','',?)",(job,json.dumps(cells,ensure_ascii=False)))
        if ready and team["mode"] in ("cleanup","manual","revision"):
            choices = data.get("choices")
            if (not isinstance(choices,dict) or not choices or len(choices)>1240 or any(
                    not re.fullmatch("[0-9a-f]{32}",k) or not isinstance(label,str)
                    or not 1 <= len(label) <= 120 or re.search(r"[a-z][1289]\d{8}|tyfd\d+",label,re.I)
                    for k,label in choices.items())):
                abort(400)
            db.execute("INSERT OR REPLACE INTO team_selection VALUES(1,?,?,NULL)",
                       (job,json.dumps(choices,ensure_ascii=False)))
        if smart and team["state"]=="writing":
            verified=data.get("verified",[])
            done={(x[0],x[1]) for x in verified if isinstance(x,list) and len(x)==2}
            for kind in ("schedule","rotation","rest"):
                subset=[v for v in chosen if v["kind"]==kind]
                if kind=="schedule":
                    subset.extend(v["schedule"] for v in chosen if v.get("schedule"))
                checked=[[v["no"],v["day"]] for v in subset if (v["no"],v["day"]) in done]
                log_corrections(db,dict(team,mode=kind),subset,checked,now)
            for token in ids:
                v=items[token]
                result="已校正" if (v["no"],v["day"]) in done else "未確認，請回查"
                db.execute("UPDATE smart_history SET result=? WHERE job=? AND token=?",(result,job,token))
            prior=db.execute("SELECT * FROM months WHERE month=?",(team["month"],)).fetchone()
            if smart["source"] and correction_source(prior) and prior["job"]==smart["source"]:
                days=[[i["no"],i["name"],i["day"]] for i in chosen]
                refresh=dict(action="query",month=team["month"],leader=team["leader"],teamDays=days)
                if any(i["kind"] in ("schedule","revision") for i in chosen):
                    refresh["scheduleRefresh"]=True
                    refresh["smartBoard"]=[[v["name"],v["day"],v["kind"]] for v in chosen
                                           if v["kind"] in ("schedule","revision")]
                names=sorted({i["name"] for i in chosen if i.get("byName")})
                if names:
                    refresh["restNames"]=names
                bundle["readbackJob"]=secrets.token_hex(16)
                enqueue(db,refresh,now,bundle["readbackJob"])
                db.execute("UPDATE team_review SET items=? WHERE job=?",(json.dumps(bundle,ensure_ascii=False),job))
                text+="\n已安排回查勾選日期。"
        if team["state"]=="writing" and team["mode"] in ("rest","rotation","schedule"):
            review = db.execute("SELECT * FROM team_review WHERE job=?",(job,)).fetchone()
            prior = db.execute("SELECT * FROM months WHERE month=?",(team["month"],)).fetchone()
            if review:
                items = json.loads(review["items"])
                ids = json.loads(db.execute("SELECT selected FROM team_selection WHERE job=?",(job,)).fetchone()[0])
                log_corrections(db,team,[items[k] for k in ids],data.get("verified",[]),now)
            if review and correction_source(prior) and prior["job"]==review["source"]:
                days = [[items[k]["no"],items[k]["name"],items[k]["day"]] for k in ids]
                refresh = dict(action="query",month=team["month"],leader=team["leader"],teamDays=days)
                if team["mode"]=="schedule":
                    refresh["scheduleRefresh"] = True
                if team["mode"]=="rest" and any(items[k].get("byName") for k in ids):
                    refresh["restNames"]=sorted({items[k]["name"] for k in ids if items[k].get("byName")})
                enqueue(db,refresh,now,secrets.token_hex(16))
                text += "\n網站正在更新勾選日期，請以查詢完成後的總表為準。"
            else:
                text += "\n總表已有其他任務，未覆蓋，請重查。"
        if team["state"]=="writing":
            pending=db.execute("SELECT * FROM ot_operations WHERE job=? AND status='處理中'",(job,)).fetchall()
            first=data.get("firstRows")
            top={(no,name):cells for no,name,cells in first} if valid_rows(first,team["month"]) else {}
            receipts={(name,d):hours for name,d,hours in data.get("confirmedDays",[]) if isinstance(hours,list)}
            verified=data.get("verified",[])
            if not isinstance(verified,list):
                abort(400)
            checked={(r[0],r[1]) for r in verified if isinstance(r,list) and len(r)==2 and all(type(i)==int for i in r)}
            incomplete=incomplete or outcome not in (None,"verified")
            for log in pending:
                name,day=log["name"],log["day"]
                no=int(log["number"] or 0)
                actual=""
                if (name,day) in receipts and (no,name) in top:
                    actual={"勤務":top[no,name][day-1],"休息時段":hour_spans(receipts[name,day])}
                elif team["mode"] in ("rest","rotation","revision","schedule") and (no,day) in checked:
                    actual="逐筆回查相符 · "+log["target"]
                if not actual:
                    incomplete=True
                db.execute("UPDATE ot_operations SET actual=?,status=?,reason=?,finished=? WHERE id=?",
                           (log_value(actual),"已確認" if actual else "未確認","" if actual else text[:400],now,log["id"]))
        db.execute("UPDATE team SET state=?,updated=?,lease='',info=?",
                   ("failed" if incomplete else "ready" if ready else "done", now,text))
    else:
        abort(400)
    return response()


def record_month_progress(db, row, data, now, job, phase):
    messages = {"fetch":"取得 Excel 勤務表","driver":"啟動背景瀏覽器","login":"登入勤務系統",
                "members":"核對人員明細","finish":"彙整查核結果","stuck":"進度停滯超過 3 分鐘，請查看超勤 Worker 狀態",
                "notice":"核對公假電子通報與訓練工時","book":"NAS 勤務表無法讀取或月份不符，請重新選檔","base":"查詢勤務基準表及個人明細","statistics":"核對停休統計",
                "syncBase":"同步基準表差勤","sheet":"讀取勤務表排休","portal":"自動登入並查核本人差勤核准單",
                "crash":"超勤查詢程序異常退出，請確認服務狀態後重新查詢",
                "attendance":"本人差勤查詢未完成，已保留上次結果，請確認本人帳號及差勤連線",
                "identity":"本人姓名、番號或職稱不符，已停止查詢",
                "invalid":"遞補或規則不符，請核對可用時數","unavailable":"公務機查詢未完成，請核對登入及來源",
                "account":"查無可用幹部帳號或本人帳號","closed":"值班台已交班，請重新查詢"}
    code = data.get("code")
    if phase=="failed" and isinstance(code,str):
        messages["storage_check"]="本人登入已核實，帳密儲存或回讀未完成，請勿重送"
        messages["signed_unavailable"]="未能完成簽准文查詢，已保留原查核資料"
        messages.update({"oa_credentials":"入口網明確拒絕帳號或密碼","oa_captcha":"入口網驗證碼未通過或未完成辨識",
                        "oa_password":"入口網密碼到期或須更新","oa_locked":"入口網帳號鎖定或停用",
                        "oa_timeout":"入口網頁面載入或登入確認逾時","oa_unknown":"入口網登入未完成，未確認是帳密錯誤",
                        "oa_mfa":"本人尚未授權或本機無法使用個人驗證，請本人到值班台「帳號」確認",
                        "oa_profile":"已儲存驗證，目前 Windows 帳號無法解鎖，本次未更新本人差勤",
                        "oa_saved":"無法讀取唯一的本人入口網帳號","duty_credentials":"勤務系統明確拒絕帳號或密碼",
                        "duty_login":"勤務登入未完成，未確認是帳密錯誤"})
        match = re.fullmatch(r"base_([a-z]+)((?:_[0-9]{1,3}){6})?",code)
        reasons = {"open":"無法開啟勤務基準表","month":"無法確認基準表月份",
                   "sync":"差勤同步未確認，已停止讀取，請核對基準表月份及同步結果",
                   "permission":"差勤同步需要可用且具主管權限的幹部帳號，已保留原資料",
                   "table":"讀取表格失敗","pairs":"雙列不完整","columns":"單位或日期欄數不符",
                   "name":"姓名欄格式異常","duplicate":"同名人員重複","target":"查無唯一本人列",
                   "alert":"基準表提示視窗中斷讀取","link":"本人明細連結不唯一或不存在",
                   "popup":"本人明細視窗讀取失敗","warning":"勤務表或停休狀態待核",
                   "empty":"本人明細無可核對資料"}
        if match and match[1] in reasons:
            messages[code] = reasons[match[1]]
            if match[2]:
                counts = match[2][1:].split("_")
                messages[code] += "（表列 {}、本人 {}、連結 {}、上列 {}、下列 {}、欄數 {}）".format(*counts)
    if not isinstance(code,str) or code not in messages:
        abort(400)
    info = messages[code]
    if code=="account" and json.loads(row["command"])["action"]=="duty":
        info = "找不到唯一的本人勤務帳號，已保留原資料"
    if phase=="progress":
        count,total,number = data.get("count",0),data.get("total",0),data.get("number","")
        if (type(count) is not int or type(total) is not int or not 0<=count<=total<=100
                or not isinstance(number,str) or not re.fullmatch("(?:[1-9][0-9]{0,2})?",number)):
            abort(400)
        db.execute("UPDATE query_progress SET code=?,count=?,total=?,number=?,changed=? WHERE job=? "
                   "AND (code<>? OR count<>? OR total<>? OR number<>?)",
                   (code,count,total,number,now,job,code,count,total,number))
    else:
        step = db.execute("SELECT code FROM query_progress WHERE job=?", (job,)).fetchone()
        if step and step[0] in messages:
            info = messages[step[0]]+" · "+info
    db.execute("UPDATE months SET updated=?,state=?,info=? WHERE job=?",
               (now,"running" if phase=="progress" else "failed",info,job))


def inspection_info(row, command, result):
    codes = ("match","midnight24","midnight00","sameDay00","originalMismatch","formTimeout",
             "controls","rowMismatch","reason","unavailable","button","networkBlocked","format",
             "pending","readonly","noEdit","noDelete","wrongDay","disabled","hours","verify",
             "date","time","buttonText","source","noRow")
    if (not isinstance(result,dict) or set(result)!={"inspection"}
            or not isinstance(result["inspection"],list) or len(result["inspection"])!=len(command["days"])):
        abort(400)
    original = safe_result(row)
    index = command["index"]
    if not original or type(index)!=int or not 0<=index<len(original["people"]):
        abort(409)
    person = original["people"][index]
    number = str(person["number"])
    if not person.get("personId") or person["role"]=="分隊長" or not re.fullmatch("[1-9][0-9]{0,2}",number):
        abort(409)
    parts = []
    for day,entry in zip(command["days"],result["inspection"]):
        if (not isinstance(entry,dict) or set(entry)-{"day","code","fields"}
                or type(entry.get("day"))!=int or entry["day"]!=day or entry.get("code") not in codes):
            abort(400)
        text = f"{day} 日 {entry['code']}"
        if "fields" in entry:
            fields = entry["fields"]
            if (not isinstance(fields,list) or len(fields)!=6
                    or any(type(n)!=int or not -1<=n<=31 for n in fields)):
                abort(400)
            text += " ["+",".join(map(str,fields))+"]"
        parts.append(text)
    return f"唯讀診斷 {number} 番 · "+"、".join(parts)


def finish_month_job(db, row, data, now, job, *, response):
    result = data.get("result")
    command = json.loads(row["command"])
    if command["action"]=="restInspect":
        info = inspection_info(row,command,result)
        if db.execute("UPDATE months SET state='done',lease='',updated=?,info=? "
                      "WHERE job=? AND state='running' AND lease=?", (now,info,job,row["lease"])).rowcount!=1:
            abort(409)
        return response()
    sync = result.pop("statsSync",None) if isinstance(result,dict) else None
    if not valid_result(result,row["month"]):
        if isinstance(result, dict) and "people" in result:
            db.execute("UPDATE months SET updated=?,state='failed',lease='',info=? WHERE job=?",
                       (now, "資料格式或姓名異常，已阻擋。請確認值班台版本。", job))
            return response(), 400
        abort(400)
    if "redDays" not in result:
        prior = safe_result(row)
        if prior and "redDays" in prior:
            result["redDays"] = prior["redDays"]
    if command["action"] == "query":
        db.execute("UPDATE timing SET elapsed=max(0,?-started) WHERE month=?", (now,row["month"]))
    expected = command.get("rule") or annual_rule(db, row["month"])
    if expected and result["rule"] != expected:
        db.execute("UPDATE months SET updated=?,state='failed',lease='',info=? WHERE job=?",
                   (now, "年度規則不符，請確認值班台版本後重查", job))
        return response(), 409
    info = "每日更新完成" if command.get("scheduled") else "核對完成"
    if command["action"]=="excelOnly":
        original = safe_result(row)
        if (not original or result["queried"]!=original["queried"] or result["rule"]!=original["rule"]
                or len(original["people"])!=len(result["people"])):
            abort(409)
        partial = False
        for prior,fresh in zip(original["people"],result["people"]):
            if any(prior.get(k)!=fresh.get(k) for k in ("name","number","personId","role","top","lower")):
                abort(409)
            codes = fresh.get("historyCodes",{})
            if prior.get("historyCodes") and prior["historyCodes"]!=codes:
                abort(409)
            partial |= len(codes)!=len(prior["top"])
            for key in ("plan","duty_slots","warnings","gaps","capacity","notes","summary","reports","historyCodes"):
                if key in fresh:
                    prior[key]=fresh[key]
        result=original
        info="Excel 已重新比對，保留原勤務、差勤及 GSheet 查詢結果"
        if partial:
            info+="。部分日期缺少歷史快照，僅比對已保存的 GSheet 假別"
    if command["action"]=="restSheet":
        original = safe_result(row)
        if not original or len(result["people"])!=len(original["people"]):
            abort(409)
        for prior,fresh in zip(original["people"],result["people"]):
            if (prior["name"],prior.get("personId"),prior["number"])!=(fresh["name"],fresh.get("personId"),fresh["number"]):
                abort(409)
            for k in ("plan","duty_slots","rest_sheet","rest_changes","gaps","capacity","notes","summary","reports"):
                prior[k]=fresh[k]
            prior["warnings"]=[w for w in prior["warnings"] if not w.startswith("休息異動表")]+[
                w for w in fresh["warnings"] if w.startswith("休息異動表")]
        result=original
        info="休息異動表與 Excel 已重新核對，勤務及差勤查詢時間不變"
    if command["action"]=="signed":
        original = safe_result(row)
        index,key = command["index"],str(command["day"])
        if not original or not attachment_target(original["people"][index],command["day"]):
            abort(409)
        person = original["people"][index]
        before = person["notices"][key][0]
        refs = result["people"][index]["notices"].get(key,[])
        if len(refs)!=1 or any(before[k]!=refs[0].get(k) for k in ("source","month","tab","row","title")):
            abort(409)
        info = "未找到可確認工時的已讀簽准文，請核對通報及附件"
        if refs[0]["state"] in ("符合","工時不符") and refs[0]["hours"] and refs[0]["excerpt"].startswith("簽准文第 "):
            person["notices"][key]=refs
            info = f"{person['number']} 番 · {key} 日 · {refs[0]['excerpt']} · {refs[0]['state']}"
        result=original
    if command["action"] in ("duty","verify"):
        original = safe_result(row)
        index = command["index"]
        if not original or len(original["people"])!=len(result["people"]):
            abort(409)
        before, after = original["people"][index], result["people"][index]
        if (not staff_key(before) or staff_key(before)!=staff_key(after)
                or before["role"]!=after["role"]):
            db.execute("UPDATE months SET state='failed',lease='',updated=?,info='人員不符，已保留原資料' WHERE job=?", (now,job))
            return response(),409
        original["people"][index] = after
        result = original
        source = "勤務管理系統" if command["action"]=="duty" else "差勤系統"
        info = f"{after['number']} 番 · {source}查詢完成"
        if command["action"]=="duty" and any(w.startswith("統計查詢未確認") for w in after["warnings"]):
            info = f"{after['number']} 番 · 勤務明細已更新，停休統計待核對"
        elif command["action"]=="verify" and not after["stats"] and not any(
                "停" in a+b or "公" in b or re.search(r"[補△請]\s*\d",a+b) for a,b in zip(after["top"],after["lower"])):
            info = f"{after['number']} 番 · 基準表無公假、小時假或停休，未登入差勤系統"
        elif command["action"]=="verify" and any(w.startswith("本人補查未完成，沿用已查證紀錄：") for w in after["warnings"]):
            info = f"{after['number']} 番 · 差勤登入未完成，沿用已查證紀錄，請查看人員明細"
        elif command["action"]=="verify" and (any(w.startswith(("本人補查","公假時段待核","小時假未見")) for w in after["warnings"]) or any("小時假" in n for n in after["notes"].values())):
            info = f"{after['number']} 番 · 差勤仍有未確認項目，請查看人員明細"

    if command.get("syncStats") and command["action"]=="query":
        info += " · "+stats_sync_info(sync,row["month"])
    if command.get("refreshSource") and command["action"]=="duty":
        info += " · 本人勤務帳密已核實並回讀"
    if command.get("teamDays"):
        info = "校正後已更新勾選日期"
        if command.get("recoveryRef"):
            original=safe_result(row)
            if not original:
                abort(409)
            selected={(str(no),name,day) for no,name,day in command["teamDays"]}
            fresh={(str(p["number"]),p["name"]):p for p in result["people"]}
            matched=0
            for person in original["people"]:
                identity=(str(person["number"]),person["name"])
                days=[d for no,name,d in selected if (no,name)==identity]
                if not days:
                    continue
                after=fresh.get(identity)
                if not after or staff_key(person)!=staff_key(after) or person["role"]!=after["role"]:
                    abort(409)
                for day in days:
                    key=str(day)
                    if person["lower"][day-1]!=after["lower"][day-1]:
                        abort(409)
                    person["top"][day-1]=after["top"][day-1]
                    for field in ("details","plan","notes","capacity","gaps"):
                        if key in after[field]:
                            person[field][key]=after[field][key]
                        else:
                            person[field].pop(key,None)
                    matched+=1
                for field in ("summary","reports","workdays","rest_total","basic_hours","duty_hours","overtime_hours"):
                    if field in after:
                        person[field]=after[field]
            if matched!=len(command["teamDays"]) or not valid_result(original,row["month"]):
                abort(409)
            result=original
            info=f"中斷後已唯讀回查 {len(command['teamDays'])} 筆，未重送校正"
            team_info=team_status(db)
            if team_info and team_info["ref"]==command["recoveryRef"] and team_info["state"]=="failed":
                db.execute("UPDATE team SET info=? WHERE id=1",(info+"。原作業未收到完成回報。",))
    checked = project_stops(db,row["month"],result["people"],hour_limits(db,row["month"]))
    if command.get("targets"):
        info = "指定人員補查完成"
        group = [p for p in checked if [p.get("personId",str(p["number"])),p["name"]] in command["targets"]]
        if len(group) != len(command["targets"]) or any(
                p["pending"] or any(w.startswith("本人補查") and not w.startswith("本人補查未完成，沿用已查證紀錄：")
                                    for w in p["warnings"]) for p in group):
            info = "指定人員補查仍有未確認項目，請查看人員明細"
        elif any(w.startswith("本人補查未完成，沿用已查證紀錄：") for p in group for w in p["warnings"]):
            info = "指定人員差勤登入未完成，沿用已查證紀錄，請查看人員明細"
        db.execute("UPDATE person_checks SET state='finished' WHERE job=?", (job,))
    if command["action"] == "rules" and not command.get("refresh"):
        apply_annual_rule(db, row["month"], command["rule"], now)
        info = "全隊年度規則已儲存，其他有效月份依序重算"
    if any(not p["number"] for p in result["people"]):
        info += "，部分或全部人員未比對 Excel"
    if any(p["pending"] for p in checked):
        info += "，仍有停休待查"
    if command["action"] in ("query","duty","verify","missing"):
        keep_public_notice(safe_result(row),result)
    if command.get("teamDays"):
        saved=saved_preview(db,row["month"])
        if saved:
            people={p["name"]:p for p in result["people"]}
            selected={(name,d) for _,name,d in command["teamDays"]}
            for _,name,cells in saved["firstRows"]:
                if name in people:
                    for day in range(1,len(cells)+1):
                        if (name,day) in selected:
                            cells[day-1]=people[name]["top"][day-1]
            saved["updated"]=now
            save_preview(db,row["month"],saved)
    previous=safe_result(row) or {}
    action=command["action"]
    if action in ("query","duty"):
        people=result["people"] if action=="query" else [result["people"][command["index"]]]
        scope={(name,d) for _,name,d in command["teamDays"]} if command.get("teamDays") else None
        observe_duty(db,row["month"],people,now,job,owned=scope or (),scope=scope,previous=previous.get("people",[]))
        if scope:
            old={p["name"]:p for p in previous.get("people",[])}
            current={p["name"]:p for p in people}
            for no,name,day in command["teamDays"]:
                prior=old.get(name)
                p=current.get(name)
                actual=duty_cell(p,day) if p and len(p.get("top",[]))>=day else None
                operation(db,row["month"],now,"系統","勤務明細回查","勤務系統",job=job,
                          name=name,number=no,day=day,status="已讀取" if actual else "未確認",
                          before=duty_cell(prior,day) if prior and len(prior.get("top",[]))>=day else None,
                          after=actual)
    pending=db.execute("SELECT 1 FROM ot_operations WHERE job=? AND status='處理中'",(job,)).fetchone()
    if pending:
        value=info+" · "+str(result.get("queried",""))
        if action=="review":
            value=result["people"][command["index"]]["moves"]
        elif action=="rules":
            value=dict(rule=result["rule"],limits=hour_limits(db,row["month"]))
        db.execute("UPDATE ot_operations SET actual=? WHERE job=? AND status='處理中'",(log_value(value),job))
    else:
        operation(db,row["month"],now,"系統","校正後回查" if command.get("teamDays") else "排程或背景查核",
                  "勤務系統" if action in ("query","duty") else "超勤管理",job=job,
                  before=previous.get("queried",""),after=info)
    compare_corrections(db,result,command,now)
    db.execute("UPDATE months SET result=?,stamp=?,updated=?,state='done',lease='',info=? WHERE job=?",
               (json.dumps(result,ensure_ascii=False),now,now,info,job))
    return response()


def month_length(month):
    y,m = map(int,month.split("-"))
    return calendar.monthrange(y+1911,m)[1]


def valid_rows(rows,month,*,reference=False):
    if not isinstance(rows,list) or not 1<=len(rows)<=100:
        return False
    names, numbers = set(),set()
    for row in rows:
        if not isinstance(row,list) or len(row)!=3:
            return False
        no,name,cells = row
        if no is not None or reference:
            if type(no)!=int or not 1<=no<=999 or no in numbers:
                return False
            numbers.add(no)
        if (not isinstance(name,str) or not re.fullmatch(r"[\w·・]{1,24}",name)
                or name in names or not isinstance(cells,list) or len(cells)!=month_length(month)
                or any(not isinstance(v,str) or len(v)>32 for v in cells)
                or re.search(r"[a-z][1289]\d{8}|tyfd\d+",name+" "+" ".join(cells),re.I)):
            return False
        names.add(name)
    return True


def legacy_rows(month,text):
    lines = text.splitlines()
    header = re.match(re.escape(month)+r" 勤務基準表第一列（唯讀）｜(\d+) 人，",lines[0] if lines else "")
    if not header or int(header[1])!=len(lines)-1:
        return []
    rows = []
    for line in lines[1:]:
        match = re.fullmatch(r"(?:(\d{1,3}) 番|番號待核) (\S+?)｜(.+)",line)
        if not match:
            return []
        cells = [""]*month_length(month)
        if match[3]!="全月空白":
            for group in match[3].split("　"):
                code,_,days = group.rpartition(" ")
                if not code or not re.fullmatch(r"\d{1,2}(、\d{1,2})*",days):
                    return []
                for day in map(int,days.split("、")):
                    if not 1<=day<=len(cells) or cells[day-1]:
                        return []
                    cells[day-1] = code
        rows.append([int(match[1]) if match[1] else None,match[2],cells])
    return rows if valid_rows(rows,month) else []


def saved_preview(db,month):
    record = db.execute("SELECT payload FROM duty_preview WHERE month=?",(month,)).fetchone()
    if record:
        return json.loads(record[0])
    old = db.execute("SELECT updated,info FROM team WHERE month=? AND mode='dutyView' AND state='done'",(month,)).fetchone()
    if old:
        first = legacy_rows(month,old[1])
        if first:
            return dict(firstRows=first,updated=old[0])


def save_preview(db,month,payload):
    db.execute("INSERT OR REPLACE INTO duty_preview VALUES(?,?)",(month,json.dumps(payload,ensure_ascii=False)))


def preplan_baseline(db,month):
    row = db.execute("SELECT payload FROM preplan_history WHERE month=? ORDER BY rowid DESC LIMIT 1",
                     (month,)).fetchone()
    return json.loads(row[0])["baseline"] if row else {}


def archive_preplan(db,team,saved,confirmed,*,future_swaps=None):
    # Advance only verified cells. A later query, skipped day or unselected edit is not proof of ownership.
    month = team["month"]
    baseline = preplan_baseline(db,month)
    plans = {name:(no,cells) for no,name,cells in saved["reference"]}
    live = {name:(no,cells) for no,name,cells in saved["firstRows"]}
    changed,previous = [],{}
    if not isinstance(confirmed,list) or len(confirmed)>3100:
        return
    for item in confirmed:
        if not isinstance(item,list) or len(item)!=3:
            return
        name,day,hours = item
        if (not isinstance(name,str) or name not in plans or name not in live or type(day)!=int
                or plans[name][0]!=live[name][0] or not 1<=day<=len(live[name][1]) or not isinstance(hours,list)
                or any(type(h)!=int or not 8<=h<32 for h in hours)):
            return
        code,actual = plans[name][1][day-1],live[name][1][day-1]
        if (not actual or (not code and (not hours or len(set(hours))!=len(hours) or actual!=f"休{len(hours)}"))
                or (code and (hours or (actual!=code and not (converted_leave(code,actual)))))):
            continue
        if team["mode"]=="revision":
            prior = baseline.get(name,{}).get(str(day))
            swap = (future_swaps or {}).get((name,day))
            if swap:
                if (prior and not swap.get("openSheet")) or (swap["no"],swap["target"],swap["hours"])!=(live[name][0],code,hours):
                    continue
                previous.setdefault(name,{})[str(day)] = swap["top"]
            elif prior:
                previous.setdefault(name,{})[str(day)] = prior[1]
            else:
                continue
        baseline.setdefault(name,{})[str(day)] = [code,actual,hours]
        changed.append([name,day])
    if changed:
        payload = dict(saved,baseline=baseline,changed=changed,previous=previous,mode=team["mode"])
        db.execute("INSERT INTO preplan_history VALUES(?,?,?,?,?)",
                   (team["job"],month,saved["updated"],saved["source"],json.dumps(payload,ensure_ascii=False)))


def converted_leave(code,target):
    return code in ("○","△","公","補","病","喪","❤") and (
        target=="連○" or target=="連"+code or
        (code=="○" and target in ("連△","連公","連補","連病","連喪","連❤")))


def preview_windows(first,windows):
    """Keep only time and leave type for the same verified roster and readback."""
    result = {}
    if not isinstance(windows,dict):
        return result
    for _,name,cells in first:
        rows = windows.get(name)
        if not isinstance(rows,list) or len(rows)>len(cells):
            continue
        valid = {}
        for row in rows:
            if (not isinstance(row,list) or len(row) not in (1,3) or type(row[0])!=int
                    or not 1<=row[0]<=len(cells) or str(row[0]) in valid):
                break
            if len(row)==1:
                valid[str(row[0])]=None
                continue
            day,kind,end = row
            if (not isinstance(kind,str) or not re.fullmatch(r"[\u3400-\u9fff()（）]{1,24}",kind)
                    or not isinstance(end,str) or not re.fullmatch(r"(?:[01]\d|2[0-3])(?::[0-5]\d)?|24",end)):
                break
            cell=cells[day-1].strip()
            if (not cell or re.match(r"連?[○⊙消]|月補|消防節",cell) or re.fullmatch(r"(?:休\d+|停\d+|\s)+",cell)
                    or re.search("輪休|月補|消防節|停休|休息",kind)):
                continue
            suffix="翌" if int(end[:2])<8 or end=="08" else ""
            valid[str(day)]=f"{kind} 08–{suffix}{end}"
        else:
            result[name]=valid
    return result


def capture_preview(db,team,data,now,*,future_swaps=None):
    mode,month = team["mode"],team["month"]
    if mode=="sheet":
        saved = saved_preview(db,month)
        if not saved or saved.get("source")=="Excel":
            return
    elif mode=="dutyView" or (mode in ("initial","sheetInitial","revision") and team["state"]=="writing"):
        first = data.get("firstRows") or legacy_rows(month,data["text"])
        if not valid_rows(first,month):
            return False if data.get("firstRows") else None
        owned={(name,d):hours for name,d,hours in data.get("confirmedDays",[])}
        observe_duty(db,month,[dict(name=name,number=no,top=cells) for no,name,cells in first],
                     now,team["job"],owned=owned)
        saved = dict(firstRows=first,updated=now)
        previous = saved_preview(db,month)
        if (previous and previous.get("source") in ("Excel","GSheet") and mode=="dutyView"
                and valid_rows(previous.get("reference"),month,reference=True)):
            saved.update(source=previous["source"],reference=previous["reference"],
                         referenceAt=previous.get("referenceAt",previous["updated"]))
    else:
        return
    ref = data.get("reference")
    if saved.get("source")!="Excel" and valid_rows(ref,month,reference=True):
        source = data.get("source") if mode=="revision" else "Excel" if mode=="initial" else "GSheet"
        if source not in ("Excel","GSheet"):
            return False
        saved.update(reference=ref,source=source,referenceAt=now,referenceStale=False)
        if team["state"]=="writing" and mode in ("initial","sheetInitial","revision"):
            archive_preplan(db,team,saved,data.get("confirmedDays",[]),future_swaps=future_swaps)
    elif mode in ("sheet","dutyView") and saved.get("source")!="Excel":
        # Preserve comparison context only. Dispatch still requires a new source read.
        if saved.get("source")=="GSheet":
            saved.setdefault("referenceAt",saved["updated"])
        saved["referenceStale"]=True
    if mode!="sheet":
        saved["leaveAtEight"]=preview_windows(first,data.get("leaveAtEight"))
    save_preview(db,month,saved)


def adjacent_rows(db,month):
    """Use the newest successful duty rows, never a changed number as identity."""
    year,m=map(int,month.split("-"))
    result={}
    for offset,side in ((-1,"previous"),(1,"following")):
        y,index=divmod(year*12+m-1+offset,12)
        period=f"{y}-{index+1:02}"
        preview=saved_preview(db,period)
        row=db.execute("SELECT * FROM months WHERE month=?",(period,)).fetchone()
        report=safe_result(row) if row and row["state"]=="done" else None
        if report and (not preview or (row["stamp"] or 0)>=preview["updated"]):
            rows=[(p["name"],p["top"]) for p in report["people"]]
        elif preview and valid_rows(preview.get("firstRows"),period):
            rows=[(name,cells) for _,name,cells in preview["firstRows"]]
        else:
            continue
        names=[name for name,_ in rows]
        for name,cells in rows:
            if names.count(name)==1:
                result.setdefault(name,{})[side]=cells
                if side=="previous" and report and (not preview or (row["stamp"] or 0)>=preview["updated"]):
                    person=next(p for p in report["people"] if p["name"]==name)
                    details=person.get("details",{}).get(str(len(cells)),[])
                    if details and "休" in cells[-1] and not re.search("[○⊙消]",cells[-1]):
                        result[name]["lastActive"]=not any(
                            d[0] not in ("休息","停休") and re.search(r"(?:翌日\s*)?(?:08(?::00)?|07:59)$",d[1])
                            for d in details if len(d)>=2)
    return result


def edge_warnings(top,neighbors,converted):
    result={}
    for side,step in (("previous",1),("following",-1)):
        edge=neighbors.get(side,[])
        if side=="following" and not any(cell.strip() for cell in edge):
            continue
        # Trailing leave alone does not prove the adjoining month is complete.
        uncertain=not edge
        for raw in (reversed(edge) if step==1 else edge):
            code="".join(raw.split()).replace("請","△")
            if code.removeprefix("連") not in ("△","○","公","補","病","喪","❤"):
                if not re.fullmatch(r"(休\d+)+",code):
                    uncertain=True
                break
            uncertain=code=="連○"
        if not uncertain:
            continue
        days=[]
        for day in (range(1,len(top)+1) if step==1 else range(len(top),0,-1)):
            code=top[day-1].strip()
            if not code or re.fullmatch(r"(休\d+)+",code):
                break
            days.append(day)
        while days and top[days[-1]-1].strip() in ("○","連○","⊙","月補","消","消防節假"):
            days.pop()
        for day in days:
            if day not in converted:
                result[day]="跨月連假待核，"+("上" if step==1 else "下")+"月請假起訖未確認"
    return result


def prior_active(top,day,neighbors,details=None):
    prior=top[day-2] if day>1 else (neighbors.get("previous") or [""])[-1]
    code="".join(prior.split())
    if day==1 and not code:
        return None
    if "休" not in code or re.search("[○⊙消]",code):
        return False
    if re.fullmatch(r"(?:休\d+)+",code):
        return True
    if day==1:
        return neighbors.get("lastActive")
    if details is not None:
        rows=details.get(str(day-1),[])
        if not rows or any(r[0] not in ("休息","停休") and re.search(r"(?:08(?::00)?|07:59)$",r[1])
                           for r in rows if len(r)>=2):
            return False
    return code[-1:].isdigit() and not re.search(r"(?:補|△|請)\d+$",code)


def month_resubmit(person,neighbors):
    """Read the current monthly details even when the earlier preview is hidden."""
    top,details=person["top"],person.get("details",{})
    days=[]
    for day,cell in enumerate(top,1):
        if not cell.strip() or re.match(r"連?[○⊙消]|月補|消防節",cell.strip()):
            continue
        if any(len(r)>=2 and re.match(r"0?8(?::00)?[–-]",r[1]) and r[0]
               and not re.search("輪休|月補|消防節|停休|休息",r[0])
               for r in details.get(str(day),[])) and prior_active(top,day,neighbors,details):
            days.append(day)
    return days


def preview_report(month,saved,red,limits,adjacent=None):
    lookup = {name:(no,plan) for no,name,plan in saved.get("reference",[])}
    people = []
    for number,name,top in saved["firstRows"]:
        no,plan = lookup.pop(name,(number,None))
        warnings = {}
        neighbors=(adjacent or {}).get(name,{})
        def neighbor(side):
            cells=neighbors.get(side)
            return dict(top=cells,lower=[""]*len(cells),details={}) if cells else None
        previous,following=neighbor("previous"),neighbor("following")
        if red is not None:
            info = office_leave(dict(top=top,lower=[""]*len(top),details={}),month,set(red),previous,following,
                                limits.get("leaveDays",7),limits.get("publicMin",8))
            warnings = info.get("errors",{})
            if adjacent is not None:
                for day,reason in edge_warnings(top,neighbors,set(info["days"])).items():
                    warnings.setdefault(day,reason)
        differences = {}
        converted = set()
        if plan and red is not None and any(v.startswith("連") for v in top):
            source = office_leave(dict(top=plan,lower=[""]*len(plan),details={}),month,set(red),previous,following,
                                  limits.get("leaveDays",7),limits.get("publicMin",8))
            converted = set(source["days"])
        for i,expected in enumerate(plan or [],1):
            actual = top[i-1].strip()
            if (i in converted and converted_leave(expected,actual)
                    and (actual=="連○")==(i in red)):
                continue
            if expected!=actual and not (not expected and re.fullmatch(r"休\d+",actual)):
                differences[i] = expected or "未排假"
        windows=saved.get("leaveAtEight",{}).get(name)
        resubmit={} if windows is not None else None
        previous_unknown=False
        incomplete=windows is None
        for key,label in (windows or {}).items():
            day=int(key)
            active=prior_active(top,day,neighbors)
            if active:
                if label is None:
                    incomplete=True
                else:
                    resubmit[day]=label
            elif active is None:
                previous_unknown=True
        people.append(dict(number=no,name=name,top=top,warnings=warnings,differences=differences,
                           resubmit=resubmit,previousUnknown=previous_unknown,leaveIncomplete=incomplete,
                           matched=plan is not None))
    return dict(people=sorted(people,key=lambda p:p["number"] or 1000),red=red,updated=saved["updated"],
                source=saved.get("source",""),missing=list(lookup),
                missingNumbers={name:no for name,(no,_) in lookup.items()},
                referenceAt=saved.get("referenceAt"),referenceStale=saved.get("referenceStale",False))
