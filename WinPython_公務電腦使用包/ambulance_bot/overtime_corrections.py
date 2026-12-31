"""Compare rest corrections with their original records and retain review history."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import secrets

from .overtime_rules import safe_result


def pending_on_repayment(changes):
    """A separate, unscheduled loss does not undo the officer's repayment plan."""
    return (any(r[2]=="paid" for r in changes) and any(r[2]=="missed" for r in changes)
            and all((r[2]=="paid" and r[5]) or (r[2]=="missed" and not r[5]) for r in changes))


def before_edit(plan,changes,base):
    """Restore only a uniquely accounted, fully scheduled loss for comparison."""
    missed=[r for r in changes if r[2]=="missed"]
    if (len(missed)==1 and missed[0][5] and plan and not set(missed[0][1]).intersection(plan)
            and all(r[2] in ("missed","paid") for r in changes)
            and len(plan)+len(missed[0][1])==base+sum(len(r[1]) for r in changes if r[2]=="paid")):
        return sorted(plan+missed[0][1])
    return plan


def last_duty_unchanged(p,day,plan,changes):
    """Keep the original full rest when only full days off remain. Never change the sheet."""
    if (len(p["top"])<28 or not changes or not all(r[2] in ("missed","away") and not r[5] for r in changes)
            or p["lower"][day-1].strip() or not re.fullmatch(r"(休\d+)+","".join(p["top"][day-1].split()))
            or any(day in move[:2] for move in p["moves"]) or p.get("gaps",{}).get(str(day))
            or not isinstance(plan.get(day),list) or not plan[day] or rest_signature(p,day)!=plan[day]):
        return False
    slots=[h for r in changes for h in r[1]]
    if not slots or len(slots)!=len(set(slots)) or not set(slots)<=set(plan[day]):
        return False
    for d in range(day+1,len(p["top"])+1):
        top="".join(p["top"][d-1].split()).replace("請","△")
        lower="".join(p["lower"][d-1].split()).replace("請","△")
        # A callout on a rotation day does not create a regular rest slot.
        rotation = re.fullmatch(r"(連?[○⊙])((?:停[1-9][0-9]?)+)",top)
        if rotation and lower==rotation[2]:
            details = p.get("details",{}).get(str(d),[])
            hours = sum(map(int,re.findall(r"停([0-9]+)",lower)))
            if (hours>24 or any(r[0] not in ("輪休","月輪休","連休(輪休)","停休") for r in details)
                    or any(not re.fullmatch(r"[1-9][0-9]?",str(r[2])) for r in details if r[0]=="停休")
                    or details and sum(int(r[2]) for r in details if r[0]=="停休")!=hours):
                return False
            top,lower = rotation[1],""
        if (not re.fullmatch(r"連?[○⊙消△補❤喪病公]",top) or lower not in ("",top,top[-1])
                or isinstance(plan.get(d),list) and plan[d] or p.get("plan",{}).get(str(d))
                or p.get("historyCodes",{}).get(str(d))==""):
            return False
    return True


def change_review(p,day,top,lower,plan,changes,base,total,floor,closed):
    if (pending_on_repayment(changes) or lower or not re.fullmatch(r"(休\d+)+",top) or not isinstance(plan,list) or not plan
            or any(day in move[:2] for move in p["moves"]) or floor is None
            or p.get("notices",{}).get(str(day)) or p.get("public_leave",{}).get(str(day))
            or any(str(v).strip() for v in p.get("hourly_leave",{}).get(str(day),[]))):
        return
    excel=plan
    plan=before_edit(plan,changes,base)
    seen,cut = set(),set()
    carry = set()
    for _,slots,kind,_,_,dest in changes:
        if seen.intersection(slots) or not set(slots)<=set(plan):
            return
        seen.update(slots)
        if kind=="away" or (closed and kind=="missed" and not dest):
            carry.update(slots)
        elif kind in ("missed","return"):
            cut.update(slots)
    hours = sorted(set(plan)-cut)
    if len(plan)-sum(len(r[1]) for r in changes if r[2]=="paid")<base:
        return
    if len(hours)+sum(len(r[1]) for r in changes if r[2]=="missed")<base:
        return
    restore = bool(carry)
    if restore and (cut or any(r[2]=="paid" for r in changes)):
        return
    actual = []
    rows = p["details"].get(str(day),[])
    if not rows:
        return
    for row in rows:
        if row[0]!="休息" or any(str(v).strip() for v in row[3:]):
            return
        pair = re.fullmatch(r"([01]\d|2[0-3])(?::00)?[–-]([01]\d|2[0-4])(?::00)?",row[1])
        if not pair or not str(row[2]).isdigit() or not 0<=int(row[2])<=24:
            return
        start = int(pair[1])+(24 if int(pair[1])<8 else 0)
        if (start+int(row[2]))%24!=int(pair[2])%24:
            return
        if not int(row[2]) and (not restore or len(rows)!=1 or start not in plan or top!="休0"):
            return
        actual.extend(range(start,start+int(row[2])))
    repayment = bool(changes) and all(r[2]=="paid" for r in changes)
    if repayment:
        if not all(r[5] for r in changes) or not actual or len(plan)-len(seen)<base:
            return
        carry=seen
    expected = sorted(set(plan)-carry)
    if (sorted(actual)!=expected or hours==expected or len(set(plan))!=len(plan)
            or sum(map(int,re.findall(r"\d+",top)))!=len(actual)):
        return
    def fmt(slots):
        ranges = []
        for h in slots:
            if ranges and ranges[-1][1]==h:
                ranges[-1][1] += 1
            else:
                ranges.append([h,h+1])
        return "、".join(("翌日" if a>=24 else "")+f"{a%24:02}–{b%24:02}" for a,b in ranges) or "休0"
    why = "、".join(("跨月補回 "+r[5] if r[2]=="return" else "未休 "+r[4])+" "+r[3]
                   for r in changes if r[2] in ("missed","return"))
    if repayment:
        why = "補回 "+"、".join(r[4]+" "+r[3] for r in changes)
    if restore:
        why = "跨月待補，恢復原排" if any(not r[5] for r in changes) else "跨月補回，恢復原排"
    label = f"{fmt(expected)} → {fmt(hours)}（{why}，校正後 {total+len(hours)-len(actual)}／應休 {floor}）"
    return dict(original=excel,hours=hours,old=len(actual),restore=restore,repayment=repayment,changes=changes,total=total,floor=floor,
                workdays=p["workdays"],label=label)


