"""Validate overtime records, staff identities, duty dates and reported attendance."""

from datetime import datetime, timedelta, timezone
import calendar
import hashlib
import json
import re
import time

from flask import abort


def current_duty_month(month, now):
    return month == fire_month(now)


def fire_month(now):
    duty = datetime.fromtimestamp(now,timezone(timedelta(hours=8))) - timedelta(hours=8)
    return f"{duty.year-1911:03}-{duty.month:02}"


def settle_rest(person):
    """Project closed, unpaid slots for display only. Keep the raw sheet for Worker checks."""
    waiting = set()
    for row in person.get("rest_changes",[]):
        if row[2]=="missed" and not row[5]:
            waiting.add(row[0])
            row[2] = "away"
    if waiting:
        person["rest_sheet"] = [r for r in person.get("rest_sheet",[]) if r[0] not in waiting or r[3]]


def over_budget(items, month=None, now=None):
    if month and current_duty_month(month,now if now is not None else time.time()):
        return None
    reductions = {}
    for item in items:
        if "floor" in item:
            no = item["no"]
            if item["old"]<=len(item["hours"]):
                continue
            reductions[no] = reductions.get(no,0)+item["old"]-len(item["hours"])
            if item["total"]-reductions[no]<item["floor"]:
                return no


def staff_key(person):
    """Use the name as a second check. Only unconverted records have a legacy key."""
    if "personId" in person:
        return (person["name"],person["personId"]) if person["personId"] else None
    return (person["name"],str(person["number"])) if person["number"] else None


def identity_warnings(person):
    warnings = list(person.get("warnings",[]))
    if person.get("role")=="分隊長":
        return [w for w in warnings if w not in ("固定身分待核，已略過本人補查","固定身分待核，未連結跨月資料")]
    if person.get("personId")=="":
        warnings.append("固定身分待核，未連結跨月資料")
    return warnings


def check_person(result, data):
    i = data.get("index")
    if not result or type(i)!=int or not 0<=i<len(result["people"]):
        abort(400)
    p = result["people"][i]
    if "personId" in p and (not p["personId"] or data.get("personId")!=p["personId"]):
        abort(409)
    return i


def valid_ids(ids):
    return (all(isinstance(k,str) and (not k or re.fullmatch("[a-p]{32}",k)) for k in ids)
            and len(set(ids)-{""})==sum(bool(k) for k in ids))


def bind_legacy(db, result, ids):
    people,month = result["people"],result["month"]
    if not isinstance(ids,list) or len(ids)!=len(people) or not valid_ids(ids):
        abort(400)
    for p,token in zip(people,ids):
        if p.get("personId"):
            continue
        name,no = p["name"],str(p["number"])
        if sum(x["name"]==name for x in people)!=1:
            token = ""
        p["personId"] = token
        if token and no:
            db.execute("INSERT OR IGNORE INTO rest_reasons SELECT month,name,?,day,reason FROM rest_reasons "
                       "WHERE month=? AND name=? AND number=?",(token,month,name,no))
            db.execute("INSERT OR IGNORE INTO public_reasons SELECT month,name,?,day,reason FROM public_reasons "
                       "WHERE month=? AND name=? AND number=?",(token,month,name,no))
            db.execute("INSERT OR IGNORE INTO travel_review SELECT month,?,name,day,digest FROM travel_review "
                       "WHERE month=? AND name=? AND number=?",(token,month,name,no))


def bind_current(db, data, now):
    # Only bootstrap the active month. Never guess identities in retired rosters.
    date = datetime.fromtimestamp(now,timezone(timedelta(hours=8))) - timedelta(hours=8)
    month = f"{date.year-1911:03}-{date.month:02}"
    row = db.execute("SELECT * FROM months WHERE month=? AND state='done'",(month,)).fetchone()
    result = safe_result(row)
    if not result or all("personId" in p for p in result["people"]):
        return
    reply = data.get("binding")
    if not reply:
        return dict(job=row["job"], names=[p["name"] for p in result["people"]])
    if reply.get("job")!=row["job"]:
        return
    bind_legacy(db,result,reply.get("ids"))
    if not valid_result(result,month):
        abort(409)
    db.execute("UPDATE months SET result=? WHERE month=? AND job=?",
               (json.dumps(result,ensure_ascii=False),month,row["job"]))


