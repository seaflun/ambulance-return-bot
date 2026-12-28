"""Reconcile duty, travel, signed hours and leave across fire-service days."""

from datetime import datetime, timedelta
import hashlib
import json
import re

from flask import abort

from .overtime_rules import staff_key


def notice_span(value):
    if not isinstance(value,str) or not re.fullmatch(r"\d\d-\d\d",value):
        return None
    start,end=map(int,value.split("-"))
    return (start,end) if 0<=start<end<=24 else None


def missed_rest(person, day):
    details = person.get("details") or {}
    if not isinstance(details, dict):
        return False
    rows = details.get(str(day), [])
    if not isinstance(rows, list) or any(not isinstance(r, list) or len(r)<3 for r in rows):
        return False
    gaps = person.get("gaps")
    shortage = isinstance(gaps,dict) and gaps.get(str(day),0)
    if shortage and re.fullmatch(r"休[23]",person["top"][day-1].strip()):
        return True
    rests = [r for r in rows if r[0]=="休息"]
    if not rests:
        return bool(re.fullmatch(r"\s*休\s*1\s*", str(person["top"][day-1]))
                    or re.search(r"休\s*0(?!\d)", str(person["top"][day-1])))
    total = 0
    for _, period, hours, *_ in rests:
        m = re.fullmatch(r"(\d{1,2})(?::00)?[–-](\d{1,2})(?::00)?", str(period))
        if not m or not re.fullmatch(r"[01](?:\.0+)?", str(hours).strip()):
            return False
        start, end = map(int, m.groups())
        duration = int(float(hours))
        if start>23 or end>24 or (start+duration)%24!=end%24:
            return False
        total += duration
    return total<=1


def day_reasons(db, month, result, edit=None, *, public=False):
    table = "public_reasons" if public else "rest_reasons"

    def eligible(person, day):
        if public:
            return 1<=day<=len(person["top"]) and person["top"][day-1].strip()=="連公"
        return missed_rest(person,day)

    people = result["people"] if result else []
    keys = [staff_key(p) for p in people]
    unique = {key:i for i,key in enumerate(keys) if key and keys.count(key)==1}
    reasons = {}
    for name, number, day, reason in db.execute(
            f"SELECT name,number,day,reason FROM {table} WHERE month=? AND reason!=''", (month,)):
        i = unique.get((name,number))
        if i is not None and eligible(people[i], day):
            reasons.setdefault(str(i), {})[str(day)] = reason
    if edit is None:
        return reasons
    i, day, reason = (edit.get(k) for k in ("index","day","reason"))
    if (type(i)!=int or not 0<=i<len(people) or keys[i] not in unique
            or type(day)!=int or not 1<=day<=len(people[i]["top"]) or not eligible(people[i],day)
            or not isinstance(reason,str) or len(reason)>(64 if public else 40) or (reason and not reason.isprintable())):
        abort(400)
    if reasons.get(str(i),{}).get(str(day),"") != edit.get("previous"):
        abort(409)
    if not public and any(move[0]==day for move in people[i]["moves"]):
        # Keep the existing transfer date and its reason in sync, including exports.
        if not reason.strip():
            abort(409)
        for move in people[i]["moves"]:
            if move[0]==day:
                move[3] = reason.strip()
        db.execute("UPDATE months SET result=? WHERE month=?", (json.dumps(result,ensure_ascii=False),month))
    db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?,?,?,?,?)",
               (month,*keys[i],day,reason.strip()))


def travel_duty_matches(upper,details,start,hours):
    if upper.startswith(("○","⊙")):
        if not re.fullmatch(r"[○⊙](?:停\d+)*",upper) or any(e[0] not in ("輪休","月輪休","停休") for e in details):
            return False
        return True
    if not re.fullmatch(r"(?:休\d+)+",upper) or not details:
        return False
    durations=[]
    occupied=set()
    matched=False
    for entry in details:
        if len(entry)<3 or entry[0]!="休息" or not str(entry[2]).isdigit():
            return False
        duration=int(entry[2])
        # Fire-day times before 08:00 belong to the following calendar date.
        clock=str(entry[1]).replace("–","-").replace(":00","").replace("翌日 ","")
        if not re.fullmatch(r"\d\d-\d\d",clock):
            return False
        a,b=map(int,clock.split("-"))
        if a>23 or b>24 or not 0<duration<=24 or (a+duration)%24!=b%24:
            return False
        offset=a if a>=8 else a+24
        slots=set(range(offset,offset+duration))
        if offset+duration>32 or occupied.intersection(slots):
            return False
        occupied.update(slots)
        durations.append(duration)
        # A longer rest ending at the fire-day boundary can include the entire trip.
        matched |= offset+duration==32 and 0<hours<=duration and (start+hours)%24==8
    return matched and sorted(durations)==sorted(map(int,re.findall(r"休(\d+)",upper)))