def schedule_items(p,no,plan,protected):
    """Offer only explicit Excel mismatches with an unambiguous opposite duty record."""
    warnings = p.get("warnings",[])
    excel = [w for w in warnings if w.startswith("Excel輪休基準表與勤務系統")]
    if (len(excel)!=1 or not p.get("personId") or str(no)!=str(p["number"])
            or any(w.startswith(("休息異動表","Excel","個人明細")) for w in warnings if w not in excel)):
        return
    match = re.fullmatch(r"Excel輪休基準表與勤務系統整日假別不同：(\d{1,2}(?:、\d{1,2})*) 日（班表：([^（）]+)）",excel[0])
    if not match:
        return
    days,labels = list(map(int,match[1].split("、"))),match[2].split("、")
    if len(days)!=len(labels) or len(set(days))!=len(days) or not all(1<=d<=len(p["top"]) for d in days):
        return
    for day,label in zip(days,labels):
        rows = p["details"].get(str(day),[])
        if (day in protected or p["lower"][day-1].strip() or len(rows)!=1 or len(rows[0])!=4
                or rows[0][3].strip() or any(r[0]==day for r in p.get("rest_changes",[]))
                or any(p.get(k,{}).get(str(day)) for k in ("notices","public_leave","hourly_leave"))):
            continue
        top = p["top"][day-1].strip()
        hours = plan.get(day,[])
        before = rest_signature(p,day)
        if label=="上班" and top=="○" and rows[0][:3]==["輪休","08–20","8"]:
            target,slots = "",hours
        elif label=="輪休" and top in ("休2","休3","休4") and not hours and rows[0][0]=="休息":
            target,slots = "○",before
        else:
            continue
        if (not isinstance(slots,list) or len(slots) not in (2,3,4) or not 8<=slots[0]<=slots[-1]<32
                or slots!=list(range(slots[0],slots[0]+len(slots)))):
            continue
        span = ("翌日" if slots[0]>=24 else "")+f"{slots[0]%24:02}–{(slots[-1]+1)%24:02}"
        text = f"上班 → 輪休（移除休息 {span}）" if target else f"輪休 → 上班（恢復休息 {span}）"
        yield dict(no=int(no),name=p["name"],personId=p["personId"],role=p["role"],day=day,
                   top=top,lower="",target=target,hours=hours,before=before,
                   label=f"{no} 番 {p['name']}　{day} 日　{text}")