def valid_changes(rows,days):
    return isinstance(rows,list) and len(rows)<=2*days*24 and all(
        isinstance(r,list) and len(r)==6 and type(r[0])==int and 1<=r[0]<=days
        and isinstance(r[1],list) and 1<=len(r[1])<=24
        and all(type(h)==int and 8<=h<32 for h in r[1])
        and r[1]==list(range(r[1][0],r[1][-1]+1))
        and r[2] in ("missed","paid","away","return")
        and isinstance(r[3],str) and 0<len(r[3])<=40 and r[3].isprintable()
        and all(isinstance(v,str) and re.fullmatch(r"\d{4}-\d\d-\d\d",v)
                for v in (r[4:5] if r[2]=="missed" and r[5]=="" else r[4:])) for r in rows)


def stop_settings(db,month,people):
    """Bind a local choice to one person's exact request, never to a roster number."""
    saved = {ref:(text,revision) for ref,text,revision in db.execute(
        "SELECT ref,text,revision FROM monthly_annotations WHERE month=?",(month,))}
    for person in people:
        if not person.get("personId") or person.get("role")=="分隊長":
            continue
        for d,lower in enumerate(person["lower"],1):
            total = sum(map(int,re.findall(r"停(\d+)",lower)))
            if not total:
                continue
            key = str(d)
            upper = person["top"][d-1]
            detail = [r[:3] for r in person["details"].get(key,[]) if r and r[0]=="停休"]
            identity = json.dumps(["stop",month,staff_key(person),d,upper,lower,detail])
            ref = hashlib.sha256(identity.encode()).hexdigest()
            use,revision = saved.get(ref,("",0))
            stats = (person.get("stats") or {}).get(key,[])
            approvals = (person.get("approvals") or {}).get(key,[])
            valid = (sum(map(int,re.findall(r"停(\d+)",upper)))==total and
                     (not detail or (all(len(r)==3 and str(r[2]).isdecimal() and int(r[2])>0 for r in detail)
                                     and sum(int(r[2]) for r in detail)==total)))
            if len(detail)>1 and valid:
                slots=[stop_slots(r[1],int(r[2])) for r in detail]
                if not all(slots) or len({h for piece in slots for h in piece})!=total:
                    continue
                matched_stats=matched_stop_uses(stats,[int(r[2]) for r in detail])
                for index,entry in enumerate(detail):
                    case_ref=hashlib.sha256(json.dumps([identity,index,entry]).encode()).hexdigest()
                    case_use,rev=saved.get(case_ref,("",0))
                    if approvals or stop_paid(stats,total) is not None or index in matched_stats:
                        continue  # Official data supersedes the previous choice, preserving its audit trail.
                    if stats and not matched_stats:
                        continue
                    yield person,key,dict(ref=case_ref,revision=rev,hours=int(entry[2]),use=case_use,span=entry[1],
                                          index=index,conflict=False,fallback=True)
                continue
            if stats or approvals or not valid:
                continue
            yield person,key,dict(ref=ref,revision=revision,hours=total,use=use,conflict=False,
                                  fallback=True)


def safe_result(row):
    if row:
        try:
            result = json.loads(row["result"])
            if valid_result(result, row["month"]):
                result["people"].sort(key=lambda p: (
                    int(p["number"]) if str(p["number"]).isdigit() and int(p["number"]) > 0 else 99999,
                    p["name"]))
                return result
        except (ValueError, TypeError):
            pass
    return None


def valid_notices(items, days):
    if not isinstance(items,dict):
        return False
    for day,refs in items.items():
        if (str(day) not in {str(i) for i in range(1,days+1)}
                or not isinstance(refs,list) or not 1<=len(refs)<=24):
            return False
        for ref in refs:
            if not isinstance(ref,dict):
                return False
            if set(ref)=={"state"} and ref["state"] in ("查無通報","通報讀取不完整"):
                continue
            if (set(ref)!={"state","source","month","tab","row","title","hours","excerpt"}
                    or ref["state"] not in ("符合","工時待確認","通報衝突","工時不符","路程待確認","通報讀取不完整")
                    or not isinstance(ref["source"],str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}",ref["source"])
                    or not isinstance(ref["month"],str) or not re.fullmatch(r"\d{3}-(?:0[1-9]|1[012])",ref["month"])
                    or type(ref["tab"]) is not int or not 1<=ref["tab"]<=31
                    or type(ref["row"]) is not int or not 3<=ref["row"]<=250
                    or not isinstance(ref["title"],str) or not 1<=len(ref["title"])<=160
                    or not isinstance(ref["excerpt"],str) or len(ref["excerpt"])>480
                    or not isinstance(ref["hours"],list) or len(ref["hours"])>12
                    or not all(isinstance(s,str) and re.fullmatch(r"\d\d-\d\d",s) for s in ref["hours"])):
                return False
    return True


