"""NAS-only overtime queue. No portal credentials or browser sessions cross this boundary."""
from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import io
from pathlib import Path
import calendar
import hmac
import json
import re
import secrets
import sqlite3
import time

from flask import abort, jsonify, render_template, request
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash


BOOK_ROOT = Path("/data/duty-books")


def book_list(db, month):
    year, number = map(int, month.split("-"))
    folder = BOOK_ROOT / str(year) / f"{number}月"
    official = f"新坡勤務表{year}年{number}月.xlsm"
    saved = db.execute("SELECT name FROM books WHERE month=?", (month,)).fetchone()
    selected = saved[0] if saved else official
    files = {}
    if folder.parent.is_symlink() or folder.is_symlink():
        abort(409)
    if folder.is_dir():
        for path in folder.iterdir():
            if (not path.name.startswith(("~$", ".")) and path.suffix.lower() in (".xlsx", ".xlsm")
                    and not path.is_symlink() and path.is_file()):
                files[path.name] = int(path.stat().st_mtime)
    return selected, files, folder


def book_bytes(folder, name):
    path = folder / name
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16*1024*1024:
        abort(409)
    before = path.stat()
    raw = path.read_bytes()
    if not raw or len(raw) != before.st_size or before.st_mtime_ns != path.stat().st_mtime_ns:
        abort(409)
    return raw


def rest_plans(book, members, days, only_day=None):
    from collections import Counter
    numbers = Counter(no for no, _, _ in members)
    names = Counter(name for _, name, _ in members)
    plans = {no: {} for no, name, role in members if numbers[no] == names[name] == 1
             and role in ("幹部","A班","B班","隊員")}
    roster = {no:name for no,name,_ in members if no in plans}
    for day in ([only_day] if only_day else range(1, days+1)):
        if f"{day}號" not in book.sheetnames:
            continue
        sheet = book[f"{day}號"]
        rows = list(sheet.iter_rows(min_row=5, max_row=60, values_only=True))
        # The daily roster shifts when duty columns are inserted. Match its
        # number, name and leave label together, never the leave legend.
        records = {}
        for row in rows:
            for i in range(2,len(row)):
                if row[i] not in ("公假","輪休公假"):
                    continue
                no = str(row[i-2]).strip()
                if no.isdigit() and roster.get(int(no))=="".join(str(row[i-1]).split()):
                    records[int(no)] = records.get(int(no),0)+1
        for no,count in records.items():
            if count==1:
                plans[no][day] = "公假"
        col = next((i for row in rows[:3] for i, text in enumerate(row) if "休息" in str(text or "")), None)
        if col is None:
            continue
        slots = {}
        for row in rows[5:29]:
            match = re.fullmatch(r"\s*(\d{1,2})\s*[-~～－–]\s*(\d{1,2})\s*", str(row[1]))
            if not match:
                continue
            start, end = map(int, match.groups())
            if start > 23 or end not in (start+1,(start+1)%24):
                continue
            for no in map(int,re.findall(r"\d+",str(row[col] or ""))):
                if no in plans:
                    slots.setdefault(no,set()).add(start if start >= 8 else start+24)
        for no, hours in slots.items():
            plans[no].setdefault(day,sorted(hours))
    return [(no,name,plans[no]) for no,name,_ in members if no in plans]


def book_roster(raw, month, *, with_hours=False, only_day=None):
    import openpyxl
    year, number = map(int, month.split("-"))
    book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
    try:
        first = book.worksheets[0]
        if tuple(int(first.cell(2, i).value) for i in (4, 5, 7)) != (
                year, number, calendar.monthrange(year+1911, number)[1]):
            raise ValueError
        sheet, = [s for s in book if "輪休" in s.title]
        columns = None
        members = []
        for row in sheet.values:
            values = ["".join(str(v or "").split()) for v in row]
            if columns is None:
                labels = ("番號","姓名","班表欄位")
                if set(labels) <= set(values):
                    columns = [values.index(k) for k in labels]
                continue
            no, name, role = (values[i] for i in columns)
            if no.isdigit() and int(no) and name:
                members.append((int(no),name,role))
        if not members:
            raise ValueError
        if with_hours:
            return rest_plans(book, members, calendar.monthrange(year+1911, number)[1],only_day)
        return sorted(members)
    finally:
        book.close()


def make_plan_reader():
    """Per-app preview only. Keep one parsed plan, never workbook bytes."""
    from copy import deepcopy
    cached = None

    def read(raw, month):
        nonlocal cached
        key = (month, hashlib.sha256(raw).digest())
        entry = cached
        if entry is not None and entry[0] == key:
            return deepcopy(entry[1])
        plan = book_roster(raw, month, with_hours=True)
        cached = (key, deepcopy(plan))
        return plan
    return read


def rest_edges(db,month):
    """Read the last duty day and next month repayment evidence from the selected books."""
    from werkzeug.exceptions import HTTPException
    from zipfile import BadZipFile
    year,number = map(int,month.split("-"))
    first = datetime(year+1911,number,1)
    edges = {}
    for date in (first-timedelta(days=1),(first+timedelta(days=31)).replace(day=1)):
        key = f"{date.year-1911:03}-{date.month:02}"
        try:
            name,files,folder = book_list(db,key)
            if name not in files:
                continue
            prior = date<first
            plans = book_roster(book_bytes(folder,name),key,with_hours=True,only_day=date.day if prior else None)
            for day in ([date.day] if prior else range(1,calendar.monthrange(date.year,date.month)[1]+1)):
                stamp = date.replace(day=day).date().isoformat()
                edges[stamp] = {person:days.get(day,[]) for _,person,days in plans}
        except (HTTPException,OSError,ValueError,TypeError,KeyError,IndexError,BadZipFile):
            continue
    return edges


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


def change_review(p,day,top,lower,plan,changes,base,total,floor,closed):
    if (lower or not re.fullmatch(r"(休\d+)+",top) or not isinstance(plan,list) or not plan
            or any(day in move[:2] for move in p["moves"]) or floor is None
            or p.get("notices",{}).get(str(day)) or p.get("public_leave",{}).get(str(day))
            or any(str(v).strip() for v in p.get("hourly_leave",{}).get(str(day),[]))):
        return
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
    if restore:
        why = "跨月待補，恢復原排" if any(not r[5] for r in changes) else "跨月補回，恢復原排"
    label = f"{fmt(expected)} → {fmt(hours)}（{why}，校正後 {total+len(hours)-len(actual)}／應休 {floor}）"
    return dict(original=plan,hours=hours,old=len(actual),restore=restore,changes=changes,total=total,floor=floor,
                workdays=p["workdays"],label=label)


def correction_items(people, plans, mode, year, rule=None, *, open_month=False, closed=False):
    """Only the server snapshot and selected book can provide review candidates."""
    items = {}
    by_person = {(str(no),name):days for no,name,days in plans}
    for p in people:
        no, name = str(p["number"]),p["name"]
        if "personId" in p:
            matches = [(n,days) for n,label,days in plans if label==name]
            if not p["personId"] or len(matches)!=1:
                continue
            no,plan = matches[0]
        else:
            plan = by_person.get((no,name))
        if plan is None or "實習" in p["role"]:
            continue
        if mode=="rest" and any(w.startswith("休息異動表") for w in p.get("warnings",[])):
            continue
        protected = {d for a,b,*_ in p["moves"] for d in (a,b)}
        protected.update(d for a,_,_,b in p.get("rest_sheet",[]) for d in (a,b))
        base = (rule or {}).get("member" if p["role"]=="隊員" else "officer",
                                4 if year>=116 and p["role"]!="隊員" else 2)
        extra = (rule or {}).get("extra",0 if year>=116 else 2)
        work,total = p.get("workdays"),p.get("rest_total")
        counted = sum(int(h) for cell in p["top"] for h in re.findall(r"休\s*(\d+)",cell))
        floor = None
        if (type(work)==int and 0<work<=len(p["top"]) and type(total)==int and total==counted
                and not any(re.search("[○⊙]",c) and re.search(r"休\s*\d",c) for c in p["top"])):
            floor = work*base+extra
        earlier_zero = False
        for day,(top,lower) in enumerate(zip(p["top"],p["lower"]),1):
            top, lower = "".join(top.split()), "".join(lower.split())
            earlier_zero |= "休0" in top
            changes = [r for r in p.get("rest_changes",[]) if r[0]==day]
            if mode=="rest" and changes:
                item = change_review(p,day,top,lower,plan.get(day),changes,base,total,floor,closed)
                if item:
                    item.update(no=int(no),name=name,role=p["role"],day=day,top=top,lower=lower,
                                label=f"{no} 番 {name}　{day} 日　"+item["label"])
                    if p.get("personId"):
                        item["personId"] = p["personId"]
                    items[secrets.token_hex(16)] = item
                continue
            rows = [r for r in p["details"].get(str(day),[]) if r[0]=="休息"]
            if len(rows)!=1 or not str(rows[0][2]).isdigit():
                continue
            old = int(rows[0][2])
            time_range = rows[0][1].replace(":00","").replace("-","–")
            hours = plan.get(day,[])
            guard = {}
            if mode=="rotation":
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
            items[secrets.token_hex(16)] = dict(**guard,no=int(no),name=name,role=p["role"],day=day,top=top,lower=lower,
                hours=hours,old=old,time=time_range,label=f"{no} 番 {name}　{day} 日　{label}")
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


def log_corrections(db,team,selected,verified,now):
    if not isinstance(verified,list) or len(verified)>len(selected)*2:
        return
    confirmed = {tuple(pair) for pair in verified if isinstance(pair,list) and len(pair)==2
                 and all(type(n)==int for n in pair)}
    for item in selected:
        if (item["no"],item["day"]) not in confirmed or not item.get("personId") or item.get("before") is None:
            continue
        target = "none" if team["mode"]=="rotation" else sorted(item["hours"])
        db.execute("""INSERT OR IGNORE INTO rest_corrections
            (month,person,name,day,job,mode,confirmed,original,target) VALUES(?,?,?,?,?,?,?,?,?)""",
            (team["month"],item["personId"],item["name"],item["day"],team["job"],team["mode"],
             now,json.dumps(item["before"]),json.dumps(target)))


def compare_corrections(db,result,command,now):
    # Only compare dates actually reread from the duty system.
    if command["action"] not in ("query","duty") or command.get("targets"):
        return
    people = result["people"]
    if command["action"]=="duty":
        people = [people[command["index"]]]
    selected = {(name,day) for _,name,day in command.get("teamDays",[])}
    for person in people:
        if not person.get("personId"):
            continue
        records = db.execute("""SELECT day,max(id) AS id FROM rest_corrections
            WHERE month=? AND person=? AND name=? GROUP BY day""",
            (result["month"],person["personId"],person["name"])).fetchall()
        for row in records:
            if selected and (person["name"],row["day"]) not in selected:
                continue
            current = rest_signature(person,row["day"])
            db.execute("UPDATE rest_corrections SET observed=?,checked=? WHERE id=?",
                       (json.dumps(current),now,row["id"]))