def travel_status(p, day, month):
    key = str(day)
    refs = p.get("notices",{}).get(key,[])
    if len(refs)!=1 or refs[0].get("state")!="路程待確認" or not refs[0].get("source"):
        return ""
    ref = refs[0]
    periods = p.get("public_leave",{}).get(key,[])
    if len(periods)!=1 or day>=len(p["top"]):
        return ""
    match = re.fullmatch(r"(翌日 )?([01]\d|2[0-3])-(?:翌日 )?08",periods[0])
    if not match:
        return ""
    start = int(match[2])
    hours = (8-start)%24
    if not hours or bool(match[1])!=(start<8) or re.sub(r"\s","",p["lower"][day-1])!="公"+str(hours):
        return ""
    upper = re.sub(r"\s","",p["top"][day-1])
    details = p["details"].get(key,[])
    if not travel_duty_matches(upper,details,start,hours):
        return "mismatch"
    following = p.get("notices",{}).get(str(day+1),[])
    if len(following)!=1 or any(ref.get(k)!=following[0].get(k) for k in ("source","tab","row","title")):
        return ""
    text = re.sub(r"\s","",ref.get("excerpt",""))
    explicit = (f"{month}月{day}日{start}時起" in text if start>=8 else
                f"每日上午{start}時至" in text)
    return "auto" if explicit and "公假" in text and following[0]["state"]=="符合" else "manual"


def adjacent_travel(p,previous,following):
    """Confirm only covered travel outside the course, keeping the course itself."""
    count=len(p["top"])
    def approved(person,d):
        if not person:
            return
        refs=person.get("notices",{}).get(str(d),[])
        if len(refs)==1 and approved_public_hours(refs) and not refs[0].get("linkedDay"):
            return refs[0]
    for key,periods in p.get("public_leave",{}).items():
        d=int(key)
        if not 1<=d<=count or len(periods)!=1 or p.get("travel",{}).get(key) in ("confirmed","auto","mismatch"):
            continue
        clock=re.sub(r"[:：]00|\s","",periods[0]).replace("–","-")
        span=notice_span(clock.replace("翌日",""))
        if not span:
            continue
        start,end=span
        upper,lower=("".join(p[field][d-1].split()) for field in ("top","lower"))
        details=p["details"].get(key,[])
        here=approved(p,d)
        if here:
            finish=max(notice_span(s)[1] for s in here["hours"])
            if (finish<end and notice_span(here.get("leave"))==span and lower=="公"+str(end-start)
                    and re.search("路程|往返|返程",here.get("excerpt","")+here.get("title",""))
                    and sorted(r[1].replace("–","-").replace(":00","") for r in details if "公假" in r[0])==sorted(here["hours"])):
                p.setdefault("returnTravel",{})[key]=f"{finish:02}-{end:02}"
            continue
        if lower!="公"+str(end-start) or p.get("training",{}).get(key):
            continue
        refs=p.get("notices",{}).get(key,[])
        if any(n.get("manual") or n.get("state") not in ("查無通報","尚未查閱","路程待確認") for n in refs):
            continue
        if end==8 and start<8 and clock.startswith("翌日"):
            ref=approved(following,1) if d==count else approved(p,d+1)
            if not ref or min(notice_span(s)[0] for s in ref["hours"])<8:
                continue
            permit=notice_span(ref.get("leave"))
            explicit=re.search(rf"(?:每日|上午|公假(?:時段)?)[自從]?0?{start}時(?:起|至)",ref.get("excerpt",""))
            if not (permit and permit[0]==start and permit[1]>=max(notice_span(s)[1] for s in ref["hours"])
                    or explicit and "公假" in ref["excerpt"]):
                continue
            valid=travel_duty_matches(upper,details,start,end-start)
            linked=1 if d==count else d+1
        elif start==8 and "翌日" not in clock:
            linked=d-1 if d>1 else len(previous["top"]) if previous else 0
            ref=approved(previous,linked) if d==1 else approved(p,linked)
            if not ref or not re.search(rf"(?:返程|回程|路程)[^。]{{0,18}}(?:次日|翌日|隔日)(?:上午)?0?8時至(?:上午)?0?{end}時",ref.get("excerpt","")):
                continue
            valid=travel_duty_matches(upper,details,start,end-start) if upper.startswith(("○","⊙")) else False
            if not valid:
                continue
        else:
            continue
        if any(n.get("source") and n["source"]!=ref["source"] for n in refs):
            continue
        p.setdefault("travel",{})[key]="auto" if valid else "mismatch"
        p.setdefault("notices",{})[key]=[dict(ref,hours=[],linkedDay=linked,state="符合" if valid else "路程待確認")]