def valid_attendance_dates(stamps,days):
    if not isinstance(stamps,dict) or len(stamps)>3*days:
        return False
    for key,value in stamps.items():
        match = re.fullmatch(r"(?:approvals|hourly_leave|public_leave):([1-9]\d?)",key)
        if not match or int(match[1])>days or not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d\d-\d\d",value):
            return False
        try:
            datetime.fromisoformat(value)
        except ValueError:
            return False
    return True


def valid_result(result, month):
    if not isinstance(result,dict) or set(result)-{"redDays"} != {"month","people","rule","queried"} or result["month"] != month:
        return False
    people = result["people"]
    if not isinstance(people,list) or not 1 <= len(people) <= 100:
        return False
    if re.search(r"[a-z][1289]\d{8}|tyfd\d+", json.dumps(result, ensure_ascii=False), re.I):
        return False
    if not all(isinstance(p,dict) for p in people) or not valid_ids([p.get("personId","") for p in people]):
        return False
    allowed = {"name","role","number","top","lower","plan","details","stats","approvals","moves","active",
               "warnings","workdays","rest_total","pending","summary","reports","gaps","capacity","notes"}
    days = calendar.monthrange(int(month[:3])+1911, int(month[-2:]))[1]
    day_keys = {str(i) for i in range(1,days+1)}
    red = result.get("redDays",[])
    if not isinstance(red,list) or any(type(d)!=int or not 1<=d<=days for d in red) or red!=sorted(set(red)):
        return False
    return all(isinstance(p,dict) and (set(p) - {"historyCodes","attendance_checked","personId","hourly_leave","duty_slots","rest_changes","rest_sheet","public_leave","notices","duty_hours","overtime_hours","basic_hours"} | {"active"}) == allowed and isinstance(p["name"],str)
               and re.fullmatch(r"[\u3400-\u9fff\U00020000-\U000323afA-Za-z·・]{1,30}", p["name"])
               and re.search(r"[\u3400-\u9fff\U00020000-\U000323af]", p["name"])
               and all(p.get(k) is None or (type(p[k]) in (int,float) and -999<=p[k]<=999)
                       for k in ("duty_hours","overtime_hours"))
               and (p.get("basic_hours") is None or (type(p["basic_hours"]) is int and 0<=p["basic_hours"]<=744))
               and isinstance(p.get("historyCodes",{}),dict)
               and all(d in day_keys and code in ("","○","⊙","△","補","公","消","喪","病","❤")
                       for d,code in p.get("historyCodes",{}).items())
               and valid_notices(p.get("notices",{}),days)
               and isinstance(p.get("duty_slots",{}),dict)
               and all(str(d).isdigit() and 1<=int(d)<=days and isinstance(slots,list)
                       and all(type(h)==int and 8<=h<32 for h in slots)
                       for d,slots in p.get("duty_slots",{}).items())
               and valid_attendance_dates(p.get("attendance_checked",{}),days)
               and valid_changes(p.get("rest_changes",[]),days)
               and isinstance(p.get("rest_sheet",[]),list)
               and all(isinstance(r,list) and len(r)==4 and all(type(r[i])==int for i in (0,1,3))
                       and 1<=r[0]<=days and 1<=r[1]<=24 and isinstance(r[2],str) and len(r[2])<=40
                       and (not r[3] or r[0]<r[3]<=days) for r in p.get("rest_sheet",[]))
               and all(isinstance(p.get(key,{}),dict)
               and all(str(day) in {str(i) for i in range(1,days+1)} and isinstance(periods,list)
                       and 1 <= len(periods) <= 24 and all(isinstance(t,str) and re.fullmatch(
                           r"(?:翌日 )?(?:[01]\d|2[0-3])(?::[0-5]\d)?-(?:翌日 )?(?:[01]\d|2[0-4])(?::[0-5]\d)?",t)
                           for t in periods) for day,periods in p.get(key,{}).items()) for key in ("hourly_leave","public_leave"))
               and all(isinstance(p[field],list) and len(p[field])==n
                       for field,n in [("top",days),("lower",days),("reports",3)]) for p in people)