def correction_histories(db,month,people):
    histories = {(p["name"],p["personId"]):{} for p in people if p.get("personId")}
    if not histories:
        return histories
    def stamp(ts):
        return datetime.fromtimestamp(ts,timezone(timedelta(hours=8))).strftime("%Y/%m/%d %H:%M:%S")
    for r in db.execute("SELECT * FROM rest_corrections WHERE month=? ORDER BY id DESC",(month,)):
        history = histories.get((r["name"],r["person"]))
        if history is None:
            continue
        history.setdefault(str(r["day"]),[]).append(dict(
            at=stamp(r["confirmed"]), checked=stamp(r["checked"]) if r["checked"] else "",
            mode=r["mode"],before=json.loads(r["original"]),after=json.loads(r["target"]),
            current=json.loads(r["observed"]) if r["observed"] else None))
    return histories


def due_months(now):
    local = datetime.fromtimestamp(now, timezone(timedelta(hours=8)))
    if local.hour < 2:
        return []
    dates = [local]
    if local.day <= 5:
        dates.append(local.replace(day=1)-timedelta(days=1))
    return [(local.date().isoformat(), f"{d.year-1911:03}-{d.month:02}") for d in dates]


def stats_sync_info(report,month):
    if not isinstance(report,dict):
        return "停休同步未回報"
    state = report.get("state")
    if state=="outside":
        return "非同步月份，僅查詢停休統計"
    if state=="unavailable":
        return "未確認停休同步欄位，未執行"
    prefix = month.replace("-","")
    end = report.get("end")
    if (report.get("start")!=prefix+"01" or not isinstance(end,str)
            or not re.fullmatch(prefix+r"\d\d",end)
            or not 1<=int(end[-2:])<=calendar.monthrange(int(month[:3])+1911,int(month[-2:]))[1]):
        return "停休同步日期待核對"
    label = {"confirmed":"系統已確認完成","submitted":"已送出，未見完成訊息",
             "mismatch":"提示日期不符，未確認同步"}.get(str(state),"結果待核對，請勿重送")
    return f"停休同步 {prefix}01～{end} · {label}"


def schedule_query(db, now, names):
    config = db.execute("SELECT leader FROM daily WHERE id=1").fetchone()
    if not config or config[0] not in names:
        return None
    for day, month in due_months(now):
        if db.execute("SELECT 1 FROM runs WHERE month=? AND day=?", (month,day)).fetchone():
            continue
        job = secrets.token_hex(16)
        command = dict(action="query", leader=config[0], month=month, scheduled=True, syncStats=True)
        db.execute("INSERT INTO runs VALUES(?,?) ON CONFLICT(month) DO UPDATE SET day=excluded.day", (month,day))
        enqueue(db, command, now, job)
        return db.execute("SELECT * FROM months WHERE month=?", (month,)).fetchone()
    return None


def enqueue(db, command, now, job):
    db.execute("INSERT INTO months VALUES(?,?,'queued','',?,?,'null',0,'等待公務機接收') "
               "ON CONFLICT(month) DO UPDATE SET job=excluded.job,state='queued',lease='',"
               "updated=excluded.updated,command=excluded.command,info=excluded.info",
               (command["month"], job, now, json.dumps(command, ensure_ascii=False)))


def claim_person_checks(db, now):
    # One-time requests wait separately so a pending desktop upgrade never blocks regular queries.
    request_row = db.execute("SELECT * FROM person_checks WHERE state='waiting' ORDER BY expires LIMIT 1").fetchone()
    if not request_row:
        return None
    month, job = request_row["month"], request_row["job"]
    row = db.execute("SELECT * FROM months WHERE month=?", (month,)).fetchone()
    previous = safe_result(row)
    targets = json.loads(request_row["targets"])
    if (request_row["expires"] < now or not previous or not targets or
            any(sum([p.get("personId",str(p["number"])),p["name"]] == target for p in previous["people"]) != 1
                for target in targets)):
        db.execute("UPDATE person_checks SET state='expired' WHERE job=?", (job,))
        return None
    if row["state"] in ("queued","running"):
        return None
    db.execute("UPDATE person_checks SET state='dispatched' WHERE job=?", (job,))
    enqueue(db, dict(action="missing", month=month, targets=targets), now, job)
    return db.execute("SELECT * FROM months WHERE month=?", (month,)).fetchone()


def hour_limits(db, month):
    row = db.execute("SELECT limits FROM hour_limits WHERE year=?", (month[:3],)).fetchone()
    return json.loads(row[0]) if row else {}


def annual_rule(db, month):
    saved = db.execute("SELECT rule FROM annual_rules WHERE year=?", (month[:3],)).fetchone()
    return json.loads(saved[0]) if saved else None


def apply_annual_rule(db, month, rule, now):
    db.execute("INSERT OR REPLACE INTO annual_rules VALUES(?,?)", (month[:3], json.dumps(rule)))
    rows = db.execute("SELECT * FROM months WHERE month LIKE ? AND month<>?",
                      (month[:3]+"-%", month)).fetchall()
    for other in rows:
        if other["state"] in ("queued", "running") or not safe_result(other):
            continue
        enqueue(db, dict(action="rules", month=other["month"], refresh=True), now, secrets.token_hex(16))


def rebuild_audit(db, path, folder):
    """Offline startup only. Keep a byte copy and compare every table before switching."""
    import os
    backup = folder/"original.sqlite"
    new = folder/"rebuilt.sqlite"
    if new.exists() or any(Path(str(path)+suffix).exists() for suffix in ("-wal","-journal","-shm")):
        raise ValueError("audit storage busy")
    with backup.open("xb") as out:
        out.write(path.read_bytes())
        out.flush()
        os.fsync(out.fileno())
    if backup.read_bytes()!=path.read_bytes():
        raise ValueError("backup mismatch")
    with closing(sqlite3.connect(new)) as copy:
        copy.executescript("\n".join(db.iterdump()))
        if copy.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:
            raise ValueError("integrity")
        schema = "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
        if list(db.execute(schema))!=list(copy.execute(schema)):
            raise ValueError("schema mismatch")
        tables = [name for kind,name,_ in db.execute(schema) if kind=="table"]
        for name in tables:
            if not re.fullmatch("[a-z_]+",name):
                raise ValueError("unexpected table")
            sql = f'SELECT * FROM "{name}" ORDER BY rowid'
            if list(db.execute(sql))!=list(copy.execute(sql)):
                raise ValueError("row mismatch")
    db.close()
    os.chmod(new,path.stat().st_mode & 0o777)
    if backup.read_bytes()!=path.read_bytes():
        raise ValueError("source changed")
    os.replace(new,path)
    return len(tables)


def attachment_target(person,day):
    if type(day)!=int or not 1<=day<=31:
        return False
    refs = person.get("notices",{}).get(str(day),[])
    return (len(refs)==1 and refs[0].get("state")=="工時待確認" and not refs[0].get("hours")
            and bool(refs[0].get("source")) and any("公假" in e[0] for e in person["details"].get(str(day),[])))


def deployment_hold(db,folder,now):
    """Check the NAS operator hold inside the same transaction as worker claims."""
    marker=folder/"deploy.hold"
    try:
        if not marker.is_file() or marker.is_symlink() or marker.stat().st_size>256:
            return False
        token,expires=marker.read_text("ascii").split()
        if not re.fullmatch("[a-f0-9]{32}",token) or not now<int(expires)<=now+300:
            return False
    except (ValueError,OSError):
        return False
    active=(db.execute("SELECT 1 FROM team WHERE state IN ('previewing','writing')").fetchone()
            or db.execute("SELECT 1 FROM months WHERE state='running'").fetchone()
            or db.execute("SELECT 1 FROM query_worker WHERE state IN ('busy','updating')").fetchone()
            or db.execute("SELECT 1 FROM notice_images WHERE state='running' AND created>=?",(now-180,)).fetchone()
            or db.execute("SELECT 1 FROM notice_search WHERE state='running' AND created>=?",(now-180,)).fetchone())
    ready=folder/(token+".ready")
    if not active and not ready.exists():
        try:
            with ready.open("x",encoding="ascii") as stream:
                stream.write(token)
        except OSError:
            pass
    return True


def interrupted_readback(db,prior,ref,names):
    if not correction_source(prior):
        return None
    team=db.execute("SELECT * FROM team WHERE id=1").fetchone()
    if (not team or team["state"]!="failed" or team["mode"]!="rest" or team["lease"]
            or team["month"]!=prior["month"] or team["leader"] not in names
            or hashlib.sha256(team["job"].encode()).hexdigest()[:16]!=ref
            or team["info"] not in ("逾時，請先回查，勿重送","超勤 Worker 中斷，請先回查，勿重送")):
        return None
    review=db.execute("SELECT items FROM team_review WHERE job=? AND source=?",
                      (team["job"],prior["job"])).fetchone()
    chosen=db.execute("SELECT selected FROM team_selection WHERE job=?",(team["job"],)).fetchone()
    result=safe_result(prior)
    if not review or not chosen or not chosen[0] or not result:
        return None
    items,keys=json.loads(review[0]),json.loads(chosen[0])
    if not keys or len(set(keys))!=len(keys):
        return None
    days=[]
    for key in keys:
        item=items.get(key)
        if not item or not item.get("personId"):
            return None
        matches=[p for p in result["people"] if p.get("personId")==item["personId"] and
                 p["name"]==item["name"] and str(p["number"])==str(item["no"])]
        day=item["day"]
        if len(matches)!=1 or type(day)!=int or not 1<=day<=len(matches[0]["top"]):
            return None
        days.append([item["no"],item["name"],day])
    return dict(action="query",month=team["month"],leader=team["leader"],teamDays=days,recoveryRef=ref)


def claim_readback(db,folder,now,names,version):
    """Consume a single short-lived NAS operator request bound to the current snapshot."""
    marker = folder/"readback.once"
    if not marker.is_file() or marker.is_symlink() or marker.stat().st_size>512:
        return None
    try:
        request = json.loads(marker.read_text("utf8"))
        if (not isinstance(request,dict) or request.get("version")!=version
                or type(request.get("expires"))!=int or not now<request["expires"]<=now+600):
            return None
        prior = db.execute("SELECT * FROM months WHERE job=? AND state IN ('done','failed')",
                           (request["source"],)).fetchone()
        result = safe_result(prior)
        if not result or db.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            return None
        command = dict(month=prior["month"])
        if request["action"]=="selectedRest":
            command=interrupted_readback(db,prior,request["ref"],names)
            if not command or len(command["teamDays"])!=request["count"]:
                return None
        elif request["action"] in ("verify","duty","signed"):
            index, = [i for i,p in enumerate(result["people"]) if str(p["number"])==request["number"]]
            if request["action"] in ("verify","duty") and result["people"][index].get("role")=="分隊長":
                return None
            command.update(action=request["action"],index=index)
            if request.get("refresh") is True:
                if request["action"]!="duty" or request["number"]!="5" or prior["month"]!="115-12":
                    return None
                command.update(refreshSource=prior["job"],refreshUntil=request["expires"])
            if request["action"]=="signed":
                if not attachment_target(result["people"][index],request.get("day")):
                    return None
                command["day"]=request["day"]
        elif request["action"]=="restSheet":
            command.update(action="restSheet")
        elif request["action"]=="query":
            leader = db.execute("SELECT leader FROM daily WHERE id=1").fetchone()
            if not leader or leader[0] not in names:
                return None
            command.update(action="query",leader=leader[0])
        else:
            return None
        job = secrets.token_hex(16)
        marker.rename(folder/(job+".claimed"))
    except (OSError,KeyError,TypeError,ValueError,sqlite3.Error):
        return None
    enqueue(db,command,now,job)
    return db.execute("SELECT * FROM months WHERE job=?",(job,)).fetchone()