def signed_hours(p,month,records):
    for day,refs in p.get("notices",{}).items():
        if len(refs)!=1 or refs[0]["state"]!="工時待確認":
            continue
        ref = refs[0]
        matches = [r for r in records if r["date"]==f"{month}-{int(day):02}"
                   and all(r[k]==ref[k] for k in ("source","month","tab","row","title"))]
        if len(matches)!=1:
            continue
        rec = matches[0]
        actual = sorted(e[1].replace("–","-").replace(":00","") for e in p["details"].get(day,[]) if "公假" in e[0])
        if not actual or not rec["hours"] or not re.fullmatch("[0-9a-f]{64}",rec["sha256"]):
            continue
        matches = actual==sorted(rec["hours"])
        if p.get("top") and p["top"][int(day)-1].strip()=="連公":
            hours = approved_public_hours([dict(ref,state="符合",hours=rec["hours"])])
            matches = bool(hours and hours>=8)
        ref.update(hours=rec["hours"],state="符合" if matches else "工時不符",
                   signedPage=rec["page"],excerpt=f"簽准文第 {rec['page']} 頁核准工時 " + "、".join(rec["hours"]))


def travel_review(db,month,result,edit=None):
    if not result:
        if edit is not None:
            abort(409)
        return
    reviews = None
    for i,p in enumerate(result["people"]):
        p["travel"] = {}
        for day in p.get("notices",{}):
            status = travel_status(p,int(day),int(month[-2:]))
            if not status:
                continue
            if status=="manual":
                evidence = [p[k].get(day) for k in ("details","public_leave","notices")]
                evidence.extend([p["top"][int(day)-1],p["lower"][int(day)-1],p["notices"].get(str(int(day)+1))])
                token = hashlib.sha256(json.dumps(evidence,sort_keys=True).encode()).hexdigest()
                identity = staff_key(p)
                if not identity:
                    if edit is not None and edit.get("index")==i:
                        abort(409)
                    p["travel"][day] = "manual"
                    continue
                key = (month,identity[1],p["name"],int(day))
                if reviews is None:
                    reviews = {
                        (number, name, date): digest
                        for number, name, date, digest in db.execute(
                            "SELECT number,name,day,digest FROM travel_review WHERE month=?", (month,)
                        )
                    }
                confirmed = reviews.get((str(identity[1]), p["name"], int(day))) == token
                if edit is not None and edit.get("index")==i and edit.get("day")==int(day):
                    if (type(edit["index"])!=int or type(edit["day"])!=int or type(edit.get("confirm"))!=bool
                            or edit["confirm"]==confirmed):
                        abort(409)
                    db.execute("INSERT OR REPLACE INTO travel_review VALUES(?,?,?,?,?)",(*key,token if not confirmed else ""))
                    return
                if confirmed:
                    status = "confirmed"
            p["travel"][day]=status
    if edit is not None:
        abort(409)