STOP_GROUPS = ("救護", "火警", "救災", "教育訓練", "宣導", "會議", "勤務支援", "公務", "其他")


def stop_category(reason):
    if not reason:
        return "事由待補"
    for pattern, label in (
        ("訓練|講習|常訓|演練|授課|受訓", "教育訓練"), ("會議|開會", "會議"),
        ("宣導", "宣導"), ("火警|火災", "火警"), ("救護|急救", "救護"),
        ("救災|救助|搶救", "救災"), ("支援", "勤務支援"), ("公務|公差", "公務")
    ):
        if re.search(pattern, reason):
            return label
    return "其他"


def stop_slots(span, hours):
    match = re.fullmatch(r"(\d{1,2})(?::00)?[-–～~](\d{1,2})(?::00)?", re.sub(r"\s|翌日", "", span))
    if match:
        start, end = map(int, match.groups())
        if start < 24 and end <= 24 and 0 < hours <= 24 and (start+hours)%24 == end%24:
            return [(start+i)%24 for i in range(hours)]
    return []


def stop_paid(stats, total):
    if (len(stats)==1 and len(stats[0])==2 and type(stats[0][0])==int and stats[0][0]==total
            and type(stats[0][1])==int and 0<=stats[0][1]<=total):
        return stats[0][1]
    return None