def maintain_audit(root):
    folder = root/"maintenance"
    marker = folder/"check.once"
    if not marker.is_file() or marker.is_symlink():
        return
    path = root/"audit.sqlite"
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall()==[("ok",)]:
            count = 0
        else:
            count = rebuild_audit(db,path,folder)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as check:
        if check.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:
            raise ValueError("integrity")
    marker.rename(folder/f"verified-{count}.done")


def notice_span(value):
    if not isinstance(value,str) or not re.fullmatch(r"\d\d-\d\d",value):
        return None
    start,end=map(int,value.split("-"))
    return (start,end) if 0<=start<end<=24 else None


def manual_notice_state(person, day, evidence):
    def intervals(key):
        return [s.replace(":00","").replace("–","-").replace(" ","")
                for s in person.get("public_leave",{}).get(str(key),[])]
    actual = intervals(day)
    start,end = notice_span(evidence["leave"])
    split = start<8<end and actual!=[evidence["leave"]]
    pending = not actual
    if split:
        prior = intervals(day-1)
        if actual and actual!=[f"08-{end:02}"]:
            return "差勤時段不符"
        if prior and not any(s in (f"翌日{start:02}-翌日08",f"翌日{start:02}-08") for s in prior):
            return "差勤時段不符"
        pending = pending or not prior
    elif actual and actual!=[evidence["leave"]]:
        return "差勤時段不符"
    matched = "差勤待核" if pending else "符合"
    top = person["top"][day-1].strip()
    slots = evidence["hours"]
    total = sum(b-a for a,b in map(notice_span,slots))
    if top=="連公" and total<8:
        return "工時不符"
    if pending:
        expected = end-(8 if split else start)
        lower = person.get("lower",[])
        if len(lower)<day or lower[day-1].strip()!="公"+str(expected):
            return "差勤時段待確認"
    if top=="連公":
        return matched
    entries = [r for r in person["details"].get(str(day),[]) if "公假" in r[0]]
    if not entries:
        return "工時待確認"
    spans = sorted(r[1].replace(":00","").replace("–","-") for r in entries)
    return matched if slots==spans else "工時不符"


def notice_revision(rows):
    data=sorted((r["day"],r["person"],r["name"],r["info"]) for r in rows)
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def attach_manual_notices(db,result):
    members = {staff_key(p):p for p in result["people"] if p.get("personId")}
    groups={}
    for row in db.execute("SELECT * FROM notice_links WHERE month=?",(result["month"],)):
        groups.setdefault(row["token"],[]).append(row)
    revisions={token:notice_revision(rows) for token,rows in groups.items()}
    for row in (link for rows in groups.values() for link in rows):
        person = members.get((row["name"],row["person"]))
        day = row["day"]
        if not person or "公" not in person["top"][day-1]+person["lower"][day-1] and "□" not in person["top"][day-1]:
            continue
        info=json.loads(row["info"])
        key=str(day)
        prior=person.setdefault("notices",{}).get(key,[])
        state=manual_notice_state(person,day,info)
        if any(r["state"]=="通報衝突" or (r.get("hours") and sorted(r["hours"])!=info["hours"]) for r in prior):
            state="通報衝突"
        person["notices"][key]=[dict(info,source=row["token"],manual=True,state=state,
                                     revision=revisions[row["token"]],linked=len(groups[row["token"]]))]
        if any(r.get("source") for r in prior):
            person.setdefault("originalNotices",{})[key]=prior


    # The pre-08 segment belongs to the previous fire day, never a second training day.
    for person in result["people"]:
        refs=person.get("notices",{})
        for key,items in list(refs.items()):
            day=int(key)
            if day<=1 or len(items)!=1 or not items[0].get("manual"):
                continue
            ref=items[0]
            start,end=notice_span(ref["leave"])
            prev=str(day-1)
            periods=person.get("public_leave",{})
            compact=lambda k:[s.replace(":00","").replace("–","-").replace(" ","") for s in periods.get(k,[])]
            current,prior = compact(key),compact(prev)
            if (not start<8<end or any(notice_span(h)[0]<8 for h in ref["hours"])
                    or ref["state"]=="通報衝突"
                    or ((not current or not prior) and ref["state"]!="差勤待核")
                    or current not in ([],[f"08-{end:02}"])
                    or prior not in ([],[f"翌日{start:02}-翌日08"],[f"翌日{start:02}-08"])
                    or person["lower"][day-2].strip()!="公"+str(8-start)
                    or any(r.get("manual") or r.get("hours") or r.get("state")=="通報衝突" for r in refs.get(prev,[]))):
                continue
            upper="".join(person["top"][day-2].split())
            entries=person["details"].get(prev,[])
            valid=travel_duty_matches(upper,entries,start,8-start)
            if any(r.get("source") for r in refs.get(prev,[])):
                person.setdefault("originalNotices",{})[prev]=refs[prev]
            provisional = not prior
            state = "差勤待核" if provisional else "符合"
            status = "provisional" if provisional else "auto"
            refs[prev]=[dict(ref,hours=[],linkedDay=day,state=state if valid else "路程待確認")]
            person.setdefault("travel",{})[prev]=status if valid else "mismatch"


def manage_notice(db,row,data):
    token=data.get("token")
    if not isinstance(token,str) or data.get("confirmed") is not True:
        abort(400)
    if not correction_source(row) or row["job"]!=data.get("job"):
        abort(409)
    links=db.execute("SELECT * FROM notice_links WHERE month=? AND token=?",(data["month"],token)).fetchall()
    if not links or data.get("revision")!=notice_revision(links) or data.get("count")!=len(links):
        abort(409)
    # Only remove website associations. Original screenshots and automatic records remain intact.
    db.execute("DELETE FROM notice_links WHERE month=? AND token=?",(data["month"],token))
    if data["action"]=="noticeRemove":
        return dict(count=len(links))
    return save_notice_links(db,row,data,token,json.loads(links[0]["info"]).get("sheet"))


def notice_search_result(db,data,now):
    token,lease=data.get("token"),data.get("lease")
    if not isinstance(token,str) or not isinstance(lease,str) or not lease:
        abort(400)
    job=db.execute("SELECT * FROM notice_search WHERE token=? AND lease=? AND state='running' AND created>=?",
                   (token,lease,now-180)).fetchone()
    if not job:
        abort(409)
    months=json.loads(job["months"])
    hits,missing,more=data.get("hits"),data.get("missing"),data.get("more")
    if (not isinstance(hits,list) or len(hits)>60 or type(more) is not bool
            or not isinstance(missing,list) or len(missing)>3 or any(m not in months for m in missing)):
        abort(400)
    year,month=map(int,job["month"].split("-"))
    days=calendar.monthrange(year+1911,month)[1]
    for hit in hits:
        if not isinstance(hit,dict):
            abort(400)
        ref=hit.copy()
        day,leave=ref.pop("day",None),ref.pop("leave","")
        if (set(hit)!={"month","tab","row","title","excerpt","source","hours","day","leave"}
                or not valid_notices({"1":[dict(ref,state="工時待確認")]},days)
                or ref["month"] not in months or ref["month"] in missing
                or day is not None and (type(day) is not int or not 1<=day<=days)
                or leave!="" and not notice_span(leave) or not all(map(notice_span,ref["hours"]))):
            abort(400)
    db.execute("UPDATE notice_search SET state='ready',lease='',keyword='',result=? WHERE token=?",
               (json.dumps(dict(hits=hits,missing=missing,more=more),ensure_ascii=False),token))


def search_notice_api(db,row,data,owner,now):
    month,action=data["month"],data["action"]
    if action=="noticeSearch":
        months,keyword=data.get("months"),data.get("keyword")
        if (not isinstance(keyword,str) or not 2<=len(keyword.strip())<=64
                or not isinstance(months,list) or not 1<=len(months)<=3
                or not all(isinstance(m,str) and re.fullmatch(r"1[0-9]{2}-(?:0[1-9]|1[012])",m) for m in months)
                or len(set(months))!=len(months)):
            abort(400)
        if not row or not correction_source(row):
            abort(409)
        db.execute("DELETE FROM notice_search WHERE created<?",(now-1800,))
        if db.execute("SELECT count(*) FROM notice_search WHERE owner=? AND state IN ('queued','running') "
                      "AND created>=?",(owner,now-180)).fetchone()[0]>=2:
            abort(429)
        token=secrets.token_hex(24)
        db.execute("INSERT INTO notice_search VALUES(?,?,?,?,?,?,'queued','','{}')",
                   (token,month,owner,now,json.dumps(months),keyword.strip()))
        return dict(token=token)
    token=data.get("token")
    if not isinstance(token,str):
        abort(400)
    job=db.execute("SELECT * FROM notice_search WHERE token=? AND owner=? AND month=? AND created>=?",
                   (token,owner,month,now-1800)).fetchone()
    if not job or job["state"]=="saved":
        abort(409)
    result=json.loads(job["result"])
    if action=="noticeSearchStatus":
        state=job["state"]
        if state!="ready" and now-job["created"]>180:
            state="expired"
        return dict(state=state,**result)
    index=data.get("index")
    if job["state"]!="ready" or type(index) is not int or not 0<=index<len(result["hits"]):
        abort(400)
    saved=save_notice_links(db,row,data,token,result["hits"][index])
    db.execute("UPDATE notice_search SET state='saved',result='{}' WHERE token=?",(token,))
    return saved


def manual_notice_api(db,row,data,owner,now):
    month,action=data["month"],data["action"]
    token=data.get("token","")
    if not isinstance(token,str):
        abort(400)
    if action=="noticeUpload":
        from PIL import Image
        if not row or not isinstance(data.get("image"),str):
            abort(400)
        try:
            raw=base64.b64decode(data["image"],validate=True)
            if len(raw)>6*1024*1024:
                abort(413)
            with Image.open(io.BytesIO(raw),formats=["PNG","JPEG"]) as picture:
                if picture.width*picture.height>16000000 or max(picture.size)>8192 or getattr(picture,"n_frames",1)!=1:
                    abort(400)
                mime=Image.MIME[picture.format]
                picture.load()
        except (ValueError,OSError,SyntaxError,Image.DecompressionBombError):
            abort(400)
        db.execute("DELETE FROM notice_images WHERE saved=0 AND created<?",(now-86400,))
        if db.execute("SELECT count(*) FROM notice_images WHERE saved=0 AND created>?",(now-3600,)).fetchone()[0]>=30:
            abort(429)
        token=secrets.token_hex(24)
        state="queued" if data.get("ocr") is True else "manual"
        db.execute("INSERT INTO notice_images VALUES(?,?,?,?,?,?,?,0,'','{}')",
                   (token,month,owner,now,mime,raw,state))
        return dict(token=token,state=state)
    image=db.execute("SELECT * FROM notice_images WHERE token=? AND month=?",(token,month)).fetchone()
    if not image:
        abort(404)
    if action=="noticeImage" and image["saved"]:
        return dict(image=base64.b64encode(image["raw"]).decode(),mime=image["mime"])
    if image["saved"] or image["owner"]!=owner or now-image["created"]>86400:
        abort(409)
    if action=="noticeStatus":
        state=image["state"]
        if state in ("queued","running") and now-image["created"]>180:
            state="expired"
        return dict(state=state,fields=json.loads(image["fields"]))
    if action!="noticeSave":
        abort(400)
    saved=save_notice_links(db,row,data,token)
    db.execute("UPDATE notice_images SET saved=1,state='saved',lease='',fields='{}' WHERE token=?",(token,))
    return saved