def link_repayments(p,plan,items,base):
    """Validate all related dates together, including one debt paid in installments."""
    records=p.get("rest_changes",[])
    candidates={v["day"]:(k,v) for k,v in items.items() if v["name"]==p["name"] and v.get("changes")}
    graph={}
    invalid=set()
    for paid in records:
        if paid[2]!="paid":
            continue
        dest=paid[0]
        graph.setdefault(dest,set())
        matches=[r for r in records if r[2]=="missed" and r[3:]==paid[3:]]
        if len(matches)!=1:
            invalid.add(dest)
        for missed in matches:
            src=missed[0]
            graph.setdefault(src,set()).add(dest)
            graph[dest].add(src)
            if (src>=dest or len(missed[1])!=len(paid[1]) or
                    [src,len(missed[1]),paid[3],dest] not in p.get("rest_sheet",[])):
                invalid.add(src)
    for day,(key,item) in candidates.items():
        if day not in graph and any(r[2]=="missed" and r[5] and not set(r[1])<=set(item["original"])
                                    for r in item["changes"]):
            items.pop(key,None)
    pending=set(graph)
    while pending:
        group={pending.pop()}
        queue=list(group)
        while queue:
            new=graph[queue.pop()]-group
            group.update(new)
            queue.extend(new)
        pending-=group
        valid=not group.intersection(invalid)
        for d in group:
            parts=[r for r in records if r[0]==d]
            spans=[h for r in parts for h in r[1]]
            if (not isinstance(plan.get(d),list) or not 1<=d<=len(p["top"]) or p["lower"][d-1].strip()
                    or any(d in m[:2] for m in p["moves"]) or len(spans)!=len(set(spans))
                    or not set(spans)<=set(before_edit(plan[d],parts,base))
                    or any(r[2] not in ("paid","missed") for r in parts)):
                valid=False
                break
            if any(r[2]=="missed" and r[5] and sum(t[2]=="paid" and t[3:]==r[3:] for t in records)!=1 for r in parts):
                valid=False
            target=sorted(set(plan[d])-{h for r in parts if r[2]=="missed" for h in r[1]})
            current=candidates[d][1]["hours"] if d in candidates else rest_signature(p,d)
            if pending_on_repayment(parts) and current==plan[d]:
                continue
            if current!=target:
                valid=False
        edits=group.intersection(candidates)
        for d in edits:
            key,item=candidates[d]
            if not valid:
                items.pop(key,None)
                continue
            if len(group)>=3 or any(not set(r[1])<=set(plan[r[0]]) for r in records if r[0] in group):
                item["linkedChanges"]=[r for r in records if r[0] in group]
                item["linkedHours"]=[[day,rest_signature(p,day)] for day in sorted(group-edits)]
            if len(edits)>1:
                peers=sorted(edits-{d})
                item["partner"]=peers[0]
                item["partners"]=peers
                item["label"]+="（與 "+"、".join(map(str,peers))+" 日連動）"



def settled_zero(p,day,plan,base):
    """Only a complete, unambiguous same-month transfer releases the later-day guard."""
    records=p.get("rest_changes",[])
    source=[r for r in records if r[0]==day]
    if len(source)!=1 or source[0][2]!="missed" or not source[0][5]:
        return
    missed=source[0]
    paid=[r for r in records if r[2]=="paid" and r[3:]==missed[3:]]
    if len(paid)!=1:
        return
    paid=paid[0]
    dest=paid[0]
    original,hours=plan.get(day),plan.get(dest)
    if (not isinstance(original,list) or not isinstance(hours,list) or not original
            or sorted(missed[1])!=original or len(paid[1])!=len(original)
            or not set(paid[1])<=set(hours) or len(hours)-len(paid[1])<base
            or not day<dest<=len(p["top"]) or sum(r[0]==dest for r in records)!=1
            or not any(tuple(r)==(day,len(original),missed[3],dest) for r in p.get("rest_sheet",[]))
            or any(d in move[:2] for move in p["moves"] for d in (day,dest))
            or p["lower"][day-1].strip() or p["lower"][dest-1].strip()
            or p["top"][day-1].strip()!="休0" or p["top"][dest-1].strip()!=f"休{len(hours)}"
            or rest_signature(p,day)!=[] or rest_signature(p,dest)!=hours):
        return
    return dict(missed=missed,paid=paid,hours=hours)