def approved_public_hours(refs):
    """Only count unambiguous, non-overlapping work slots in one approved notice."""
    if len(refs)!=1 or not refs[0].get("source") or refs[0]["state"]!="符合":
        return None
    slots = set()
    for span in refs[0].get("hours",[]):
        if not re.fullmatch(r"\d\d-\d\d",span):
            return None
        start,end = map(int,span.split("-"))
        if not 0<=start<end<=24 or slots.intersection(range(start,end)):
            return None
        slots.update(range(start,end))
    return len(slots) or None


def keep_public_notice(previous, result):
    if not previous:
        return
    members = {staff_key(p):p for p in previous["people"] if p.get("personId")}
    for p in result["people"]:
        old = members.get(staff_key(p)) if p.get("personId") else None
        if not old:
            continue
        for i,top in enumerate(p["top"]):
            key = str(i+1)
            if top.strip()!="連公" or p.get("notices",{}).get(key):
                continue
            details = p["details"].get(key,[])
            if len(details)!=1 or len(details[0])!=4 or details[0][0]!="連休(公假)" or str(details[0][2])!="8":
                continue
            spans = p.get("public_leave",{}).get(key)
            refs = old.get("notices",{}).get(key,[])
            if (not spans or spans!=old.get("public_leave",{}).get(key)
                    or p["lower"][i]!=old["lower"][i] or not p["lower"][i].startswith("公")
                    or details[0][3].strip()):
                continue
            hours = approved_public_hours(refs)
            original = "".join(old["top"][i].split())
            if (hours and hours>=8 and (original=="連公" or
                    (re.fullmatch(r"(?:公\d+|休\d+)+",original)
                     and sum(map(int,re.findall(r"公(\d+)",original)))==hours))):
                p.setdefault("notices",{})[key] = refs


def training_records(db):
    return [dict(json.loads(info),id=key,revision=revision) for key,revision,info in
            db.execute("SELECT id,revision,info FROM training_periods WHERE active=1 ORDER BY id DESC")]


def training_roster(result,records):
    """Resolve report-only keys without changing the account identity used for writes."""
    from collections import Counter
    people=result["people"]
    names=Counter("".join(p["name"].split()) for p in people)
    registered={k for record in records for k in record["members"] if k.startswith("name:")}
    roster={}
    for p in people:
        p.pop("trainingId",None)
        name="".join(p["name"].split())
        key=p.get("personId")
        alias="name:"+name
        if name and names[name]==1:
            # A complete history is produced only after matching the Excel and GSheet rows.
            matched=(bool(p["top"]) and set(p.get("historyCodes",{}))=={str(i+1) for i in range(len(p["top"]))}
                     and not any(w.startswith(("Excel輪休基準表","歷史紀錄區姓名")) for w in p.get("warnings",[])))
            if (not key and matched) or (key and alias in registered):
                key=alias
                p["trainingId"]=key
        if key:
            roster[key]=p
    return roster