def save_notice_links(db,row,data,token,sheet=None):
    if data.get("confirmed") is not True:
        abort(400)
    month=data["month"]
    saved=safe_result(row)
    if not saved or row["job"]!=data.get("job") or not correction_source(row):
        abort(409)
    title,day,leave,hours,members=(data.get(k) for k in ("title","day","leave","hours","members"))
    if (not isinstance(title,str) or not 1<=len(title.strip())<=160 or re.search(r"[\x00-\x1f]",title)
            or type(day) is not int or not 1<=day<=len(saved["people"][0]["top"])
            or not notice_span(leave) or not isinstance(hours,list) or not 1<=len(hours)<=12
            or not isinstance(members,list) or not 1<=len(members)<=100):
        abort(400)
    start,end=notice_span(leave)
    if not all(notice_span(h) for h in hours):
        abort(400)
    for a,b in sorted(map(notice_span,hours)):
        if a<start or b>end:
            abort(400)
        start=b
    info=dict(title=title.strip(),leave=leave,hours=sorted(hours))
    if sheet:
        info["sheet"]=sheet
    info=json.dumps(info,ensure_ascii=False)
    first,last=notice_span(leave)
    seen=set()
    targets=[]
    for member in members:
        if (not isinstance(member,list) or len(member) not in (2,3)
                or not all(isinstance(x,str) and x for x in member[:2])):
            abort(400)
        pid,name=member[:2]
        target=member[2] if len(member)==3 else day
        if type(target) is not int or not 1<=target<=len(saved["people"][0]["top"]):
            abort(400)
        matches=[p for p in saved["people"] if staff_key(p)==(name,pid) and p.get("personId")]
        if len(matches)!=1 or (pid,target) in seen:
            abort(409)
        seen.add((pid,target))
        p=matches[0]
        if not re.search("[公□]",p["top"][target-1]+p["lower"][target-1]):
            abort(409)
        targets.append((pid,name,target,p))
    count=0
    for pid,name,target,p in targets:
        if (pid,target+1) in seen and first<8<last and min(notice_span(h)[0] for h in hours)>=8:
            # Selecting both halves of a split permit must not double the approved hours.
            periods=p.get("public_leave",{})
            if (periods.get(str(target)) in ([f"翌日 {first:02}-08"],[f"翌日 {first:02}-翌日 08"])
                    and periods.get(str(target+1))==[f"08-{last:02}"]
                    and p["lower"][target-1].strip()=="公"+str(8-first)):
                continue
        db.execute("INSERT OR REPLACE INTO notice_links VALUES(?,?,?,?,?,?)",(month,target,pid,name,token,info))
        count+=1
    return dict(count=count)


def _month_progress(db,month,row,now):
    if row["state"] not in ("running","queued","failed"):
        return None
    step = db.execute("SELECT started,changed,code,count,total,number FROM query_progress "
                      "WHERE month=? AND job=?", (month,row["job"])).fetchone()
    progress = dict(step) if step else dict(started=row["updated"],changed=row["updated"],
        code="queued" if row["state"]=="queued" else "legacy",count=0,total=0,number="")
    progress.update(now=now,ended=row["updated"],stalled=now-progress["changed"]>=90)
    return progress


def _enrich_month_result(db,month,now,result,folder,logger):
    """Enrich the response copy only, without persisting display-only changes."""
    if month < fire_month(now):
        for person in result["people"]:
            settle_rest(person)
    evidence = folder / "signed_hours.json"
    if evidence.is_file():
        try:
            records = json.loads(evidence.read_text("utf8"))
            for person in result["people"]:
                signed_hours(person,month,records)
        except (OSError,ValueError,TypeError,KeyError):
            logger.warning("Cannot verify signed training hours")
    histories = correction_histories(db,month,result["people"])
    for person in result["people"]:
        person["warnings"] = identity_warnings(person)
        history = histories.get((person["name"],person.get("personId")))
        if history:
            person["corrections"] = history
    travel_review(db,month,result)
    attach_manual_notices(db,result)
    return attach_office(db,result,month,folder/"office_calendar.json")