def rest_exclusions(p,plan,items,blocked,reason,unresolved,pending_rest):
    no=p["number"]
    planned={item["day"] for item in items.values() if item["name"]==p["name"]}
    public=[]
    for d,cell in enumerate(p["top"],1):
        if d in planned or d in pending_rest:
            continue
        hours=plan.get(d)
        top="".join(cell.split())
        if hours=="公假" and "公" in top and "休" in top:
            public.append(str(d))
            continue
        if not re.search(r"休\d",top):
            continue
        actual=rest_signature(p,d)
        changes=[r for r in p.get("rest_changes",[]) if r[0]==d]
        if isinstance(hours,list) and hours:
            cut={h for r in changes if r[2] in ("missed","return") for h in r[1]}
            if not reason and last_duty_unchanged(p,d,plan,changes):
                continue
            if (not reason and actual==hours and pending_on_repayment(changes)
                    and not p["lower"][d-1].strip() and re.fullmatch(r"(休\d+)+",top)
                    and not any(d in move[:2] for move in p["moves"])):
                spans=[h for r in changes for h in r[1]]
                if len(spans)==len(set(spans)) and set(spans)<=set(hours):
                    continue
            if actual==[h for h in hours if h not in cut]:
                continue
        why=reason
        if not why:
            if hours=="公假":
                why="Excel 列為公假，請核對假別"
            elif not hours:
                why="缺少可比對的 Excel 休息時段"
            elif p["lower"][d-1].strip() or not re.fullmatch(r"休\d+",top):
                why="含假別、停休或混合勤務"
            elif changes or any(d in (r[0],r[3]) for r in p.get("rest_sheet",[])) or any(d in r[:2] for r in p["moves"]):
                why="涉及休息異動或遞補，請核對異動表"
            elif actual is None or len(p["details"].get(str(d),[]))!=1:
                why="勤務明細缺漏、分段或時數不符"
            elif any(z<d for z in unresolved) and (len(hours)>2 or len(actual)>len(hours)):
                why="前次休0尚未核實補回"
            elif any(str(v).strip() for v in p["details"][str(d)][0][3:]):
                why="休息明細已有事由"
            else:
                why="非可直接替換的時段或時數，請人工核對"
        blocked.append(f"{no} 番　{d} 日　{why}")
    if public:
        blocked.append(f"{no} 番　{'、'.join(public)} 日　公假分段休息，無一般休息原排，請由公假與訓練管理核對")