def save_training(db,row,data,result):
    """Website-only settings, serialized with the month transaction and never sent to a Worker."""
    if (not result or row["job"]!=data.get("job") or row["stamp"]!=data.get("stamp")
            or row["state"] in ("queued","running")):
        abort(409)
    records = training_records(db)
    key = data.get("id")
    previous = next((r for r in records if r["id"]==key),None)
    if key is not None and (type(key)!=int or not previous or previous["revision"]!=data.get("revision")):
        abort(409)
    if data["action"]=="trainingArchive":
        if not previous:
            abort(409)
        db.execute("UPDATE training_periods SET active=0,revision=revision+1 WHERE id=?",(key,))
        return
    def field(k,limit):
        value=data.get(k,"")
        if not isinstance(value,str) or len(value)>limit or not value.strip():
            abort(400)
        return value.strip()

    def date(value):
        if not isinstance(value,str) or not re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}",value):
            abort(400)
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            abort(400)

    start,end=date(data.get("start")),date(data.get("end"))
    if start>end:
        abort(400)
    ids=data.get("members")
    roster=training_roster(result,records)
    people={k:p["name"] for k,p in roster.items()}
    if (not isinstance(ids,list) or not ids or not all(isinstance(k,str) and k in people for k in ids)
            or len(ids)!=len(set(ids))):
        abort(400)
    if previous and any(people.get(k)!=name for k,name in previous["members"].items()):
        abort(409)
    hours,restricted=data.get("hours"),data.get("restricted")
    if type(restricted)!=bool or hours is not None and (type(hours)!=int or not 1<=hours<=24):
        abort(400)
    def dates(values):
        if not isinstance(values,list) or any(date(v)<start for v in values):
            abort(400)
        return sorted(set(values))

    rests=dates(data.get("rests",[]))
    requested=data.get("checks",{})
    if not isinstance(requested,dict) or requested and (not restricted or not set(requested)<=set(ids)):
        abort(400)
    checks={}
    for member,entry in requested.items():
        if not isinstance(entry,dict):
            abort(400)
        reason=entry.get("reason")
        selected=dates(entry.get("dates"))
        if not selected or set(selected)&set(rests) or not isinstance(reason,str) or not 1<=len(reason.strip())<=120:
            abort(400)
        person=roster[member]
        prior=previous["checks"].get(member,{}) if previous else {}
        tops={}
        for value in selected:
            if value in prior.get("tops",{}):
                tops[value]=prior["tops"][value]
                continue
            when=date(value)
            i=when.day-1
            if (f"{when.year-1911}-{when.month:02}"!=row["month"] or person["lower"][i].strip()
                    or not re.search("[公△請補病事榮喪產婚特生家娩流陪安原器災疫❤]",person["top"][i])):
                abort(400)
            tops[value]=person["top"][i]
        checks[member]=dict(tops=tops,reason=reason.strip())
    info=dict(title=field("title",100),reference=field("reference",180),start=data["start"],end=data["end"],
              members={k:people[k] for k in ids},hours=hours,rests=rests,restricted=restricted,checks=checks)

    def extra(record,member):
        return set(record["rests"]).union(record["checks"].get(member,{}).get("tops",{}))

    for other in records:
        if other["id"]==key:
            continue
        for member in set(ids).intersection(other["members"]):
            a,b=extra(info,member),extra(other,member)
            if (info["start"]<=other["end"] and other["start"]<=info["end"] or a&b
                    or any(other["start"]<=v<=other["end"] for v in a)
                    or any(info["start"]<=v<=info["end"] for v in b)):
                abort(409)
    encoded=json.dumps(info,ensure_ascii=False)
    if previous:
        db.execute("UPDATE training_periods SET info=?,revision=revision+1 WHERE id=?",(encoded,key))
    else:
        db.execute("INSERT INTO training_periods(revision,active,info) VALUES(1,1,?)",(encoded,))


def attach_training(result,records,month):
    roster=training_roster(result,records)
    y,m=map(int,month.split("-"))
    prefix=f"{y+1911}-{m:02}-"
    relevant=[]
    for record in records:
        if not (record["start"]<=prefix+"31" and record["end"]>=prefix+"01" or
                any(v.startswith(prefix) for v in record["rests"]) or
                any(v.startswith(prefix) for check in record["checks"].values() for v in check["tops"])):
            continue
        relevant.append(record)
        for member,person in roster.items():
            if record["members"].get(member)!=person["name"]:
                continue
            for d,top in enumerate(person["top"],1):
                date=prefix+f"{d:02}"
                during=record["start"]<=date<=record["end"]
                rest=date in record["rests"]
                check=record["checks"].get(member,{})
                confirmed=check.get("tops",{}).get(date)==top and not person["lower"][d-1].strip()
                if not (during or rest or confirmed):
                    continue
                public=during and not rest and "公" in top and not person.get("travel",{}).get(str(d))
                person.setdefault("training",{})[str(d)]=dict(title=record["title"],during=during,rest=rest,public=public,
                    start=record["start"],end=record["end"],
                    restricted=record["restricted"],confirmed=confirmed,reason=check["reason"] if confirmed else "",
                    hours=record["hours"],reference=record["reference"])
    if relevant:
        result["trainings"]=relevant
    return roster