def install_overtime(app, storage, admin_secret, gui_authorized):
    read_plan = make_plan_reader()
    try:
        maintain_audit((storage()/"overtime").resolve())
        ready = True
    except (sqlite3.Error, OSError, ValueError):
        app.logger.error("Overtime database verification failed")
        ready = False

    @contextmanager
    def transaction():
        if not ready:
            abort(503)
        root = storage() / "overtime"
        root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(root / "audit.sqlite", timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE IF NOT EXISTS access (id INTEGER PRIMARY KEY, digest TEXT, "
                       "secret TEXT, failures INTEGER, retry INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS months (month TEXT PRIMARY KEY, job TEXT, state TEXT, "
                       "lease TEXT, updated INTEGER, command TEXT, result TEXT, stamp INTEGER, info TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS officers (id INTEGER PRIMARY KEY, names TEXT, updated INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS timing (month TEXT PRIMARY KEY, started INTEGER, elapsed INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS daily (id INTEGER PRIMARY KEY, leader TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS runs (month TEXT PRIMARY KEY, day TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS annual_rules (year TEXT PRIMARY KEY, rule TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS team (id INTEGER PRIMARY KEY,job TEXT,state TEXT,"
                       "month TEXT,leader TEXT,mode TEXT,owner BLOB,lease TEXT,updated INTEGER,info TEXT)")
            ensure_corrections(db)
            db.execute("CREATE TABLE IF NOT EXISTS team_review (id INTEGER PRIMARY KEY,job TEXT,source TEXT,digest TEXT,items TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS team_selection (id INTEGER PRIMARY KEY,job TEXT,choices TEXT,selected TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS person_checks (job TEXT PRIMARY KEY, month TEXT, "
                       "targets TEXT, expires INTEGER, state TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS books (month TEXT PRIMARY KEY, name TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS query_worker (id INTEGER PRIMARY KEY, pid INTEGER, "
                       "version TEXT, state TEXT, updated INTEGER, restart TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS query_blocked (id INTEGER PRIMARY KEY, version TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS query_faults (id INTEGER PRIMARY KEY, "
                       "updated INTEGER, detail TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS query_progress (month TEXT PRIMARY KEY, job TEXT, "
                       "started INTEGER, changed INTEGER, code TEXT, count INTEGER, total INTEGER, number TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS public_reasons (month TEXT, name TEXT, number TEXT, "
                       "day INTEGER, reason TEXT, PRIMARY KEY(month,name,number,day))")
            db.execute("CREATE TABLE IF NOT EXISTS rest_reasons (month TEXT, name TEXT, number TEXT, "
                       "day INTEGER, reason TEXT, PRIMARY KEY(month,name,number,day))")
            db.execute("CREATE TABLE IF NOT EXISTS travel_review (month TEXT, number TEXT, name TEXT, day INTEGER, "
                       "digest TEXT, PRIMARY KEY(month,number,name,day))")
            db.execute("CREATE TABLE IF NOT EXISTS hour_limits (year TEXT PRIMARY KEY, limits TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS notice_search(token TEXT PRIMARY KEY,month TEXT,owner BLOB,"
                       "created INTEGER,months TEXT,keyword TEXT,state TEXT,lease TEXT,result TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS notice_images(token TEXT PRIMARY KEY,month TEXT,owner BLOB,"
                       "created INTEGER,mime TEXT,raw BLOB,state TEXT,saved INTEGER,lease TEXT,fields TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS notice_links(month TEXT,day INTEGER,person TEXT,name TEXT,"
                       "token TEXT,info TEXT,PRIMARY KEY(month,day,person))")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def worker_release():
        try:
            info = json.loads((storage() / "overtime" / "worker_release.json").read_text("utf-8-sig"))
            if (re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}", info["version"])
                    and re.fullmatch("[a-f0-9]{64}", info["sha256"])):
                return {k:info[k] for k in ("version","sha256")}
        except (OSError,ValueError,TypeError,KeyError):
            pass
        return {}

    idle_seconds = 3600

    def console_entry():
        return request.endpoint.startswith("console_ot_")

    def session_path():
        return "/task-entry/overtime" if console_entry() else "/admin/overtime"

    def session_signer(secret):
        return URLSafeTimedSerializer(secret, salt="ot-console" if console_entry() else "ot")

    def session_info(row):
        if row and row["secret"] and row["digest"]:
            try:
                serializer = session_signer(row["secret"])
                value, issued = serializer.loads(
                    request.cookies.get("ot_session", ""), max_age=idle_seconds, return_timestamp=True)
                # Preserve the original deadline for cookies issued before idle renewal.
                ttl = idle_seconds if isinstance(value,list) and value and value[0]=="idle" else 1800
                remaining = ttl + int(issued.timestamp()) - serializer.make_signer().get_timestamp()
                if (isinstance(value,list) and len(value)==2 and value[0] in ("authorized","idle")
                        and isinstance(value[1],str) and value[1] and remaining>0):
                    return value[1], remaining
            except BadData:
                pass
        return None, 0

    def permitted(row):
        return bool(session_info(row)[0])

    def signed_session(secret, nonce):
        resp = response(unlocked=True, remaining=idle_seconds)
        resp.set_cookie("ot_session", session_signer(secret).dumps(["idle",nonce]),
                        max_age=idle_seconds, secure=request.is_secure, httponly=True,
                        samesite="Strict", path=session_path())
        return resp

    def response(**values):
        data = jsonify(ok=True, **values)
        data.headers["Cache-Control"] = "private, no-store"
        return data

    def browser(limit=32768):
        if (request.headers.get("X-Sinpo-Overtime") != "1" or not request.is_json
                or request.headers.get("Sec-Fetch-Site", "same-origin") not in ("none","same-origin")):
            abort(403)
        return body(limit)

    def body(limit):
        raw = request.stream.read(limit+1)
        if not request.is_json or len(raw) > limit:
            abort(413)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            abort(400)
        if not isinstance(data, dict):
            abort(400)
        return data

    @app.get("/task-entry/overtime", endpoint="console_ot_page")
    @app.get("/admin/overtime")
    def overtime_page():
        return render_template("overtime.html", console=console_entry())

    @app.post("/task-entry/overtime/access", endpoint="console_ot_access")
    @app.post("/admin/overtime/access")
    def overtime_access():
        data = browser()
        if console_entry() and data.get("action") not in ("status", "login", "renew", "lock"):
            abort(403)
        action = data.get("action")
        now = int(time.time())
        with transaction() as db:
            row = db.execute("SELECT * FROM access WHERE id=1").fetchone()
            nonce, remaining = session_info(row)
            if action == "status":
                return response(configured=bool(row and row["digest"]), unlocked=bool(nonce), remaining=remaining)
            if action == "renew":
                if not nonce:
                    abort(403)
                return signed_session(row["secret"], nonce)
            if action == "lock":
                if nonce:
                    owner = hmac.digest(row["secret"].encode(), nonce.encode(), "sha256")
                    db.execute("UPDATE team SET owner=NULL WHERE owner=?", (owner,))
                resp = response()
                resp.delete_cookie("ot_session", path=session_path())
                return resp
            if row and row["retry"] > now:
                abort(429)
            password = data.get("password")
            if not isinstance(password, str) or not 1 <= len(password) <= 256:
                abort(400)
            if action == "setup":
                admin = admin_secret()
                if len(password) < 10 or not password.strip() or password == admin:
                    abort(400)
                valid = admin and hmac.compare_digest(admin.encode(), str(data.get("admin","")).encode())
            elif action == "login":
                valid = row and row["digest"] and check_password_hash(row["digest"], password)
            else:
                abort(400)
            if not valid:
                failures = (row["failures"] if row else 0) + 1
                db.execute("INSERT INTO access VALUES(1,'','',?,?) ON CONFLICT(id) DO UPDATE "
                           "SET failures=excluded.failures,retry=excluded.retry",
                           (failures, now+60 if failures % 5 == 0 else 0))
                return jsonify(ok=False), 403
            if action == "setup":
                secret = secrets.token_hex(32)
                db.execute("INSERT OR REPLACE INTO access VALUES(1,?,?,0,0)",
                           (generate_password_hash(password), secret))
            else:
                secret = row["secret"]
                db.execute("UPDATE access SET failures=0,retry=0")
            return signed_session(secret, secrets.token_hex(16))

    def expire(db, now):
        db.execute("UPDATE months SET state='failed',info='查詢逾時，請確認公務機是否上線',lease='' "
                   "WHERE (state='queued' AND updated<?) OR (state='running' AND updated<?)",
                   (now-600, now-1200))

    def team_row(db, now):
        db.execute("UPDATE team SET state='failed',lease='',info=CASE "
                   "WHEN state='confirmed' THEN '等候接單逾時，未執行。請重新預覽。' "
                   "WHEN state='ready' THEN '預覽已過期，請重新預覽。' "
                   "ELSE '逾時，請先回查，勿重送' END "
                   "WHERE (state IN ('queued','confirmed','ready') AND updated<?) "
                   "OR (state IN ('previewing','writing') AND updated<?)", (now-600, now-1200))
        return db.execute("SELECT * FROM team WHERE id=1").fetchone()

    @app.post("/task-entry/overtime/team", endpoint="console_ot_team")
    @app.post("/admin/overtime/team")
    def team_entry():
        payload = browser()
        now = int(time.time())
        with transaction() as db:
            auth = db.execute("SELECT * FROM access WHERE id=1").fetchone()
            nonce, _ = session_info(auth)
            if not nonce:
                abort(403)
            owner = hmac.digest(auth["secret"].encode(), nonce.encode(), "sha256")
            row = team_row(db, now)
            selection = db.execute("SELECT * FROM team_selection WHERE id=1 AND job=?", (row["job"],)).fetchone() if row else None
            action = payload.get("action")
            if action in ("preview","confirm") and deployment_hold(db,storage()/"overtime"/"maintenance",now):
                abort(503)
            if action == "read":
                if not row:
                    return response(state="empty")
                can_confirm = row["state"] == "ready" and row["owner"] == owner
                choices = json.loads(selection["choices"]) if selection and can_confirm else {}
                change_ids = []
                if choices and row["mode"] == "rest":
                    review = db.execute("SELECT items FROM team_review WHERE job=?", (row["job"],)).fetchone()
                    if review:
                        change_ids = [k for k,v in json.loads(review[0]).items() if k in choices and v.get("changes")]
                return response(**team_status(db), job=row["job"], leader=row["leader"],
                                choices=choices, changeIds=change_ids, can_confirm=can_confirm)
            month, leader, mode = (payload.get(k) for k in ("month","leader","mode"))
            if (not isinstance(month,str) or not re.fullmatch(r"1\d\d-(?:0[1-9]|1[012])", month)
                    or mode not in ("initial","correct","cleanup","manual","rest","rotation")):
                abort(400)
            record = db.execute("SELECT names FROM officers WHERE id=1 AND updated>=?", (now-60,)).fetchone()
            if not record or leader not in json.loads(record[0]):
                abort(409)
            if action == "preview":
                if row and row["state"] in ("queued","confirmed","previewing","writing"):
                    abort(409)
                job = secrets.token_hex(16)
                if mode in ("rest","rotation"):
                    prior = db.execute("SELECT * FROM months WHERE month=?", (month,)).fetchone()
                    saved = safe_result(prior)
                    if not saved or not correction_source(prior):
                        abort(409)
                    filename, files, folder = book_list(db,month)
                    if filename not in files or filename!=payload.get("book"):
                        abort(409)
                    raw = book_bytes(folder,filename)
                    try:
                        items = correction_items(saved["people"],book_roster(raw,month,with_hours=True),
                                                 mode,int(month[:3]),saved.get("rule"),open_month=current_duty_month(month,now),
                                                 closed=month<fire_month(now))
                    except (ValueError,KeyError,TypeError,IndexError):
                        abort(422)
                    members = {staff_key(p):p for p in saved["people"] if p.get("personId")}
                    histories = correction_histories(db,month,members.values())
                    for item in items.values():
                        key = (item["name"],item.get("personId"))
                        if key not in members:
                            continue
                        item["before"] = rest_signature(members[key],item["day"])
                        records = histories[key].get(str(item["day"]))
                        if records and item["before"] is not None and item["before"]!=records[0]["after"]:
                            item["label"] += "（校正後再次異動）"
                    choices = {k:v["label"] for k,v in items.items()}
                    db.execute("INSERT OR REPLACE INTO team_review VALUES(1,?,?,?,?)",
                               (job,prior["job"],hashlib.sha256(raw).hexdigest(),json.dumps(items,ensure_ascii=False)))
                    db.execute("INSERT OR REPLACE INTO team_selection VALUES(1,?,?,NULL)",
                               (job,json.dumps(choices,ensure_ascii=False)))
                    info = f"依 {saved['queried']} 查核結果及 {filename} 預覽，共 {len(items)} 筆候選。確認後逐筆核對，變動即跳過。"
                    db.execute("INSERT OR REPLACE INTO team VALUES(1,?,?,?,?,?,?,'',?,?)",
                               (job,"ready" if items else "done",month,leader,mode,owner,now,info))
                    return response(job=job)
                db.execute("INSERT OR REPLACE INTO team VALUES(1,?,'queued',?,?,?,?,'',?,'等待公務機預覽')",
                           (job, month, leader, mode, owner, now))
                return response(job=job)
            if action != "confirm":
                abort(400)
            if (not row or row["state"] != "ready" or row["owner"] != owner or
                    any(row[k] != payload.get(k) for k in ("job","month","leader","mode"))):
                abort(409)
            if mode in ("rest","rotation"):
                review = db.execute("SELECT * FROM team_review WHERE job=?",(row["job"],)).fetchone()
                if not review_current(db, month, review):
                    abort(409)
            if mode in ("cleanup","manual","rest","rotation"):
                ids = payload.get("selected")
                if (not selection or not isinstance(ids,list) or not ids or len(ids)>1240 or
                        not all(isinstance(k,str) for k in ids) or len(ids)!=len(set(ids)) or
                        not set(ids).issubset(json.loads(selection["choices"]))):
                    abort(400)
                if mode=="rest":
                    items = json.loads(review["items"])
                    if any(bool(items[k].get("restore")) != (month<fire_month(now))
                           for k in ids for r in items[k].get("changes",[]) if r[2]=="missed" and not r[5]):
                        abort(409)
                    blocked = over_budget([items[k] for k in ids],month,now)
                    if blocked is not None:
                        return response(overBudget=blocked)
                db.execute("UPDATE team_selection SET selected=? WHERE job=?", (json.dumps(ids),row["job"]))
            info = "已確認，等待公務機逐筆核對刪除" if mode in ("cleanup","rotation") else "已確認，等待公務機逐人登打"
            db.execute("UPDATE team SET state='confirmed', updated=?, info=?", (now,info))
            return response()

    @app.post("/task-entry/overtime/month", endpoint="console_ot_month")
    @app.post("/admin/overtime/month")
    def overtime_month():
        upload=request.headers.get("X-Notice-Upload")=="1"
        data = browser(8500000 if upload else 32768)
        if upload and data.get("action")!="noticeUpload":
            abort(400)
        if console_entry() and data.get("action") == "restartWorker":
            abort(403)
        month = data.get("month")
        if not isinstance(month,str) or not re.fullmatch(r"1\d\d-(?:0[1-9]|1[012])", month):
            abort(400)
        if data.get("action") == "restPlan":
            with transaction() as db:
                if not permitted(db.execute("SELECT * FROM access WHERE id=1").fetchone()):
                    abort(403)
                selected, files, folder = book_list(db, month)
                if selected != data.get("name") or selected not in files:
                    abort(409)
            raw = book_bytes(folder, selected)
            try:
                return response(plans=read_plan(raw, month))
            except Exception:
                abort(422)
        now = int(time.time())
        with transaction() as db:
            auth = db.execute("SELECT * FROM access WHERE id=1").fetchone()
            if not permitted(auth):
                abort(403)
            expire(db, now)
            row = db.execute("SELECT * FROM months WHERE month=?", (month,)).fetchone()
            action = data.get("action")
            if action in ("query","duty","verify","missing","review","rules","signed","selectedRest",
                          "noticeSearch","noticeUpload") and deployment_hold(db,storage()/"overtime"/"maintenance",now):
                abort(503)
            if action=="selectedRest":
                record=db.execute("SELECT names FROM officers WHERE id=1 AND updated>=?",(now-60,)).fetchone()
                if not record or data.get("confirmed") is not True or not row or row["job"]!=data.get("job"):
                    abort(409)
                command=interrupted_readback(db,row,data.get("ref"),json.loads(record[0]))
                if not command or len(command["teamDays"])!=data.get("count"):
                    abort(409)
                enqueue(db,command,now,secrets.token_hex(16))
                return response()
            if action in ("noticeEdit","noticeRemove"):
                return response(**manage_notice(db,row,data))
            if action in ("noticeUpload","noticeImage","noticeStatus","noticeSave",
                          "noticeSearch","noticeSearchStatus","noticeSheetSave"):
                nonce,_=session_info(auth)
                owner=hmac.digest(auth["secret"].encode(),nonce.encode(),"sha256")
                if action in ("noticeSearch","noticeSearchStatus","noticeSheetSave"):
                    return response(**search_notice_api(db,row,data,owner,now))
                return response(**manual_notice_api(db,row,data,owner,now))
            if action in ("books","selectBook","roster"):
                selected, files, folder = book_list(db, month)
                name = data.get("name")
                if action != "books":
                    if not isinstance(name, str) or name not in files:
                        abort(400)
                    try:
                        members = book_roster(book_bytes(folder, name), month)
                    except Exception:
                        abort(422)
                    if action == "roster":
                        return response(members=members)
                    active = team_row(db, now)
                    if ((row and row["state"] in ("queued","running")) or
                            (active and active["month"] == month and active["state"] in
                             ("queued","previewing","confirmed","writing"))):
                        abort(409)
                    if active and active["month"] == month and active["state"] == "ready" and name != selected:
                        db.execute("UPDATE team SET state='done',info='勤務表已切換，請重新預覽'")
                    selected = name
                    db.execute("INSERT OR REPLACE INTO books VALUES(?,?)", (month,name))
                return response(files=[dict(name=n,mtime=files[n]) for n in sorted(files)],
                                selected=selected if selected in files else "", mounted=BOOK_ROOT.is_dir())
            if action == "restartWorker":
                active = team_row(db, now)
                if active and active["state"] in ("previewing","writing"):
                    abort(409)
                record = db.execute("SELECT * FROM query_worker WHERE id=1").fetchone()
                if not record or record["updated"] < now-90:
                    abort(409)
                if not record["restart"]:
                    db.execute("UPDATE query_worker SET restart=? WHERE id=1", (secrets.token_hex(16),))
                return response()
            if action in ("leaders","schedule"):
                record = db.execute("SELECT names FROM officers WHERE id=1 AND updated>=?", (now-60,)).fetchone()
                names = json.loads(record[0]) if record else []
                if action == "schedule":
                    leader = data.get("leader")
                    if leader != "" and leader not in names:
                        abort(409)
                    db.execute("INSERT OR REPLACE INTO daily VALUES(1,?)", (leader,))
                config = db.execute("SELECT leader FROM daily WHERE id=1").fetchone()
                runner = db.execute("SELECT * FROM query_worker WHERE id=1").fetchone()
                worker = None
                if runner:
                    worker = dict(version=runner["version"],pid=runner["pid"],pending=bool(runner["restart"]),
                                  state=runner["state"] if runner["updated"]>=now-90 else "offline",
                                  target=worker_release().get("version",""))
                    if worker["state"]=="waiting":
                        if db.execute("SELECT 1 FROM months WHERE state='running'").fetchone():
                            worker["state"] = "busy"
                        elif names:
                            worker["state"] = "idle"
                    blocked = db.execute("SELECT version FROM query_blocked WHERE id=1").fetchone()
                    worker["blocked"] = blocked[0] if blocked else ""
                    fault = db.execute("SELECT * FROM query_faults ORDER BY id DESC LIMIT 1").fetchone()
                    if fault:
                        worker["diagnostic"] = dict(json.loads(fault["detail"]),at=fault["updated"])
                active = team_row(db, now)
                if worker and active and active["state"] in ("previewing","writing"):
                    worker["state"] = "busy"
                return response(leaders=names, daily=config[0] if config else "",worker=worker,
                                current_job=visible_job(row), teamStatus=team_status(db))
            if action == "read":
                if not row:
                    return response(state="empty", limits=hour_limits(db, month), annual=annual_rule(db, month))
                timing = db.execute("SELECT elapsed FROM timing WHERE month=?", (month,)).fetchone()
                result = safe_result(row)
                if row["state"] == "done" and not result:
                    return response(state="invalid", job=visible_job(row), result=None, limits=hour_limits(db, month), annual=annual_rule(db, month),
                                    info="舊查詢資料異常，已隱藏。值班台更新後請重新查詢全隊。")
                progress = _month_progress(db,month,row,now)
                public_reasons = {}
                if result:
                    public_reasons = _enrich_month_result(db,month,now,result,storage()/"overtime",app.logger)
                return response(state=row["state"], info=row["info"], stamp=row["stamp"],progress=progress,
                                seconds=timing[0] if timing else None,
                                job=row["job"], limits=hour_limits(db, month), annual=annual_rule(db, month), result=result,
                                canPreviewSaved=row["state"]=="cancelled" and correction_source(row),
                                publicReasons=public_reasons,
                                restReasons=day_reasons(db, month, result))
            if action == "travelReview":
                if not row or row["job"]!=data.get("job") or row["state"] in ("queued","running"):
                    abort(409)
                saved = safe_result(row)
                check_person(saved,data)
                travel_review(db,month,saved,data)
                return response()
            if action in ("restReason","publicReason"):
                if not row or row["job"]!=data.get("job") or row["state"] in ("queued","running"):
                    abort(409)
                saved = safe_result(row)
                check_person(saved,data)
                day_reasons(db,month,saved,data,public=action=="publicReason")
                return response()
            if action == "cancel":
                if not row or row["job"] != data.get("job") or row["state"] not in ("queued","running"):
                    abort(409)
                db.execute("UPDATE months SET state='cancelled',lease='',info='已取消' WHERE month=?", (month,))
                return response()
            if db.execute("SELECT 1 FROM query_worker WHERE state='paused'").fetchone():
                abort(409)
            if action not in ("query","duty","verify","missing","review","rules","signed"):
                abort(400)
            if row and (row["state"] in ("queued","running") or visible_job(row) != data.get("job")):
                abort(409)
            previous = safe_result(row)
            if action not in ("query", "rules") and not previous:
                abort(409)
            command = {"action":action, "month":month}
            if action == "query":
                record = db.execute("SELECT names FROM officers WHERE id=1 AND updated>=?", (now-60,)).fetchone()
                if not record or data.get("leader") not in json.loads(record[0]):
                    abort(409)
                command["leader"] = data["leader"]
                command["syncStats"] = True
            if action in ("verify","duty","review","signed"):
                index = data.get("index")
                if type(index) is not int or not 0 <= index < len(previous["people"]):
                    abort(400)
                if action in ("verify","duty") and previous["people"][index].get("role")=="分隊長":
                    abort(403)
                command["index"] = check_person(previous,data)
                if action=="signed":
                    if not attachment_target(previous["people"][index],data.get("day")):
                        abort(409)
                    command["day"]=data["day"]
            if action == "rules":
                rule = data.get("rule")
                if (not isinstance(rule, dict) or set(rule) != {"member","officer","extra","monthly"}
                        or any(type(x) is not int for x in rule.values())
                        or not 0 <= rule["monthly"] <= 31 or not 0 <= rule["extra"] <= 24
                        or not all(1 <= rule[k] <= 24 for k in ("member", "officer"))):
                    abort(400)
                if db.execute("SELECT 1 FROM months WHERE month LIKE ? AND state IN ('queued','running')",
                              (month[:3]+"-%",)).fetchone():
                    abort(409)
                if "limits" in data:
                    limits = data["limits"]
                    thresholds = {"leaveDays":31,"publicMin":24,"dailyCredit":24,"compCredit":24,"officeCredit":24}
                    if (not isinstance(limits,dict) or not {"duty","overtime"}<=set(limits)
                            or set(limits)-{"duty","overtime"}-set(thresholds)
                            or any(x is not None and (type(x) not in (int,float) or not 0<=x<=744)
                                   for x in (limits["duty"],limits["overtime"]))
                            or any(type(limits[k]) is not int or not 1<=limits[k]<=cap
                                   for k,cap in thresholds.items() if k in limits)):
                        abort(400)
                    for k,x in hour_limits(db,month).items():
                        if k in thresholds:
                            limits.setdefault(k,x)
                    db.execute("INSERT OR REPLACE INTO hour_limits VALUES(?,?)",(month[:3],json.dumps(limits)))
                    if previous and previous["rule"]==rule and annual_rule(db,month)==rule:
                        return response(saved=True)
                if not previous:
                    apply_annual_rule(db, month, rule, now)
                    return response(saved=True)
                command["rule"] = rule
            if action == "review":
                days = calendar.monthrange(int(month[:3])+1911, int(month[-2:]))[1]
                moves = data.get("moves")
                if not isinstance(moves,list) or len(moves)>64:
                    abort(400)
                for move in moves:
                    if (not isinstance(move,list) or len(move)!=4 or any(type(x) is not int for x in move[:3])
                            or not 1 <= move[0] < move[1] <= days or not 1 <= move[2] <= 24
                            or not isinstance(move[3],str) or len(move[3])>80):
                        abort(400)
                if "restDay" in data:
                    day = data["restDay"]
                    reason = day_reasons(db,month,previous).get(str(index),{}).get(str(day))
                    if not reason or reason!=data.get("reason"):
                        abort(409)
                command["moves"] = moves
            job = secrets.token_hex(16)
            enqueue(db, command, now, job)
            return response(job=job, state="queued")

    @app.post("/api/sinposmart/overtime")
    def overtime_worker():
        if not gui_authorized():
            abort(403)
        data = body(1048576)
        now = int(time.time())
        with transaction() as db:
            expire(db, now)
            team = team_row(db, now)
            hold=deployment_hold(db,storage()/"overtime"/"maintenance",now)
            if hold and data.get("action")=="claim":
                return response(task=None)
            if data.get("action")=="noticeSearchResult":
                notice_search_result(db,data,now)
                return response()
            if data.get("action") in ("ocrChunk","ocrResult"):
                token,lease=data.get("token"),data.get("lease")
                if not isinstance(token,str) or not isinstance(lease,str) or not lease:
                    abort(400)
                image=db.execute("SELECT * FROM notice_images WHERE token=? AND lease=? AND state='running' "
                                 "AND saved=0 AND created>=?",(token,lease,now-180)).fetchone()
                if not image:
                    abort(409)
                if data["action"]=="ocrChunk":
                    offset=data.get("offset")
                    if type(offset) is not int or not 0<=offset<len(image["raw"]):
                        abort(400)
                    return response(size=len(image["raw"]),chunk=base64.b64encode(image["raw"][offset:offset+524288]).decode())
                fields=data.get("fields")
                if (not isinstance(fields,dict) or set(fields)-{"day","title","leave","hours"}
                        or ("day" in fields and (type(fields["day"]) is not int or not 1<=fields["day"]<=31))
                        or ("title" in fields and (not isinstance(fields["title"],str) or len(fields["title"])>160))
                        or ("leave" in fields and not notice_span(fields["leave"]))
                        or ("hours" in fields and (not isinstance(fields["hours"],list) or len(fields["hours"])>12
                            or not all(notice_span(s) for s in fields["hours"])))):
                    abort(400)
                db.execute("UPDATE notice_images SET state=?,lease='',fields=? WHERE token=?",
                           ("ready" if fields else "manual",json.dumps(fields),token))
                return response()
            if data.get("action") == "worker":
                pid, version, state = (data.get(k) for k in ("pid","version","state"))
                if (type(pid) is not int or not 0 <= pid <= 4294967295
                        or (pid==0 and state not in ("paused","failed")) or not isinstance(version,str)
                        or not re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}",version)
                        or state not in ("idle","busy","waiting","failed","updating","paused")):
                    abort(400)
                blocked = data.get("blocked","")
                if not isinstance(blocked,str) or (blocked and not re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}",blocked)):
                    abort(400)
                db.execute("INSERT OR REPLACE INTO query_blocked VALUES(1,?)",(blocked,))
                detail = data.get("diagnostic")
                if detail is not None:
                    if (not isinstance(detail,dict)
                            or set(detail)!={"stage","number","reason","version","failures","rollback","event"}
                            or detail["stage"] not in ("claim","fetch","driver","login","base","sheet","members",
                                                       "statistics","portal","notice","finish","startup")
                            or detail["reason"] not in ("startup","timeout","exit")
                            or type(detail["failures"]) is not int or not 1<=detail["failures"]<=3
                            or type(detail["rollback"]) is not bool
                            or not isinstance(detail["event"],str) or not re.fullmatch("[0-9a-f]{16}",detail["event"])
                            or not isinstance(detail["number"],str) or not re.fullmatch("(?:[1-9][0-9]{0,2})?",detail["number"])
                            or not isinstance(detail["version"],str)
                            or not re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}",detail["version"])):
                        abort(400)
                    encoded = json.dumps(detail,sort_keys=True)
                    prior = db.execute("SELECT detail FROM query_faults ORDER BY id DESC LIMIT 1").fetchone()
                    if not prior or prior[0]!=encoded:
                        db.execute("INSERT INTO query_faults(updated,detail) VALUES(?,?)",(now,encoded))
                old = db.execute("SELECT * FROM query_worker WHERE id=1").fetchone()
                restart = old["restart"] if old else ""
                if restart and restart == data.get("seen"):
                    restart = ""
                db.execute("INSERT OR REPLACE INTO query_worker VALUES(1,?,?,?,?,?)",
                           (pid,version,state,now,restart))
                if (hold or (team and team["state"] in ("previewing","writing"))
                        or db.execute("SELECT 1 FROM months WHERE state='running'").fetchone()):
                    return response(restart="",release={})
                return response(restart=restart,release=worker_release())
            if data.get("action") == "claim":
                channel = data.get("channel","legacy")
                if channel not in ("desk","query","legacy","independent"):
                    abort(400)
                independent = channel=="independent"
                if independent:
                    if (data.get("team") or data.get("cleanup") or data.get("directReview")) and not (
                            data.get("teamWriter") is True and data.get("team") is True
                            and data.get("directReview") is True and data.get("cleanup") is True
                            and isinstance(data.get("version"),str) and data["version"]>="2026.12.13.2302"):
                        abort(400)
                    runner = db.execute("SELECT * FROM query_worker WHERE id=1").fetchone()
                    if (not runner or runner["updated"]<now-90 or runner["restart"]
                            or runner["state"] not in ("waiting","idle","busy")
                            or runner["pid"]!=data.get("pid") or runner["version"]!=data.get("version")):
                        return response(task=None)
                if channel == "legacy" and db.execute("SELECT 1 FROM query_worker").fetchone():
                    return response(task=None)
                names = data.get("leaders", [])
                if (not isinstance(names,list) or len(names)>40 or any(
                        not isinstance(n,str) or not re.fullmatch(r"[\u3400-\u9fffA-Za-z·・]{1,20}",n) for n in names)
                        or len(set(names))!=len(names)):
                    abort(400)
                if names or not independent:
                    db.execute("INSERT OR REPLACE INTO officers VALUES(1,?,?)", (json.dumps(names),now))
                if db.execute("SELECT 1 FROM months WHERE state='running'").fetchone():
                    return response(task=None)
                if team and team["state"] in ("previewing","writing"):
                    return response(task=None)
                if (independent and data.get("noticeSearch") is True and not (team and team["state"] in ("queued","confirmed"))
                        and not db.execute("SELECT 1 FROM months WHERE state='queued'").fetchone()):
                    job=db.execute("SELECT * FROM notice_search WHERE state='queued' AND created>=? "
                                   "ORDER BY created LIMIT 1",(now-180,)).fetchone()
                    if job:
                        lease=secrets.token_hex(24)
                        db.execute("UPDATE notice_search SET state='running',lease=? WHERE token=?",(lease,job["token"]))
                        return response(task=None,noticeSearch=dict(token=job["token"],lease=lease,month=job["month"],
                                        months=json.loads(job["months"]),keyword=job["keyword"]))
                if (independent and data.get("noticeOcr") is True and not (team and team["state"] in ("queued","confirmed"))
                        and not db.execute("SELECT 1 FROM months WHERE state='queued'").fetchone()):
                    image=db.execute("SELECT token,month FROM notice_images WHERE state='queued' AND created>=? "
                                     "ORDER BY created LIMIT 1",(now-180,)).fetchone()
                    if image:
                        lease=secrets.token_hex(24)
                        db.execute("UPDATE notice_images SET state='running',lease=? WHERE token=?",(lease,image["token"]))
                        return response(task=None,noticeOcr=dict(token=image["token"],lease=lease,month=image["month"]))
                if independent and data.get("staffSupport") and not (team and team["state"] in ("queued","confirmed")):
                    binding = bind_current(db,data,now)
                    if binding:
                        return response(task=None,bind=binding)
                mounted = BOOK_ROOT.is_dir() or bool(db.execute("SELECT 1 FROM books LIMIT 1").fetchone())
                if mounted and data.get("books") is not True:
                    return response(task=None)
                if team and team["state"] in ("queued","confirmed"):
                    managed = team["mode"] in ("initial","rest","rotation")
                    if channel=="query" or (independent and (not managed or data.get("team") is not True)):
                        return response(task=None)
                    if managed and not independent and db.execute("SELECT 1 FROM query_worker").fetchone():
                        return response(task=None)
                if data.get("team") is True and team and team["state"] in ("queued","confirmed"):
                    direct = team["mode"] in ("rest","rotation")
                    if direct and (channel not in ("desk","independent") or data.get("directReview") is not True or not mounted):
                        return response(task=None)
                    cleanup = team["mode"] in ("cleanup","rotation")
                    if team["leader"] not in names or (cleanup and data.get("cleanup") is not True):
                        return response(task=None)
                    preview = team["state"] == "queued"
                    extra = dict(nasBook=mounted)
                    manual = team["mode"]=="manual"
                    if manual and (channel!="desk" or data.get("manualExcel") is not True or not mounted):
                        return response(task=None)
                    if team["mode"] in ("manual","correct","rest"):
                        prior = db.execute("SELECT * FROM months WHERE month=?", (team["month"],)).fetchone()
                        saved = safe_result(prior) if prior else None
                        if prior and prior["result"] and not saved:
                            return response(task=None)
                        extra["protected"] = {p["name"]:sorted({d for a,b,*_ in p["moves"] for d in (a,b)})
                                              for p in (saved or {}).get("people",[]) if p["moves"]}
                    if (direct or cleanup or manual) and not preview:
                        selection = db.execute("SELECT selected FROM team_selection WHERE id=1 AND job=?", (team["job"],)).fetchone()
                        if not selection or not selection[0]:
                            abort(409)
                        extra["selected"] = json.loads(selection[0])
                        if direct:
                            review = db.execute("SELECT * FROM team_review WHERE job=?",(team["job"],)).fetchone()
                            if not review_current(db, team["month"], review):
                                db.execute("UPDATE team SET state='failed',info='總表已變動，請重新預覽'")
                                return response(task=None)
                            items = json.loads(review["items"])
                            extra["review"] = [items[k] for k in extra["selected"]]
                            extra["digest"] = review["digest"]
                            if team["mode"]=="rest":
                                source = storage() / "overtime" / "rest_sheet.txt"
                                if source.is_file():
                                    extra["restSheet"] = source.read_text("utf-8-sig").strip()
                                    extra["restEdges"] = rest_edges(db,team["month"])
                                    extra["rule"] = annual_rule(db,team["month"])
                    lease = secrets.token_hex(24)
                    db.execute("UPDATE team SET state=?,lease=?,updated=?,info=?",
                               ("previewing" if preview else "writing", lease, now,
                                "公務機正在預覽" if preview else "公務機正在核對刪除" if cleanup else "公務機正在逐人登打"))
                    return response(task=dict(action="preview" if preview else "confirm", lease=lease, **extra,
                                              **{k:team[k] for k in ("job","month","leader","mode")}))
                if channel=="desk":
                    return response(task=None)
                row = db.execute("SELECT * FROM months WHERE state='queued' ORDER BY updated LIMIT 1").fetchone()
                if independent and row:
                    queued = json.loads(row["command"])
                    if queued["action"]=="query" and queued.get("leader") not in names:
                        row = None
                if not row and independent and data.get("personDuty") is True:
                    row = claim_readback(db,storage()/"overtime"/"maintenance",now,names,runner["version"])
                if not row and data.get("completedList") is True:
                    row = claim_person_checks(db, now)
                if not row and data.get("daily") is True and not db.execute(
                        "SELECT 1 FROM months WHERE state='queued'").fetchone():
                    row = schedule_query(db, now, names)
                if not row:
                    return response(task=None)
                if json.loads(row["command"])["action"]=="duty" and (
                        channel not in ("query","independent") or data.get("personDuty") is not True):
                    return response(task=None)
                if json.loads(row["command"]).get("teamDays") and not data.get("teamRefresh"):
                    return response(task=None)
                if json.loads(row["command"])["action"] == "query":
                    db.execute("INSERT INTO timing(month,started) VALUES(?,?) ON CONFLICT(month) "
                               "DO UPDATE SET started=excluded.started", (row["month"], now))
                lease = secrets.token_hex(24)
                db.execute("UPDATE months SET state='running',updated=?,lease=?,info='公務機查核中' WHERE month=?",
                           (now,lease,row["month"]))
                db.execute("INSERT OR REPLACE INTO query_progress VALUES(?,?,?,?,?,0,0,'')",
                           (row["month"],row["job"],now,now,"claimed"))
                command = json.loads(row["command"])
                command.setdefault("rule", annual_rule(db, row["month"]))
                if command["action"] in ("query","restSheet") and not command.get("teamDays"):
                    command["readCalendar"] = command["action"]=="query"
                    source = storage() / "overtime" / "rest_sheet.txt"
                    if source.is_file():
                        key = source.read_text("utf-8-sig").strip()
                        if re.fullmatch(r"[\w-]{20,128}",key):
                            command["restSheet"] = key
                            command["restEdges"] = rest_edges(db,row["month"])
                return response(task=dict(command, job=row["job"], lease=lease, nasBook=mounted,
                                          previous=safe_result(row)))
            job, lease = data.get("job"), data.get("lease")
            if not isinstance(job,str) or not isinstance(lease,str) or not lease:
                abort(400)
            if data.get("action") == "book":
                if team and team["job"] == job and team["lease"] == lease and team["state"] in ("previewing","writing"):
                    month = team["month"]
                else:
                    item = db.execute("SELECT month,command FROM months WHERE job=? AND lease=? AND state='running'",
                                      (job,lease)).fetchone()
                    if not item or json.loads(item["command"])["action"] not in ("query","duty","verify","missing","restSheet"):
                        abort(409)
                    month = item["month"]
                name, files, folder = book_list(db, month)
                if name not in files:
                    abort(409)
                raw = book_bytes(folder, name)
                offset = data.get("offset")
                if type(offset) is not int or not 0 <= offset < len(raw):
                    abort(400)
                if not offset:
                    try:
                        book_roster(raw, month)
                    except Exception:
                        abort(422)
                return response(size=len(raw), digest=hashlib.sha256(raw).hexdigest(),
                                chunk=base64.b64encode(raw[offset:offset+786432]).decode())
            if team and team["job"] == job:
                if team["state"] not in ("previewing","writing") or team["lease"] != lease:
                    abort(409)
                if data["action"]=="failed":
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
                    ready = team["state"] == "previewing" and data.get("ready") is True
                    if ready and team["mode"] in ("cleanup","manual"):
                        choices = data.get("choices")
                        if (not isinstance(choices,dict) or not choices or len(choices)>1240 or any(
                                not re.fullmatch("[0-9a-f]{32}",k) or not isinstance(label,str)
                                or not 1 <= len(label) <= 120 or re.search(r"[a-z][1289]\d{8}|tyfd\d+",label,re.I)
                                for k,label in choices.items())):
                            abort(400)
                        db.execute("INSERT OR REPLACE INTO team_selection VALUES(1,?,?,NULL)",
                                   (job,json.dumps(choices,ensure_ascii=False)))
                    if team["state"]=="writing" and team["mode"] in ("rest","rotation"):
                        review = db.execute("SELECT * FROM team_review WHERE job=?",(job,)).fetchone()
                        prior = db.execute("SELECT * FROM months WHERE month=?",(team["month"],)).fetchone()
                        if review:
                            items = json.loads(review["items"])
                            ids = json.loads(db.execute("SELECT selected FROM team_selection WHERE job=?",(job,)).fetchone()[0])
                            log_corrections(db,team,[items[k] for k in ids],data.get("verified",[]),now)
                        if review and correction_source(prior) and prior["job"]==review["source"]:
                            days = [[items[k]["no"],items[k]["name"],items[k]["day"]] for k in ids]
                            enqueue(db,dict(action="query",month=team["month"],leader=team["leader"],teamDays=days),
                                    now,secrets.token_hex(16))
                            text += "\n網站正在更新勾選日期，請以查詢完成後的總表為準。"
                        else:
                            text += "\n總表已有其他任務，未覆蓋，請重查。"
                    db.execute("UPDATE team SET state=?,updated=?,lease='',info=?",
                               ("ready" if ready else "done", now,text))
                else:
                    abort(400)
                return response()
            row = db.execute("SELECT * FROM months WHERE job=? AND lease=? AND state='running'",(job,lease)).fetchone()
            if not row:
                abort(409)
            phase = data.get("action")
            if phase in ("progress","failed"):
                messages = {"fetch":"取得 Excel 勤務表","driver":"啟動背景瀏覽器","login":"登入勤務系統",
                            "members":"核對人員明細","finish":"彙整查核結果","stuck":"進度停滯超過 3 分鐘，請查看超勤 Worker 狀態",
                            "notice":"核對公假電子通報與訓練工時","book":"NAS 勤務表無法讀取或月份不符，請重新選檔","base":"查詢勤務基準表及個人明細","statistics":"核對停休統計",
                            "sheet":"讀取勤務表排休","portal":"自動登入並查核本人差勤核准單",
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
                                    "oa_saved":"無法讀取唯一的本人入口網帳號","duty_credentials":"勤務系統明確拒絕帳號或密碼",
                                    "duty_login":"勤務登入未完成，未確認是帳密錯誤"})
                    match = re.fullmatch(r"base_([a-z]+)((?:_[0-9]{1,3}){6})?",code)
                    reasons = {"open":"無法開啟勤務基準表","month":"無法確認基準表月份",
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
            elif phase == "done":
                result = data.get("result")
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
                if json.loads(row["command"])["action"] == "query":
                    db.execute("UPDATE timing SET elapsed=max(0,?-started) WHERE month=?", (now,row["month"]))
                command = json.loads(row["command"])
                expected = command.get("rule") or annual_rule(db, row["month"])
                if expected and result["rule"] != expected:
                    db.execute("UPDATE months SET updated=?,state='failed',lease='',info=? WHERE job=?",
                               (now, "年度規則不符，請確認值班台版本後重查", job))
                    return response(), 409
                info = "每日更新完成" if command.get("scheduled") else "核對完成"
                if command["action"]=="restSheet":
                    original = safe_result(row)
                    if not original or len(result["people"])!=len(original["people"]):
                        abort(409)
                    for prior,fresh in zip(original["people"],result["people"]):
                        if (prior["name"],prior.get("personId"),prior["number"])!=(fresh["name"],fresh.get("personId"),fresh["number"]):
                            abort(409)
                        for k in ("rest_sheet","rest_changes","gaps","capacity","notes","summary","reports"):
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
                        db.execute("UPDATE months SET state='failed',lease='',info='人員不符，已保留原資料' WHERE job=?", (job,))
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
                if command.get("targets"):
                    info = "指定人員補查完成"
                    group = [p for p in result["people"] if [p.get("personId",str(p["number"])),p["name"]] in command["targets"]]
                    if len(group) != len(command["targets"]) or any(
                            p["pending"] or any(w.startswith("本人補查") for w in p["warnings"]) for p in group):
                        info = "指定人員補查仍有未確認項目，請查看人員明細"
                    db.execute("UPDATE person_checks SET state='finished' WHERE job=?", (job,))
                if command["action"] == "rules" and not command.get("refresh"):
                    apply_annual_rule(db, row["month"], command["rule"], now)
                    info = "全隊年度規則已儲存，其他有效月份依序重算"
                if any(not p["number"] for p in result["people"]):
                    info += "，部分或全部人員未比對 Excel"
                if any(p["pending"] for p in result["people"]):
                    info += "，仍有停休待查"
                if command["action"] in ("query","duty","verify","missing"):
                    keep_public_notice(safe_result(row),result)
                compare_corrections(db,result,command,now)
                db.execute("UPDATE months SET result=?,stamp=?,updated=?,state='done',lease='',info=? WHERE job=?",
                           (json.dumps(result,ensure_ascii=False),now,now,info,job))
            else:
                abort(400)
            return response()


def visible_job(row):
    if not row:
        return None
    if row["state"] == "done" and safe_result(row) is None:
        return "hidden-" + row["job"]
    return row["job"]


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


def team_status(db):
    row = db.execute("SELECT t.job,t.month,t.mode,t.state,t.updated,t.info,s.selected FROM team t "
                     "LEFT JOIN team_selection s ON s.job=t.job WHERE t.id=1").fetchone()
    if not row:
        return None
    can_read=bool(row["state"]=="failed" and row["mode"]=="rest" and row["selected"] and
                  db.execute("SELECT 1 FROM team_review r JOIN months m ON r.source=m.job AND m.month=? "
                             "WHERE r.job=? AND m.state IN ('done','cancelled')",(row["month"],row["job"])).fetchone())
    return dict(ref=hashlib.sha256(row["job"].encode()).hexdigest()[:16], month=row["month"], mode=row["mode"], state=row["state"], updated=row["updated"],canReadback=can_read,
                count=len(json.loads(row["selected"] or "[]")), info=row["info"])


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
                saved = db.execute("SELECT digest FROM travel_review WHERE month=? AND number=? AND name=? AND day=?",key).fetchone()
                confirmed = bool(saved and saved[0]==token)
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
        if len(run)<minimum or not any(r[2] for r in run):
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
            if "⊙" in top:
                flag(out["errors"],d,"內勤連休不可夾月輪休")
                continue
            if uncertain or red is None:
                continue
            registered = [r for r in person["details"].get(str(d),[]) if len(r)>=3 and str(r[0]).startswith("連休")]
            if kind and kind!="公" and registered and sum(int(r[2]) for r in registered if str(r[2]).isdigit())!=8:
                flag(out["errors"],d,"內勤連休應登8小時")
            if top=="連○" and d not in red and any(r[2]=="公" for r in run):
                flag(out["pending"],d,"非紅字連休，請核對訓練指定輪休")
                continue
            if kind=="公" and ("公" in top or "□" in top):
                # Training hours remain subject to the notice check.
                continue
            expected = "連○" if d in red else "連"+kind if kind else ""
            if not expected:
                flag(out["errors"],d,"內勤上班日缺假別")
            elif top!=expected:
                flag(out["errors"],d,"內勤應登"+expected)
            if d not in red and kind:
                if not raw:
                    flag(out["pending"],d,"內勤差勤假別待查")
                elif kind=="補" and raw!="補8":
                    flag(out["errors"],d,"內勤補休應請8小時")
                elif kind!="補" and raw not in (kind,kind+"8"):
                    flag(out["errors"],d,"內勤應請8小時")
        if not uncertain and red is not None and not out["errors"].keys() & {r[0].day for r in local}:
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
            if re.search(r"[公□]\d",top) or top in ("公","連公"):
                recognized = 8 if top in ("公","連公") else sum(map(int,re.findall(r"[公□](\d+)",top)))
                refs = p.get("notices",{}).get(str(i+1),[])
                approved = approved_public_hours(refs)
                if len(refs)==1 and refs[0].get("manual"):
                    approved = sum(b-a for a,b in map(notice_span,refs[0]["hours"]))
                if (approved if approved is not None else recognized) < max(8,public_min):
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
                               re.search(r"[△補]\d+休",top) or kind=="補" and raw=="補8" and top!="連補")
            elif re.match(r"[補△]\d",raw):
                kind,partial = raw[0],True
            if not kind and top not in ("○","⊙","連○","連⊙"):
                finish()
            elif run or kind or top=="連○":
                reason = p.get("publicReasons",{}).get(str(i+1),"") if top=="連公" else ""
                reason = reason or next((str(r[3]).strip() for r in public if len(r)>3 and r[3]),"")
                run.append((date,top,kind,partial,reason,raw))
    finish()
    for day,top in enumerate(person["top"],1):
        if "連" in top and day not in out["days"]:
            edge = (day<minimum and previous is None) or (day>len(person["top"])-minimum+1 and following is None)
            flag(out["pending"] if edge else out["errors"],day,
                 "連休跨月資料待查" if edge else "連休不在連續請假區間")
    return out


