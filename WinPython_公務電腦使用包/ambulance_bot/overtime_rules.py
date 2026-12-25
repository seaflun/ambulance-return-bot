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
    date = datetime.fromtimestamp(now,timezone(timedelta(hours=8)))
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
            if not use and (stats or approvals or not valid):
                continue
            paid = total if use=="超勤加班費" else 0
            conflict = (not valid or bool(stats and stats!=[[total,paid]]) or
                        bool(approvals and (sum(a[0] for a in approvals)!=total or any(a[1]!=use for a in approvals))))
            yield person,key,dict(ref=ref,revision=revision,hours=total,use=use,conflict=conflict,
                                  fallback=not stats and not approvals and valid)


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
               and all(d in day_keys and code in ("","○","⊙","△","補","公","消","喪","❤")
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
        parsed = [("",top,"")]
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
    unknown = "用途待核"
    use = unknown
    conflict = bool(choice.get("conflict") or lower!=top or invalid)
    if stats and (len(stats)!=1 or stats[0][0]!=total or not 0<=stats[0][1]<=total):
        flags.append("統計時數不符")
        conflict = True
    if approvals:
        paid = sum(a[0] for a in approvals if a[1]=="超勤加班費")
        if sum(a[0] for a in approvals)!=total or (stats and stats[0][1]!=paid):
            flags.append("核准單與統計或勤務不符")
            conflict = True
        if len({a[1] for a in approvals})==1:
            use = approvals[0][1]
    elif stats and len(stats)==1 and stats[0][1] in (0,total):
        use = "超勤加班費" if stats[0][1] else "補休"
    elif choice.get("fallback"):
        use = choice.get("use")
    if day in p.get("pending",[]) and not choice.get("fallback") and (approvals or not details or p["role"]=="分隊長"):
        conflict = True
    for span,h,reason in parsed:
        warn = flags.copy()
        slots = stop_slots(span,h)
        purpose = use
        if approvals and purpose==unknown and slots:
            match = [a[1] for a in approvals if stop_slots(a[2],a[0])==slots]
            if len(match)==1:
                purpose = match[0]
        if conflict or purpose not in ("補休","超勤加班費"):
            purpose = unknown
            warn.append(unknown)
        if not reason:
            warn.append("事由待補")
        if not slots:
            warn.append("時段待核")
        elif isinstance(plan,list) and not set(slots)<=set(v%24 for v in plan):
            warn.append("與原排休息時段不符")
        elif not re.search("[○⊙]",p["top"][day-1]) and not isinstance(plan,list):
            warn.append("原排時段待核")
        yield dict(span=span,raw=h,hours=0 if invalid else h,reason=reason,use=purpose,
                   slots=slots,warning="、".join(dict.fromkeys(warn)),source="勤務明細" if details else "基準表日計")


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
        date = data["queried"][:10]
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