def stop_balance(p, limits):
    """Reconcile the whole duty month before attributing any missing stop hours."""
    basic, duty, overtime = (p.get(k) for k in ("basic_hours","duty_hours","overtime_hours"))
    if (type(basic)!=int or type(duty) not in (float,int)
            or type(overtime) not in (float,int) or not 0<=basic<=744 or not 0<=duty<=744
            or any("停休審核狀態待核" in w for w in p.get("warnings",[]))):
        return None
    day_keys = {str(day) for day in range(1,len(p["top"])+1)}
    if len(p["lower"])!=len(day_keys) or any(
            not isinstance(p[k],dict) or p[k].keys()-day_keys for k in ("stats","approvals","details")):
        return None
    # Match reconcileHours in overtime_sheet.js, including hourly and non-duty leave.
    credit = worked = rest = extra = deducted = stopped = known = 0
    missing = {}
    for day, (upper,lower) in enumerate(zip(p["top"],p["lower"]),1):
        text = re.sub(r"\s|\ufe0f","",upper).replace("請","△")
        tokens = re.findall(r"連[○補△❤喪病公]|[休停□●公補△][0-9]+|[○⊙消△補❤喪病公]", text)
        if not text or "".join(tokens)!=text:
            return None
        worked += any(t.startswith("休") for t in tokens)
        total = 0
        for t in tokens:
            if t in ("公","連公"):
                extra += 8
            elif t=="補":
                credit += limits.get("compCredit",12)
            elif t in ("△","❤","喪","病"):
                credit += limits.get("dailyCredit",8)
            elif t.startswith("連") and t!="連○":
                credit += limits.get("officeCredit",8)
            elif t[1:].isdigit():
                if len(t)>3 or (t!="休0" and not 1<=int(t[1:])<=24):
                    return None
                h = int(t[1:])
                if t[0]=="停":
                    total += h
                elif t[0]=="休":
                    rest += h
                elif t[0]=="□":
                    extra += h
                elif t[0] in "●補△":
                    deducted += h
        key = str(day)
        stats, approvals = p["stats"].get(key,[]), p["approvals"].get(key,[])
        entries = [r for r in p["details"].get(key,[]) if r and r[0]=="停休"]
        if not (total or "停" in lower or stats or approvals or entries):
            continue
        amounts = re.findall(r"停([0-9]{1,2})(?!\d)",lower)
        if (not 1<=total<=24 or len(amounts)!=lower.count("停") or any(int(h)==0 for h in amounts)
                or total!=sum(map(int,amounts))):
            return None
        stopped += total
        slots = set()
        for row in entries:
            if len(row)<3 or not re.fullmatch(r"[0-9]{1,2}",str(row[2])):
                return None
            span = stop_slots(row[1],int(row[2]))
            if not span or slots.intersection(span):
                return None
            slots.update(span)
        # Older monthly snapshots have no detail rows at all. The two daily totals
        # must still agree. Never ignore a missing or partial day in a detailed month.
        if p["details"] and len(slots)!=total:
            return None
        choice = p.get("stopChoices",{}).get(key,{})
        if choice.get("conflict"):
            return None
        paid = stop_paid(stats,total)
        partial = {}
        if stats and paid is None:
            partial = matched_stop_uses(stats,[int(e[2]) for e in entries])
            if not partial:
                return None
            if approvals:
                used = set()
                for row in approvals:
                    if len(row)<3 or row[1] not in ("補休","超勤加班費"):
                        return None
                    matches = [i for i,e in enumerate(entries) if int(e[2])==row[0]
                               and stop_slots(e[1],row[0])==stop_slots(row[2],row[0])]
                    if len(matches)!=1 or matches[0] in used or partial.get(matches[0],row[1])!=row[1]:
                        return None
                    used.add(matches[0])
                    partial[matches[0]] = row[1]
        if approvals and not partial:
            if (any(len(a)<2 or type(a[0])!=int or a[0]<=0 or a[1] not in ("補休","超勤加班費")
                    for a in approvals) or sum(a[0] for a in approvals)!=total):
                return None
            approved = sum(a[0] for a in approvals if a[1]=="超勤加班費")
            if paid is not None and paid!=approved:
                return None
            paid = approved
        if paid is not None:
            if not approvals and paid not in (0,total):
                if len(entries)<2 or not unique_uses([int(e[2]) for e in entries],total-paid):
                    return None
            known += total-paid
        elif choice.get("fallback") and choice.get("use"):
            known += total if choice["use"]=="補休" else 0
        else:
            cases=p.get("stopCases",{}).get(key,[])
            if any(c.get("conflict") for c in cases):
                return None
            known_cases={c["index"]:c["use"] for c in cases if c["fallback"] and c["use"]}
            known_cases.update(partial)
            if not entries:
                missing[key]=total
            for index,entry in enumerate(entries):
                h=int(entry[2])
                if index not in known_cases:
                    missing[key,index]=h
                elif known_cases[index]=="補休":
                    known+=h
    if (not stopped or worked!=p.get("workdays") or p.get("rest_total") not in (None,rest)
            or worked*24-rest-deducted+extra+stopped!=duty):
        return None
    comp = duty+credit+deducted-basic-overtime
    remaining = comp-known
    if not 0<=remaining<=sum(missing.values()) or int(comp)!=comp:
        return None
    return int(comp),stopped,int(remaining),missing


def unique_subset(hours, target):
    """Subset sums with a single witness. Equal-hour cases remain distinct."""
    ways={0:0}
    for i,h in enumerate(hours):
        if h<=0:
            return None
        for amount,mask in sorted(ways.items(),reverse=True):
            step=amount+h
            if step<=target:
                ways[step]=None if step in ways or mask is None else mask | (1<<i)
    return ways.get(target)


def unique_uses(hours, target):
    mask=unique_subset(hours,target)
    if mask is not None:
        return ["補休" if mask & (1<<i) else "超勤加班費" for i in range(len(hours))]


def matched_stop_uses(stats,hours):
    """Match separate rows by duration or a partial daily subtotal by unique subset."""
    if not stats or len(hours)<2 or len(stats)>len(hours):
        return {}
    if len(stats)>1:
        # The statistics have no time of day. Equal lengths are interchangeable
        # only if every event of that length is covered with the same purpose.
        by_hours={}
        for row in stats:
            if len(row)!=2:
                return {}
            h,paid=row
            if type(h)!=int or h<=0 or type(paid)!=int or paid not in (0,h):
                return {}
            by_hours.setdefault(h,[]).append(paid)
        matched={}
        for h,amounts in by_hours.items():
            if hours.count(h)!=len(amounts) or len(set(amounts))!=1:
                return {}
            use="超勤加班費" if amounts[0] else "補休"
            matched.update((i,use) for i,n in enumerate(hours) if n==h)
        return matched
    if len(stats[0])!=2:
        return {}
    total,paid=stats[0]
    if type(total)!=int or not 0<total<sum(hours) or stop_paid(stats,total) is None:
        return {}
    covered=unique_subset(hours,total)
    if covered is None:
        return {}
    indices=[i for i in range(len(hours)) if covered & (1<<i)]
    uses=unique_uses([hours[i] for i in indices],total-paid)
    return dict(zip(indices,uses)) if uses else {}