def attach_office(db, result, month, calendar_file):
    y,m = map(int,month.split("-"))
    first = datetime(y+1911,m,1)
    def adjacent(date):
        key = f"{date.year-1911}-{date.month:02}"
        saved = safe_result(db.execute("SELECT month,result FROM months WHERE month=?",(key,)).fetchone())
        if saved:
            attach_manual_notices(db,saved)
            for index,reasons in day_reasons(db,key,saved,public=True).items():
                saved["people"][int(index)]["publicReasons"] = reasons
        members = {}
        for p in saved["people"] if saved else []:
            identity = staff_key(p)
            if identity and p.get("personId"):
                members[identity] = p if identity not in members else None
        return members
    previous = first-timedelta(days=1)
    before = adjacent(previous)
    if f"{previous.year-1911:03}-{previous.month:02}" < fire_month(time.time()):
        for p in result["people"]:
            prior = before.get(staff_key(p))
            if prior:
                returned = [(r[4],r[3],len(r[1])) for r in p.get("rest_changes",[]) if r[2]=="return"]
                pending = []
                for r in prior.get("rest_changes",[]):
                    if r[2]!="missed" or r[5]:
                        continue
                    match = (r[4],r[3],len(r[1]))
                    if match in returned:
                        returned.remove(match)
                    else:
                        pending.append(r)
                if pending:
                    p["priorRest"] = pending
    after = adjacent(first+timedelta(days=31))
    red = result.get("redDays") or None
    source = "輪休基準表"
    if not red:
        try:
            red = json.loads(calendar_file.read_text("utf8")).get(month)
        except (OSError,ValueError,AttributeError):
            red = None
        source = "人事行政總處辦公日曆" if red else "待查"
    limits = hour_limits(db,month)
    reasons = day_reasons(db,month,result,public=True)
    for index,p in enumerate(result["people"]):
        key = staff_key(p)
        person = dict(p,publicReasons=reasons.get(str(index),{}))
        info = office_leave(person,month,red,before.get(key),after.get(key),
                            limits.get("leaveDays",7),limits.get("publicMin",8))
        if any(info.values()):
            info["approvedHours"] = {day:approved_public_hours(refs)
                                     for day,refs in p.get("notices",{}).items() if int(day) in info["days"]}
            p["office"] = dict(info,source=source)
    return reasons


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
    red = result.get("redDays",[])
    if not isinstance(red,list) or any(type(d)!=int or not 1<=d<=days for d in red) or red!=sorted(set(red)):
        return False
    return all(isinstance(p,dict) and (set(p) - {"attendance_checked","personId","hourly_leave","duty_slots","rest_changes","rest_sheet","public_leave","notices","duty_hours","overtime_hours","basic_hours"} | {"active"}) == allowed and isinstance(p["name"],str)
               and re.fullmatch(r"[\u3400-\u9fff\U00020000-\U000323afA-Za-z·・]{1,30}", p["name"])
               and re.search(r"[\u3400-\u9fff\U00020000-\U000323af]", p["name"])
               and all(p.get(k) is None or (type(p[k]) in (int,float) and -999<=p[k]<=999)
                       for k in ("duty_hours","overtime_hours"))
               and (p.get("basic_hours") is None or (type(p["basic_hours"]) is int and 0<=p["basic_hours"]<=744))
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