def correction_items(people, plans, mode, year, rule=None, *, open_month=False, closed=False, blocked=None, expanded=False, pending_rest=()):
    """Only the server snapshot and selected book can provide review candidates."""
    items = {}
    by_person = {(str(no),name):days for no,name,days in plans}
    named={name for name,key in correction_keys(people) if not key} if mode=="rest" else set()
    for p in people:
        no, name = str(p["number"]),p["name"]
        by_name=bool(p.get("personId")=="" and name in named)
        if "personId" in p:
            matches = [(n,days) for n,label,days in plans if label==name]
            if (len(matches)!=1 or not p["personId"] and not by_name
                    or by_name and (str(matches[0][0])!=no or p["role"]=="分隊長")):
                if blocked is not None and mode=="rest":
                    rest_exclusions(p,matches[0][1] if len(matches)==1 else {},items,blocked,
                                    "勤務、Excel 或歷史姓名無法唯一核對",[],pending_rest)
                continue
            no,plan = matches[0]
        else:
            plan = by_person.get((no,name))
        if plan is None or "實習" in p["role"] or (mode=="rest" and any(
                w.startswith("休息異動表") for w in p.get("warnings",[]))):
            if blocked is not None and mode=="rest":
                rest_exclusions(p,plan or {},items,blocked,"休息異動表未核實" if plan and "實習" not in p["role"] else "名冊或職稱未符合",[],pending_rest)
            continue
        protected = {d for a,b,*_ in p["moves"] for d in (a,b)}
        protected.update(d for a,_,_,b in p.get("rest_sheet",[]) for d in (a,b))
        if mode=="schedule":
            for item in schedule_items(p,no,plan,protected):
                items[secrets.token_hex(16)] = item
            continue
        base = (rule or {}).get("member" if p["role"]=="隊員" else "officer",
                                4 if year>=116 and p["role"]!="隊員" else 2)
        extra = (rule or {}).get("extra",0 if year>=116 else 2)
        work,total = p.get("workdays"),p.get("rest_total")
        counted = sum(int(h) for cell in p["top"] for h in re.findall(r"休\s*(\d+)",cell))
        floor = None
        if (type(work)==int and 0<work<=len(p["top"]) and type(total)==int and total==counted
                and not any(re.search("[○⊙]",c) and re.search(r"休\s*\d",c) for c in p["top"])):
            floor = work*base+extra
        unresolved,settled=[],[]
        for day,(top,lower) in enumerate(zip(p["top"],p["lower"]),1):
            top, lower = "".join(top.split()), "".join(lower.split())
            if "休0" in top:
                proof=settled_zero(p,day,plan,base) if mode=="rest" else None
                if proof:
                    settled.append(proof)
                else:
                    unresolved.append(day)
            earlier_zero=bool(unresolved or any(r["paid"][0]>=day for r in settled))
            changes = [r for r in p.get("rest_changes",[]) if r[0]==day]
            if mode=="rest" and day in pending_rest:
                continue
            if mode=="rest" and changes:
                if last_duty_unchanged(p,day,plan,changes):
                    continue
                item = change_review(p,day,top,lower,plan.get(day),changes,base,total,floor,closed)
                if item:
                    item.update(no=int(no),name=name,role=p["role"],day=day,top=top,lower=lower,
                                label=f"{no} 番 {name}　{day} 日　"+item["label"])
                    if p.get("personId"):
                        item["personId"] = p["personId"]
                    if by_name:
                        item["byName"]=True
                    items[secrets.token_hex(16)] = item
                continue
            target=plan.get(day)
            if (mode=="rest" and expanded and floor is not None and p.get("personId") and not lower
                    and day not in protected and re.fullmatch(r"休0|(?:休[1-9]\d*)+",top)
                    and isinstance(target,list) and target and target==sorted(set(target))
                    and 8<=target[0]<=target[-1]<32 and not any(p.get(k,{}).get(str(day))
                        for k in ("notices","public_leave","hourly_leave"))
                    and all(r and r[0]=="休息" and not any(str(x).strip() for x in r[3:])
                            for r in p["details"].get(str(day),[]))):
                before=rest_signature(p,day)
                if isinstance(before,list) and before!=target:
                    delta=len(target)-len(before)
                    if (len(target)<base or earlier_zero and len(target)>2 or (delta<0 and (not open_month and total+delta<floor
                            or earlier_zero or any(int(k)<day and v for k,v in p.get("gaps",{}).items())))
                            or (not before and (p.get("gaps",{}).get(str(day)) or p.get("notes",{}).get(str(day))))):
                        continue
                    def time_text(slots):
                        return "、".join(f"{h%24:02}–{(h+1)%24:02}" for h in slots) or "休0"
                    items[secrets.token_hex(16)]=dict(no=int(no),name=name,role=p["role"],personId=p["personId"],
                        day=day,top=top,lower="",hours=target,original=target,old=len(before),beforeHours=before,
                        exact=True,total=total,floor=floor,workdays=work,
                        label=f"{no} 番 {name}　{day} 日　{time_text(before)} → {time_text(target)}（依 Excel）")
                    continue
            rows = [r for r in p["details"].get(str(day),[]) if r[0]=="休息"]
            if len(rows)!=1 or not str(rows[0][2]).isdigit():
                continue
            old = int(rows[0][2])
            time_range = rows[0][1].replace(":00","").replace("-","–")
            hours = plan.get(day,[])
            guard = {}
            if mode=="rotation":
                if not re.fullmatch(r"(?:停\d+)*",lower):
                    continue
                if not re.fullmatch(r"連?[○⊙](?:停\d+)*休"+str(old)+r"(?:停\d+)*",top):
                    continue
                label = f"{top} → {re.sub('休[0-9]+','',top)}（只刪休息）"
            else:
                if (hours=="公假" or lower or day in protected or top!=f"休{old}" or old not in (2,4)
                        or len(hours) not in (2,3,4) or earlier_zero and len(hours)>2):
                    continue
                if old==4 and len(hours)<4:
                    pair = re.fullmatch(r"([01]\d|2[0-3])–([01]\d|2[0-3])",time_range)
                    if (len(hours)!=2 or base>2 or hours[1]!=hours[0]+1 or not pair or earlier_zero
                            or (int(pair[2])-int(pair[1]))%24!=4 or len(p["details"][str(day)])!=1
                            or any(str(x).strip() for x in rows[0][3:]) or floor is None or (not open_month and total-2<floor)
                            or any(int(k)<day and v for k,v in (p.get("gaps") or {}).items())):
                        continue
                    guard = dict(total=total,floor=floor,workdays=work)
                elif old==2 and len(hours)==2:
                    pair = re.fullmatch(r"([01]\d|2[0-3])–([01]\d|2[0-3])",time_range)
                    if (not pair or (int(pair[2])-int(pair[1]))%24!=2 or len(p["details"][str(day)])!=1
                            or any(str(x).strip() for x in rows[0][3:])):
                        continue
                    start = int(pair[1]) + (24 if int(pair[1])<8 else 0)
                    if hours==[start,start+1]:
                        continue
                elif (old==4 and (year<116 or p["role"]=="隊員")
                      or time_range!=f"08–{8+old:02}" or hours==list(range(8,8+old))):
                    continue
                ranges = []
                for h in hours:
                    if ranges and ranges[-1][1]==h:
                        ranges[-1][1] += 1
                    else:
                        ranges.append([h,h+1])
                def fmt(h):
                    return ("翌日 " if h>=24 else "")+f"{h%24:02}"
                before = ("翌日 " if int(time_range[:2])<8 else "")+time_range
                label = before+" → "+"、".join(fmt(a)+"–"+fmt(b) for a,b in ranges)
                if guard:
                    label += f"（休4改休2，單筆校正後 {total-2}／應休 {floor}）"
            if p.get("personId"):
                guard["personId"] = p["personId"]
            elif by_name:
                guard["byName"]=True
                label+="（送出前核對姓名）"
            if mode=="rest" and settled and (len(hours)>2 or old>len(hours)):
                guard["settled"]=list(settled)
            items[secrets.token_hex(16)] = dict(**guard,no=int(no),name=name,role=p["role"],day=day,top=top,lower=lower,
                hours=hours,old=old,time=time_range,label=f"{no} 番 {name}　{day} 日　{label}")
        if mode=="rest":
            link_repayments(p,plan,items,base)
        if blocked is not None and mode=="rest":
            rest_exclusions(p,plan,items,blocked,"",unresolved,pending_rest)
    return items