def estimate_stops(p, limits, *, pending=None):
    balance = stop_balance(p,limits)
    if not balance:
        return None
    comp,stopped,remaining,missing = balance
    # Historical queries flagged every missing detail. A reconciled, single-purpose
    # official statistic settles only the use. Keep missing time and reason warnings.
    if pending is not None and not p["details"]:
        for day,rows in p["stats"].items():
            if (rows and not p["approvals"].get(day)
                    and stop_paid(rows,rows[0][0]) in (0,rows[0][0])):
                pending.discard(int(day))
    if not missing:
        return None
    days,cases={},{}
    uses=unique_uses(list(missing.values()),remaining)
    # Historical totals without individual evidence are indivisible only at the endpoints.
    if uses and (remaining in (0,sum(missing.values())) or all(isinstance(k,tuple) for k in missing)):
        for k,use in zip(missing,uses):
            if isinstance(k,str):
                days[k]=use
                continue
            day,index=k
            size=sum(r[0]=="停休" for r in p["details"][day])
            if size==1:
                days[day]=use
            else:
                cases.setdefault(day,[""]*size)[index]=use
    result=dict(comp=comp,paid=stopped-comp,days=days)
    if cases:
        result["cases"]=cases
    return result


def project_stops(db, month, people, limits):
    """Use current rules and manual choices without storing deductions as official evidence."""
    # A refreshed snapshot supersedes the entire previous projection.
    derived = {"stopEstimate","caseUses","stopChoices","stopCases","stopSources"}
    copies = [{k:v for k,v in p.items() if k not in derived} for p in people]
    for person,key,choice in stop_settings(db,month,copies):
        if "index" in choice:
            person.setdefault("stopCases",{}).setdefault(key,[]).append(choice)
        else:
            person.setdefault("stopChoices",{})[key] = choice
    for person in copies:
        pending = set(person["pending"])
        for key,choice in person.get("stopChoices",{}).items():
            if choice["use"]:
                if choice["conflict"]:
                    pending.add(int(key))
                elif choice["fallback"]:
                    pending.discard(int(key))
        estimate = estimate_stops(person,limits,pending=pending)
        if estimate:
            person["stopEstimate"] = estimate
            pending.difference_update(map(int,estimate["days"]))
        # Publish the same per-event evidence used by the statistics report.
        person["pending"] = sorted(pending)
        for day,(upper,lower) in enumerate(zip(person["top"],person["lower"]),1):
            key = str(day)
            if not all(isinstance(person.get(k),dict) for k in ("stats","approvals","details")):
                continue
            if ("停" not in upper+lower and not person["stats"].get(key) and not person["approvals"].get(key)
                    and not any(r and r[0]=="停休" for r in person["details"].get(key,[]))):
                continue
            rows = list(stop_entries(person,day,None))
            if not rows:
                continue
            evidence = [dict(use=r["use"],source=r["purposeSource"],span=r["span"],hours=r["raw"])
                        for r in rows]
            person.setdefault("stopSources",{})[key] = evidence
            uses = [r["use"] if r["use"]!="用途待核" else "" for r in rows]
            if len(rows)>1 and any(uses) and not any(r["source"]=="資料不符" for r in evidence):
                person.setdefault("caseUses",{})[key] = uses
            if not all(uses):
                pending.add(day)
            elif any(r[0]=="停休" for r in person["details"].get(key,[])):
                pending.discard(day)
        person["pending"] = sorted(pending)
    return copies