def office_leave(person, month, red, previous, following, minimum=7, public_min=8):
    """Only explicit consecutive rotations may extend the leave endpoints."""
    year, number = map(int,month.split("-"))
    first = datetime(year+1911,number,1)
    out = dict(errors={},pending={},notes=[],days=[])
    run = []
    def flag(group, day, text):
        group[day] = "、".join(filter(None,(group.get(day),text)))

    def finish():
        while run and not run[-1][2] and run[-1][1]!="連○":
            run.pop()
        # Ordinary rotations and excluded codes cannot establish the endpoints.
        # Keep explicit 連○ at the edges for already converted leave and its notes.
        anchors = [i for i,r in enumerate(run) if r[2]]
        converted = all(r[1].startswith("連") for r in run)
        if (not anchors or len(run)<minimum or
                (anchors[-1]-anchors[0]+1<minimum and not converted)):
            run.clear()
            return
        local = [r for r in run if r[0].month==number]
        if not local:
            run.clear()
            return
        start,end = run[0][0],run[-1][0]
        uncertain = any(r[3] for r in run)
        if uncertain or red is None:
            flag(out["pending"],local[0][0].day,"內勤連休小時假待查" if uncertain else "內勤紅字日待查")
        for date,top,kind,partial,reason,raw in local:
            d = date.day
            out["days"].append(d)
            training = person.get("training",{}).get(str(d),{})
            if "⊙" in top or "⊙" in raw:
                flag(out["errors"],d,"內勤連休不可夾月輪休")
                continue
            if "消" in top or "消" in raw:
                flag(out["errors"],d,"內勤連休不可夾消防節假")
                continue
            if d in person.get("calendarConflicts",()):
                flag(out["pending"],d,"公務日曆與輪休基準表紅字不同，請核對")
                continue
            if uncertain or red is None:
                continue
            if training.get("rest"):
                if top!="連○":
                    flag(out["errors"],d,"訓練指定輪休應登連○")
                continue
            registered = [r for r in person["details"].get(str(d),[]) if len(r)>=3 and str(r[0]).startswith("連休")]
            if kind and kind!="公" and registered and sum(int(r[2]) for r in registered if str(r[2]).isdigit())!=8:
                flag(out["errors"],d,"內勤連休應登8小時")
            if top=="連○" and d not in red and any(r[2]=="公" for r in run):
                flag(out["pending"],d,"非紅字連休，請核對訓練指定輪休")
                continue
            if kind=="公" and ("公" in top or "□" in top):
                # Retain the separate check for hourly training duty on workdays.
                if d in red:
                    flag(out["errors"],d,"內勤紅字日應登連○")
                elif top=="公":
                    flag(out["errors"],d,"內勤應登連公")
                continue
            expected = "連○" if d in red else "連"+kind if kind else ""
            if not expected:
                flag(out["errors"],d,"內勤上班日缺假別，應核對連請或連補")
            elif top!=expected:
                flag(out["errors"],d,"內勤應登"+expected)
            if d not in red and kind:
                if not raw:
                    if not training.get("confirmed") and not person.get("unitMonth"):
                        flag(out["pending"],d,"跨單位差勤待確認" if training.get("restricted") else "內勤差勤假別待查")
                elif kind=="補" and raw!="補8":
                    flag(out["errors"],d,"內勤補休應請8小時")
                elif kind!="補" and raw not in (kind,kind+"8"):
                    flag(out["errors"],d,"內勤應請8小時")
        invalid = any(r[0].day in out["errors"] for r in local)
        if invalid and not uncertain:
            out.setdefault("ranges",[]).append(dict(span=f"{start:%m/%d}～{end:%m/%d}",days=len(run)))
        if not uncertain and red is not None and not invalid:
            # Link only public days and subsequent compensatory leave in the same spell.
            days = [date.day for date,top,kind,_,_,_ in local
                    if date.day not in red and kind=="公" and re.fullmatch(r"(?:公\d+|休\d+)+",top)
                    and sum(map(int,re.findall(r"公(\d+)",top)))>=max(8,public_min)]
            if days and not out["pending"].keys() & {r[0].day for r in local}:
                comp = [date.day for date,top,_,_,_,raw in local
                        if date.day>days[0] and top=="連補" and raw=="補8"]
                out.setdefault("publicRuns",[]).append(dict(days=days,compDays=comp))
            public = [r for r in run if r[2]=="公"]
            title = next((r[4] for r in public if r[4]),"")
            if public and run[-1][2]!="公" and title:
                body = title+"公假後接著"+("補休" if run[-1][2]=="補" else "請假")+"達內勤連續休假"
            elif public and run[0][2] not in ("","公") and title:
                body = ("補休" if run[0][2]=="補" else "請休")+"後接續"+title+"公假達內勤連續休假"
            elif public:
                body = "達內勤連續公假" + ("與休假" if any(r[2] not in ("","公") for r in run) else "")
            else:
                body = "達內勤連續休假"
            if start.month!=end.month:
                body += "(跨月)"
            out["notes"].append([local[0][0].day,f"{start:%m/%d}-{end:%m/%d}",body])
            # The registered training may start before either loaded month.
            periods = {}
            for day,_,kind,*_ in local:
                training = person.get("training",{}).get(str(day.day),{})
                if kind=="公" and training.get("public") and training.get("start") and training.get("end"):
                    periods.setdefault((training["start"],training["end"],training["title"]),day.day)
            summaries = out.setdefault("summaries",[])
            if not periods:
                summaries.append([local[0][0].day,start,end,body,False])
            else:
                cursor = start
                last_period = max(periods)
                for (begin,finish_date,title),day in sorted(periods.items()):
                    left,right = datetime.fromisoformat(begin),datetime.fromisoformat(finish_date)
                    if cursor<left:
                        summaries.append([max(cursor,first).day,cursor,left-timedelta(days=1),
                                          "請假後接續訓練達內勤連續休假",False])
                    title = re.sub("訓$","訓練",title.removesuffix("公假").strip())
                    # Only the last training in this spell can lead into further leave.
                    continued = ((begin,finish_date)==last_period[:2] and
                                 any(r[0]>right and r[2] not in ("","公") for r in run))
                    if continued:
                        right = end
                    text = title+"公假"+("後接續請假" if continued else "")+"達內勤連續休假"
                    if (left.year,left.month)!=(right.year,right.month):
                        text += "（跨月）"
                    summaries.append([day,left,right,text,True])
                    cursor = right+timedelta(days=1)
                if cursor<=end:
                    summaries.append([cursor.day,cursor,end,
                                      "訓練後接續請假達內勤連續休假",False])
        run.clear()

    for p,offset in ((previous,-len(previous["top"]) if previous else 0),(person,0),(following,len(person["top"]))):
        if not p:
            continue
        for i,(upper,lower) in enumerate(zip(p["top"],p["lower"])):
            date = first+timedelta(days=offset+i)
            top = re.sub(r"停\d+","","".join(upper.split())).replace("請","△").replace("\ufe0f","")
            raw = re.sub(r"停\d+","","".join(lower.split())).replace("請","△").replace("\ufe0f","")
            details = p["details"].get(str(i+1),[])
            public = [r for r in details if "公假" in r[0]]
            leave = re.fullmatch(r"連?([△補病事公榮喪產婚特生家娩流陪安原器災疫消❤])(\d*)",raw or top)
            kind = leave[1] if leave else ""
            partial = False
            top = top.replace("月補","⊙").replace("消防節假","消")
            raw = raw.replace("月補","⊙").replace("消防節假","消")
            excluded = any(re.fullmatch(r"連?[⊙消](?:8|12)?",v) for v in (top,raw))
            if excluded:
                kind = ""
            elif re.search(r"[公□]\d",top) or top in ("公","連公"):
                recognized = 8 if top in ("公","連公") else sum(map(int,re.findall(r"[公□](\d+)",top)))
                refs = p.get("notices",{}).get(str(i+1),[])
                approved = approved_public_hours(refs)
                if len(refs)==1 and refs[0].get("manual"):
                    approved = sum(b-a for a,b in map(notice_span,refs[0]["hours"]))
                training = p.get("training",{}).get(str(i+1),{})
                credited=approved if approved is not None else training.get("hours")
                if credited is None:
                    credited=recognized
                continued=bool(re.fullmatch(r"公\d+(?:[補請△病事]\d+)+",raw)
                               and sum(map(int,re.findall(r"\d+",raw)))>=8)
                if credited < max(8,public_min) and not continued:
                    finish()
                    continue
                kind = "公"
            elif public or "●" in top or "路" in top:
                finish()
                continue
            elif raw.startswith("公") and (top.startswith("休") or top in ("○","⊙")):
                kind = ""  # travel is not a full leave day
            elif top=="補" and re.fullmatch(r"(?:補\d+){2,}",raw) and sum(map(int,re.findall(r"\d+",raw)))==12:
                kind = "補"
            elif kind:
                partial = bool(leave[2] and leave[2] not in ("8","12") or
                               re.search(r"[△補]\d+休",top))
            elif re.match(r"[補△]\d",raw):
                kind,partial = raw[0],True
            if not kind and not excluded and top not in ("○","連○"):
                finish()
            elif run or kind or top=="連○":
                reason = p.get("publicReasons",{}).get(str(i+1),"") if top=="連公" else ""
                reason = reason or next((str(r[3]).strip() for r in public if len(r)>3 and r[3]),"")
                run.append((date,top,kind,partial,reason,raw))
    finish()
    # A full-period training permit can cover calendar rest days without
    # creating another public-duty entry. Only reconcile verified rotations.
    training_days = {}
    for key,course in person.get("training",{}).items():
        if course.get("during"):
            period = (course.get("start"),course.get("end"),course.get("title"))
            training_days.setdefault(period,[]).append(int(key))
    for period,days in training_days.items():
        if (not all(period) or len(days)<2 or max(days)-min(days)+1!=len(days)
                or any(person["lower"][d-1].strip()!="公" for d in days)
                or not any(person["training"][str(d)].get("public") for d in days)):
            continue
        for d in sorted(days):
            key = str(d)
            details = person["details"].get(key,[])
            refs = person.get("notices",{}).get(key,[])
            if (d not in out["days"] or d in out["pending"] or d in out["errors"]
                    or red is None or (d not in red and not person["training"][key].get("rest"))
                    or d in person.get("calendarConflicts",()) or person["top"][d-1].strip()!="連○"
                    or person.get("historyCodes",{}).get(key,"○")!="○" or person.get("travel",{}).get(key)
                    or len(details)!=1 or len(details[0])<3 or details[0][0]!="連休(輪休)" or str(details[0][2])!="8"
                    or any(n.get("state") not in ("尚未查閱","查無通報") and not (
                        n.get("state")=="符合" and not n.get("hours") and n.get("title")==period[2])
                           for n in refs)):
                continue
            out.setdefault("coveredRests",[]).append(d)
    for day,top in enumerate(person["top"],1):
        training = person.get("training",{}).get(str(day),{})
        lower = person["lower"][day-1].strip()
        if training.get("rest") and day not in out["days"] and top.strip() not in ("○","連○"):
            flag(out["errors"],day,"訓練指定輪休與勤務不符")
        if (training.get("during") and not training.get("public") and not training.get("rest")
                and top.strip() not in ("○","連○") and not person.get("travel",{}).get(str(day))):
            flag(out["pending"],day,"訓練期間未見公假，請核對勤務或訓練日期")
        if training.get("public"):
            if training.get("restricted") and not lower and not training.get("confirmed") and not person.get("unitMonth"):
                flag(out["pending"],day,"跨單位差勤待確認")
            hours = training.get("hours")
            if hours is not None:
                rows = [r for r in person["details"].get(str(day),[]) if len(r)>=3 and "公假" in r[0]]
                actual = sum(int(r[2]) for r in rows if str(r[2]).isdigit()) if rows else sum(
                    int(h) for h in re.findall(r"[公□](\d+)",top))
                if not actual or any(not str(r[2]).isdigit() for r in rows):
                    flag(out["pending"],day,"訓練公假登打工時待核")
                elif actual!=hours:
                    flag(out["errors"],day,f"訓練公假核准 {hours} 小時，勤務登打 {actual} 小時")
        if "連" in top and day not in out["days"]:
            edge = (day<minimum and previous is None) or (day>len(person["top"])-minimum+1 and following is None)
            flag(out["pending"] if edge else out["errors"],day,
                 "連休跨月資料待查" if edge else "連休不在連續請假區間")
    return out