def ensure_corrections(db):
    db.execute("""CREATE TABLE IF NOT EXISTS rest_corrections (
        id INTEGER PRIMARY KEY, month TEXT NOT NULL, person TEXT NOT NULL, name TEXT NOT NULL,
        day INTEGER NOT NULL, job TEXT NOT NULL, mode TEXT NOT NULL, confirmed INTEGER NOT NULL,
        original TEXT NOT NULL, target TEXT NOT NULL, observed TEXT, checked INTEGER,
        UNIQUE(month,person,name,day,job))""")


def rest_signature(person,day):
    """Sorted duty-hour slots. An explicit zero and an absent row are distinct."""
    top = "".join(person["top"][day-1].split())
    counts = re.findall(r"休(\d+)",top)
    rows = [r for r in person["details"].get(str(day),[]) if r and r[0]=="休息"]
    if not rows:
        return "none" if not counts and re.search("[○⊙]",top) else None
    slots = []
    for row in rows:
        if len(row)<3 or not str(row[2]).isdigit():
            return None
        pair = re.fullmatch(r"([01]?\d|2[0-3])(?::00)?[–-]([01]?\d|2[0-4])(?::00)?",str(row[1]))
        if not pair:
            return None
        start,end,hours = int(pair[1]),int(pair[2]),int(row[2])
        start += 24 if start<8 else 0
        if start+hours>32 or (start+hours)%24!=end%24:
            return None
        slots.extend(range(start,start+hours))
    if not counts or sum(map(int,counts))!=len(slots) or len(set(slots))!=len(slots):
        return None
    return sorted(slots)


def correction_keys(people):
    from .overtime_attendance import training_roster
    roster=training_roster({"people":[{"top":[],**p} for p in people]},[])
    return {(p["name"],p.get("personId")):key for key,p in roster.items()}


def log_corrections(db,team,selected,verified,now):
    if not isinstance(verified,list) or len(verified)>len(selected)*2:
        return
    confirmed = {tuple(pair) for pair in verified if isinstance(pair,list) and len(pair)==2
                 and all(type(n)==int for n in pair)}
    for item in selected:
        key=item.get("personId")
        if not key and item.get("byName") and team["mode"]=="rest":
            key="name:"+"".join(item["name"].split())
        if (item["no"],item["day"]) not in confirmed or not key or item.get("before") is None:
            continue
        target = "none" if team["mode"]=="rotation" or item.get("target")=="○" else sorted(item["hours"])
        db.execute("""INSERT OR IGNORE INTO rest_corrections
            (month,person,name,day,job,mode,confirmed,original,target) VALUES(?,?,?,?,?,?,?,?,?)""",
            (team["month"],key,item["name"],item["day"],team["job"],team["mode"],
             now,json.dumps(item["before"]),json.dumps(target)))


def compare_corrections(db,result,command,now):
    # Only compare dates actually reread from the duty system.
    if command["action"] not in ("query","duty") or command.get("targets"):
        return
    people = result["people"]
    if command["action"]=="duty":
        people = [people[command["index"]]]
    selected = {(name,day) for _,name,day in command.get("teamDays",[])}
    keys=correction_keys(result["people"])
    for person in people:
        key=keys.get((person["name"],person.get("personId")))
        if not key:
            continue
        records = db.execute("""SELECT day,max(id) AS id FROM rest_corrections
            WHERE month=? AND person=? AND name=? GROUP BY day""",
            (result["month"],key,person["name"])).fetchall()
        for row in records:
            if selected and (person["name"],row["day"]) not in selected:
                continue
            current = rest_signature(person,row["day"])
            db.execute("UPDATE rest_corrections SET observed=?,checked=? WHERE id=?",
                       (json.dumps(current),now,row["id"]))


def correction_histories(db,month,people):
    keys=correction_keys(people)
    histories = {identity:{} for identity in keys}
    lookup={(name,keys[name,pid]):rows for (name,pid),rows in histories.items()}
    if not histories:
        return histories
    def stamp(ts):
        return datetime.fromtimestamp(ts,timezone(timedelta(hours=8))).strftime("%Y/%m/%d %H:%M:%S")
    for r in db.execute("SELECT * FROM rest_corrections WHERE month=? ORDER BY id DESC",(month,)):
        history = lookup.get((r["name"],r["person"]))
        if history is None:
            continue
        history.setdefault(str(r["day"]),[]).append(dict(
            at=stamp(r["confirmed"]), checked=stamp(r["checked"]) if r["checked"] else "",
            mode=r["mode"],before=json.loads(r["original"]),after=json.loads(r["target"]),
            current=json.loads(r["observed"]) if r["observed"] else None))
    return histories