def stop_entries(p, day, plan):
    """Duty details establish events. Other sources only reconcile hours and purpose."""
    k = str(day)
    top, lower = (sum(map(int,re.findall(r"停(\d+)", p[a][day-1]))) for a in ("top","lower"))
    details = [tuple(r[:4]) for r in p["details"].get(k,[]) if r[0]=="停休"]
    stats = p["stats"].get(k,[])
    approvals = p["approvals"].get(k,[])
    if not (details or top or lower or stats or approvals):
        return
    flags = []
    unique = list(dict.fromkeys(details))
    if len(unique)!=len(details):
        flags.append("疑似重複")
    parsed = [(str(r[1]),int(r[2]) if str(r[2]).isdigit() else 0,str(r[3] or "").strip()) for r in unique]
    # A historical cell is one daily total, not proof of the number of filings.
    if not parsed:
        parsed = [("",top or lower,"")]
        flags.append("缺勤務明細")
    total = sum(r[1] for r in parsed)
    invalid = total!=top or total>24 or not total or any(not h for _,h,_ in parsed)
    if invalid or lower!=top:
        flags.append("停休時數不符")
    seen = set()
    for span,h,_ in parsed:
        slots = stop_slots(span,h)
        if seen.intersection(slots):
            invalid = True
            flags.append("時段重疊疑似重複")
        seen.update(slots)
    choice = p.get("stopChoices",{}).get(k,{})
    manual = {r["index"]:r["use"] for r in p.get("stopCases",{}).get(k,[]) if r["fallback"] and r["use"]}
    hours = [h for _,h,_ in parsed]
    reported = stop_paid(stats,total)
    matched = matched_stop_uses(stats,hours)
    split = reported not in (None,0,total)
    if reported is not None:
        uses = unique_uses(hours,total-reported)
        if uses:
            matched = dict(enumerate(uses))
    if stats and reported is None and not matched:
        flags.append("統計時數不符")
    approved = {}
    for row in approvals:
        if len(row)<2:
            flags.append("核准單與勤務不符")
            break
        slots = stop_slots(row[2],row[0]) if len(row)>2 else []
        hits = [i for i,(span,h,_) in enumerate(parsed) if h==row[0] and
                ((slots and stop_slots(span,h)==slots) or (len(parsed)==1 and not span))]
        if len(hits)!=1 or hits[0] in approved or row[1] not in ("補休","超勤加班費"):
            flags.append("核准單與勤務不符")
            break
        approved[hits[0]] = row[1]
    if approvals and reported is not None and not matched and len(approved)==len(parsed):
        if sum(hours[i] for i,u in approved.items() if u=="超勤加班費")!=reported:
            flags.append("核准單與統計不符")
    estimate = p.get("stopEstimate",{})
    estimates = estimate.get("cases",{}).get(k,[])
    for index,(span,h,reason) in enumerate(parsed):
        warn = flags.copy()
        slots = stop_slots(span,h)
        official = matched.get(index)
        personal = approved.get(index)
        conflict = bool(invalid or lower!=top or "核准單與勤務不符" in flags or "核准單與統計不符" in flags)
        if official and personal and official!=personal:
            conflict = True
            warn.append(f"核准單與統計不符（統計為{official}，核准單為{personal}）")
        purpose,label = "用途待核","勤務基準表"
        if conflict:
            label = "資料不符"
        elif (any("停休審核狀態待核" in w for w in p.get("warnings",[]))
              or (day in p.get("pending",[]) and not details
                  and not choice.get("fallback"))):
            pass
        elif official:
            purpose = official
            label = "統計拆分推算" if split or (len(stats)==1 and len(matched)>1 and reported is None) else "停休統計表"
        elif personal:
            purpose,label = personal,"個人差勤查核"
        elif index in manual or (choice.get("fallback") and choice.get("use")):
            purpose,label = manual.get(index) or choice["use"],"手動指定"
        elif (index<len(estimates) and estimates[index]) or k in estimate.get("days",{}):
            purpose = estimates[index] if index<len(estimates) else estimate["days"][k]
            label = "工時推算"
        if purpose=="用途待核":
            warn.append(purpose)
        if not reason:
            warn.append("事由待補")
        if not slots:
            warn.append("時段待核")
        elif isinstance(plan,list) and not set(slots)<=set(v%24 for v in plan):
            warn.append("與原排休息時段不符")
        elif not re.search("[○⊙]",p["top"][day-1]) and not isinstance(plan,list):
            warn.append("原排時段待核")
        source = "勤務明細" if details else "基準表日計"
        if label=="停休統計表" and len(parsed)>1:
            source += "（用途依停休統計）"
        elif label in ("工時推算","統計拆分推算"):
            source += f"（用途依{label}）"
        yield dict(span=span,raw=h,hours=0 if invalid else h,reason=reason,use=purpose,
                   slots=slots,warning="、".join(dict.fromkeys(warn)),source=source,purposeSource=label)