def correction_source(row):
    if not row:
        return False
    if row["state"] == "done":
        return True
    if row["state"] != "cancelled":
        return False
    # A missing-only job leaves the previous monthly snapshot intact on cancellation.
    try:
        command = json.loads(row["command"])
    except (ValueError, TypeError):
        return False
    return command == {"action":"missing", "month":row["month"]} and safe_result(row) is not None


def review_current(db, month, review):
    if not review:
        return False
    row = db.execute("SELECT * FROM months WHERE month=? AND job=?", (month,review["source"])).fetchone()
    return correction_source(row)


def ensure_operations(db):
    db.execute("""CREATE TABLE IF NOT EXISTS ot_operations(
        id INTEGER PRIMARY KEY, job TEXT, month TEXT, stamp INTEGER, actor TEXT, kind TEXT,
        source TEXT, number TEXT, name TEXT, day INTEGER, prior TEXT, target TEXT, actual TEXT,
        status TEXT, reason TEXT, finished INTEGER)""")
    db.execute("CREATE INDEX IF NOT EXISTS ot_log_month ON ot_operations(month,id)")
    db.execute("CREATE INDEX IF NOT EXISTS ot_log_job ON ot_operations(job,status)")
    db.execute("""CREATE TABLE IF NOT EXISTS ot_observed(
        month TEXT,name TEXT,day INTEGER,record TEXT,PRIMARY KEY(month,name,day))""")
    for table in ("team","months"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS ot_end_{table} AFTER UPDATE OF state ON {table}
            WHEN NEW.state IN ('failed','cancelled','done','ready')
            BEGIN
              UPDATE ot_operations SET finished=NEW.updated,
                status=CASE WHEN NEW.state='cancelled' THEN '已取消'
                            WHEN NEW.state='failed' AND day>0 THEN '未確認'
                            WHEN NEW.state='failed' THEN '失敗'
                            WHEN day>0 THEN '未確認' ELSE '已完成' END,
                reason=CASE WHEN NEW.state='failed' THEN substr(NEW.info,1,400)
                            WHEN day>0 THEN '未取得完整回查，請先核對，勿重送' ELSE '' END
              WHERE job=NEW.job AND status='處理中';
            END""")


def log_value(value):
    if value is None:
        return ""
    if isinstance(value,str):
        return value
    return json.dumps(value,ensure_ascii=False,separators=(",",":"))


def operation(db,month,now,actor,kind,source,*,job=None,number="",name="",day=0,
              before="",target="",after="",status="已完成",reason=""):
    db.execute("""INSERT INTO ot_operations
        (job,month,stamp,actor,kind,source,number,name,day,prior,target,actual,status,reason,finished)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (job or secrets.token_hex(16),month,now,actor,kind,source,str(number or ""),name,day,
         log_value(before),log_value(target),log_value(after),status,reason,None if status=="處理中" else now))


def hour_spans(hours):
    ranges=[]
    for h in hours:
        if ranges and ranges[-1][1]==h:
            ranges[-1][1]+=1
        else:
            ranges.append([h,h+1])
    return "、".join(f"{a%24:02}–{b%24:02}" for a,b in ranges) or "休0"


_OPERATION_DIGITS=str.maketrans("０１２３４５６７８９","0123456789")


def _operation_number(value):
    match=re.fullmatch(r"([0-9]+)\s*番?",value.strip().translate(_OPERATION_DIGITS))
    return match[1].lstrip("0") if match else None