def stop_report(months, overrides):
    from collections import Counter
    def bucket():
        return dict(hours=0,count=0,days=0,paid=0,comp=0,pending=0,rescue=0,reasons=Counter())
    report = dict(bucket(),rows=[],daily=[],heat=[0]*24,unplaced=0,teams={},months=[])
    def eligible(role):
        return not re.search("替代役|實習",str(role))

    def include(p, roster):
        roles = [role for n,name,role in roster if str(n)==str(p["number"]).lstrip("0") and name==p["name"]]
        return eligible(roles[0] if len(roles)==1 else p.get("role"))

    people, identities = {}, {}
    for data, roster, _, _ in months:
        for p in data["people"]:
            if include(p,roster) and p.get("personId"):
                key = (p["name"],str(p["number"] or "").lstrip("0"))
                identities.setdefault(key,set()).add(p["personId"])
    for data, roster, red, plans in months:
        month = data["month"]
        stamp = datetime.fromisoformat(data["queried"])
        date = (stamp-timedelta(hours=8) if len(data["queried"])>10 else stamp).date().isoformat()
        prefix = str(int(month[:3])+1911)+"-"+month[-2:]
        end = len(data["people"][0]["top"])
        limit = min(end,int(date[-2:])) if date[:7]==prefix else end if date[:7]>prefix else 0
        monthly = dict(bucket(),month=month,through=limit,end=end,queried=data["queried"])
        observed = {(str(p["number"] or "").lstrip("0"),p["name"]) for p in data["people"]}
        included = [(n,name) for n,name,role in roster if eligible(role)]
        monthly["roster"] = len(included)
        monthly["missingNumbers"] = [n for n,name in included if (str(n),name) not in observed]
        report["months"].append(monthly)
        daily = [dict(date=f"{month}-{i:02}",hours=0,rescue=0,holiday=i in red if red else None)
                 for i in range(1,limit+1)]
        report["daily"].extend(daily)
        for p in data["people"]:
            if not include(p,roster):
                continue
            no,name = str(p["number"] or ""), p["name"]
            candidates = identities.get((name,no.lstrip("0")),set())
            known = next(iter(candidates)) if no and len(candidates)==1 else None
            ident = (name,p.get("personId") or known or (no,name))
            matches = [role for num,n,role in roster if str(num)==no.lstrip("0") and n==name]
            team = matches[0] if len(matches)==1 and matches[0] in ("幹部","A班","B班") else "待核"
            group = report["teams"].setdefault(team,bucket())
            person = people.setdefault(ident,dict(bucket(),id=len(people),name=name,teams=[]))
            person["number"] = no
            if team not in person["teams"]:
                person["teams"].append(team)
            for d,day in enumerate(daily,1):
                cell = p["top"][d-1]
                if re.search(r"休\s*\d",cell) and not re.search("[○⊙]",cell):
                    for obj in (person,group,report,monthly):
                        obj["days"]+=1
                plan = plans.get((no,name),{}).get(d)
                for e in stop_entries(p,d,plan):
                    reason = e["reason"]
                    key = hashlib.sha256(reason.encode()).hexdigest() if reason else ""
                    category = overrides.get(key,stop_category(reason))
                    h = e["hours"]
                    e.update(key=key,category=category,id=person["id"],name=name,number=no,
                             team=team,date=day["date"])
                    report["rows"].append(e)
                    if not h:
                        continue
                    use = {"補休":"comp","超勤加班費":"paid","用途待核":"pending"}[e["use"]]
                    for obj in (person,group,report,monthly):
                        obj["hours"]+=h
                        obj[use]+=h
                        obj["count"]+=1
                        obj["reasons"][category]+=h
                        if category=="救護":
                            obj["rescue"]+=h
                    day["hours"]+=h
                    if category=="救護":
                        day["rescue"]+=h
                    if e["slots"]:
                        for slot in e["slots"]:
                            report["heat"][slot]+=1
                    else:
                        report["unplaced"]+=h
    report["people"] = sorted(people.values(),key=lambda p:-p["hours"])
    report["active"] = sum(p["hours"]>0 for p in people.values())
    return report