def operation_rows(db,month,filters):
    sql="SELECT * FROM ot_operations WHERE month=?"
    params=[month]
    for key in ("actor","kind","status","day"):
        if filters.get(key):
            sql+=f" AND {key}=?"
            params.append(filters[key])
    person=filters.get("person","")
    number=None
    if person!="":
        if not isinstance(person,str) or not person.strip():
            return []
        number=_operation_number(person)
        if number=="":
            return []
        if number is None:
            sql+=" AND instr(name,?)"
            params.append(person.strip())
    def stamp(t):
        return datetime.fromtimestamp(t,timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S") if t else ""
    return [dict(batch=hashlib.sha256(r["job"].encode()).hexdigest()[:16],
                 at=stamp(r["stamp"]),finished=stamp(r["finished"]),actor=r["actor"],kind=r["kind"],
                 source=r["source"],number=str(r["number"] or ""),name=r["name"],day=r["day"] or "",
                 before=r["prior"],target=r["target"],after=r["actual"],status=r["status"],reason=r["reason"])
            for r in db.execute(sql+" ORDER BY id DESC",params)
            if number is None or _operation_number(r["number"] or "")==number]


def duty_cell(p,day):
    value={"勤務":p["top"][day-1]}
    if p.get("lower"):
        value["差勤"]=p["lower"][day-1]
    if "details" in p:
        value["明細"]=sorted(p["details"].get(str(day),p["details"].get(day,[])),key=str)
    return value


def _observed_fields(person,day):
    """Omitted or unread fields are unknown. An explicitly read empty cell is a value."""
    fields={}
    for key,label in (("top","勤務"),("lower","差勤")):
        cells=person.get(key) or ()
        if day<=len(cells) and isinstance(cells[day-1],str):
            fields[label]=cells[day-1]
    details=person.get("details")
    if isinstance(details,dict) and not any(w.startswith(("個人明細未完整讀取","個人連結重複","此帳號未顯示個人明細連結"))
                                            for w in person.get("warnings",())):
        rows=details.get(str(day),details.get(day))
        if isinstance(rows,list) and rows:
            fields["明細"]=sorted(rows,key=str)
        elif fields.get("勤務")==fields.get("差勤")=="":
            fields["明細"]=[]
    return fields


def _matches_confirmed_detail(fields,hours):
    rows=fields["明細"]
    if (len(rows)!=1 or not isinstance(rows[0],list) or len(rows[0])<3 or
            not isinstance(rows[0][0],str) or any(str(v).strip() for v in rows[0][3:])):
        return None
    top=fields.get("勤務","")
    if hours:
        slots=rest_signature({"top":[top],"details":{"1":rows}},1)
        return slots==hours if isinstance(slots,list) else None
    label=rows[0][0].replace("（","(").replace("）",")")
    labels={"○":("輪休",),"⊙":("月輪休","月休"),"△":("請假","請休","休假","請假(休假)","請假(請休)"),
            "連△":("連休(請休)","連休(休假)","連休(請假)","連請"),"連○":("連休","連休(輪休)","連續輪休")}
    return True if label in labels.get(top,()) and rows[0][1:3]==["08–20","8"] else None


def observe_duty(db,month,people,now,job,*,owned=(),scope=None,previous=()):
    """Retain each field and when its last distinct value was first observed."""
    last={(name,d):raw for name,d,raw in db.execute(
        "SELECT name,day,record FROM ot_observed WHERE month=?",(month,))}
    prior={p["name"]:p for p in previous}
    changed=[]
    names=[p["name"] for p in people]
    for p in people:
        name=p["name"]
        if not name or names.count(name)!=1:
            continue
        for d in range(1,len(p["top"])+1):
            key=name,d
            if scope is not None and key not in scope:
                continue
            new=_observed_fields(p,d)
            if not new:
                continue
            raw=last.get(key)
            saved=json.loads(raw) if raw else {}
            if name in prior and any(field not in saved for field in ("勤務","差勤","明細")):
                for field,value in _observed_fields(prior[name],d).items():
                    saved.setdefault(field,value)
            times=saved.setdefault("_observed",{})
            diff=[field for field in new if field in saved and saved[field]!=new[field]]
            # A verified first-row write may precede its detail query. Suppress only a matching
            # detail once, never a lower-row change or an unrelated later edit on that date.
            if key in owned:
                saved.pop("_confirmed",None)
                if isinstance(owned,dict) and "明細" not in new:
                    saved["_confirmed"]=owned[key]
                diff=[field for field in diff if field=="差勤"]
            elif "勤務" in diff:
                saved.pop("_confirmed",None)
            elif "明細" in new and "_confirmed" in saved:
                hours=saved.pop("_confirmed")
                matches=_matches_confirmed_detail(new,hours)
                if matches and "明細" in diff:
                    diff.remove("明細")
                elif matches is False and "明細" not in diff:
                    operation(db,month,now,"未知","回查不符待核","系統已確認時段與勤務明細",job=job,
                              number=p.get("number"),name=name,day=d,before=hour_spans(hours),
                              after={"明細":new["明細"]},status="待確認",
                              reason="後續明細與已確認時段不同，無法判定實際操作人與時間")
            if diff:
                dates=[]
                for field in diff:
                    when=times.get(field)
                    stamp=datetime.fromtimestamp(when,timezone(timedelta(hours=8))).strftime("%m/%d %H:%M:%S") if when else "未知"
                    dates.append(field+" "+stamp)
                operation(db,month,now,"未知","外部異動待核","勤務系統兩次讀取",job=job,
                          number=p.get("number"),name=name,day=d,before={k:saved[k] for k in diff},
                          after={k:new[k] for k in diff},status="待確認",
                          reason="前值首次觀測時間（台灣）"+"、".join(dates)+"。無法判定實際操作人與時間")
            for field,value in new.items():
                if field not in times or saved.get(field)!=value:
                    times[field]=now
                    saved[field]=value
            encoded=log_value(saved)
            if encoded!=raw:
                changed.append((month,name,d,encoded))
    db.executemany("INSERT OR REPLACE INTO ot_observed VALUES(?,?,?,?)",changed)
