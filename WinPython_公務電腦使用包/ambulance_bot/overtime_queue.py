"""Manage monthly job scheduling, annual-hour rules, leases and interrupted readbacks."""

from datetime import datetime, timedelta, timezone
import hashlib
import calendar
import json
import re
import secrets
import sqlite3

from flask import request

from .overtime_corrections import correction_source
from .overtime_rules import safe_result


TEAM_ACK_TIMEOUT = "公務機未確認接收校正資料，已停止。請先回查，勿重送"


def close_status(db, month):
    return db.execute("SELECT * FROM month_close WHERE month=?", (month,)).fetchone()


def month_locked(db, month):
    return bool(db.execute("SELECT 1 FROM month_close WHERE month=? AND state IN ('queued','running','closed')",
                           (month,)).fetchone())


def claim_close(db, now, names):
    row = db.execute("SELECT * FROM month_close WHERE state='queued' ORDER BY updated LIMIT 1").fetchone()
    if not row or row["leader"] not in names:
        return None
    lease = secrets.token_hex(24)
    db.execute("UPDATE month_close SET state='running',updated=?,lease=?,info='正在下載兩份原檔' WHERE job=?",
               (now, lease, row["job"]))
    people = json.loads(row["snapshot"])["result"]["people"]
    fields = ("name","role","top","workdays","rest_total","duty_hours","overtime_hours")
    return dict(job=row["job"], lease=lease, month=row["month"], leader=row["leader"],
                people=[{k:p[k] for k in fields} for p in people], notes=json.loads(row["notes"]))


def due_months(now):
    local = datetime.fromtimestamp(now, timezone(timedelta(hours=8)))
    if local.hour < 2:
        return []
    # A single civil-day dispatch, even when the service polls again at 08:00.
    run_day = local.date().isoformat()
    local = local.replace(hour=2)-timedelta(hours=8)
    dates = [local]
    if local.day <= 5:
        dates.append(local.replace(day=1)-timedelta(days=1))
    return [(run_day, f"{d.year-1911:03}-{d.month:02}") for d in dates]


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
             "reread":"已送出，統計表已重新讀取",
             "mismatch":"提示日期不符，未確認同步"}.get(str(state),"結果待核對，請勿重送")
    return f"停休同步 {prefix}01～{end} · {label}"


def schedule_query(db, now, names):
    config = db.execute("SELECT leader FROM daily WHERE id=1").fetchone()
    if not config or config[0] not in names:
        return None
    for day, month in due_months(now):
        if month_locked(db, month):
            continue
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
    if (month_locked(db,month) or request_row["expires"] < now or not previous or not targets or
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
    limits=json.loads(row[0]) if row else {}
    # The stored overtime value is always the annual default. Consumers use the selected month.
    overrides=limits.pop("monthlyOvertime",{})
    if overrides:
        default=limits.get("overtime")
        limits.update(annualOvertime=default,monthlyOvertime=overrides,
                      overtime=overrides.get(month[-2:],default))
    return limits


def annual_rule(db, month):
    saved = db.execute("SELECT rule FROM annual_rules WHERE year=?", (month[:3],)).fetchone()
    return json.loads(saved[0]) if saved else None


def apply_annual_rule(db, month, rule, now):
    db.execute("INSERT OR REPLACE INTO annual_rules VALUES(?,?)", (month[:3], json.dumps(rule)))
    rows = db.execute("SELECT * FROM months WHERE month LIKE ? AND month<>?",
                      (month[:3]+"-%", month)).fetchall()
    for other in rows:
        if month_locked(db,other["month"]):
            continue
        if other["state"] in ("queued", "running") or not safe_result(other):
            continue
        enqueue(db, dict(action="rules", month=other["month"], refresh=True), now, secrets.token_hex(16))


def attachment_target(person,day):
    if type(day)!=int or not 1<=day<=31:
        return False
    refs = person.get("notices",{}).get(str(day),[])
    return (len(refs)==1 and refs[0].get("state")=="工時待確認" and not refs[0].get("hours")
            and bool(refs[0].get("source")) and any("公假" in e[0] for e in person["details"].get(str(day),[])))


def deployment_hold(db,folder,now,*,signal_ready=True):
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
    if not signal_ready:
        return True
    active=(db.execute("SELECT 1 FROM month_close WHERE state IN ('queued','running')").fetchone()
             or db.execute("SELECT 1 FROM team WHERE state IN ('previewing','writing')").fetchone()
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
    if (not team or team["state"]!="failed" or team["mode"] not in ("rest","revision") or team["lease"]
            or team["month"]!=prior["month"] or team["leader"] not in names
            or hashlib.sha256(team["job"].encode()).hexdigest()[:16]!=ref
            or team["info"] not in ("逾時，請先回查，勿重送","超勤 Worker 中斷，請先回查，勿重送",TEAM_ACK_TIMEOUT)):
        return None
    review=db.execute("SELECT items FROM team_review WHERE job=? AND source=?",
                      (team["job"],prior["job"])).fetchone()
    chosen=db.execute("SELECT selected FROM team_selection WHERE job=?",(team["job"],)).fetchone()
    result=safe_result(prior)
    if not review or not chosen or not chosen[0] or not result:
        return None
    try:
        items,keys=json.loads(review[0]),json.loads(chosen[0])
    except (ValueError,TypeError):
        return None
    smart=team["mode"]=="revision"
    if smart and isinstance(items,dict):
        items=items.get("items")
    if (not isinstance(items,dict) or not isinstance(keys,list) or not keys
            or any(not isinstance(k,str) for k in keys) or len(set(keys))!=len(keys)):
        return None
    days=[]
    board=[]
    named=set()
    seen=set()
    for key in keys:
        item=items.get(key)
        if not isinstance(item,dict):
            return None
        kind=item.get("kind") if smart else "rest"
        no,name,day=item.get("no"),item.get("name"),item.get("day")
        if (kind not in ("rest","rotation","schedule","revision") or not isinstance(name,str)
                or not name or type(no)!=int or type(day)!=int or (name,day) in seen):
            return None
        seen.add((name,day))
        matches=[p for p in result["people"] if p["name"]==name]
        if len(matches)!=1 or str(matches[0]["number"])!=str(no) or not 1<=day<=len(matches[0]["top"]):
            return None
        person=matches[0]
        # A preplan row carries a name and number, never an account. Require a
        # unique, identified member of the exact reviewed monthly snapshot.
        if kind=="revision":
            if (not person.get("personId") or item.get("top")!=person["top"][day-1]
                    or person["lower"][day-1].strip()):
                return None
        elif item.get("byName"):
            from .overtime_corrections import correction_keys
            if (kind!="rest" or item.get("personId") or person.get("personId")!=""
                    or (name,"") not in correction_keys(result["people"])):
                return None
            named.add(name)
        elif not item.get("personId") or item["personId"]!=person.get("personId"):
            return None
        days.append([no,name,day])
        if kind in ("schedule","revision"):
            board.append([name,day,kind])
    command=dict(action="query",month=team["month"],leader=team["leader"],teamDays=days,recoveryRef=ref)
    if board:
        command.update(scheduleRefresh=True,smartBoard=board)
    if named:
        command["restNames"]=sorted(named)
    return command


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
        if not result or month_locked(db,prior["month"]) or db.execute("PRAGMA quick_check").fetchone()[0]!="ok":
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
        elif request["action"]=="restInspect":
            if (set(request)!={"action","source","version","expires","number","days"}
                    or prior["state"]!="done" or version<"2026.12.20.0045"
                    or not re.fullmatch(r"20[0-9]{2}[.][0-9]{2}[.][0-9]{2}[.][0-9]{4}",version)
                    or not re.fullmatch(r"[1-9][0-9]{0,2}",request["number"])):
                return None
            index, = [i for i,p in enumerate(result["people"]) if str(p["number"])==request["number"]]
            person = result["people"][index]
            days = request["days"]
            if (not person.get("personId") or person["role"]=="分隊長"
                    or sum(p["name"]==person["name"] for p in result["people"])!=1
                    or not isinstance(days,list) or not 1<=len(days)<=2
                    or any(type(day)!=int or not 1<=day<=len(person["top"]) for day in days)
                    or len(set(days))!=len(days)):
                return None
            command.update(action="restInspect",index=index,days=days)
        elif request["action"]=="excelOnly":
            if (set(request)!={"source","action","version","expires","stamp","book","digest"}
                    or prior["state"]!="done" or type(request["stamp"]) is not int or request["stamp"]!=prior["stamp"]
                    or not isinstance(request["book"],str) or not isinstance(request["digest"],str)
                    or not re.fullmatch("[a-f0-9]{64}",request["digest"])
                    or not db.execute("SELECT 1 FROM books WHERE month=? AND name=?",(prior["month"],request["book"])).fetchone()
                    or db.execute("SELECT 1 FROM team WHERE state IN ('ready','queued','previewing','confirmed','writing')").fetchone()):
                return None
            command.update(action="excelOnly",book=request["book"],digest=request["digest"])
        elif request["action"]=="missing":
            if prior["state"]!="done" or set(request)!={"source","action","version","expires"}:
                return None
            command.update(action="missing")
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


def visible_job(row):
    if not row:
        return None
    if row["state"] == "done" and safe_result(row) is None:
        return "hidden-" + row["job"]
    return row["job"]


def team_status(db):
    row = db.execute("SELECT t.job,t.month,t.mode,t.state,t.updated,t.info,t.leader,s.selected FROM team t "
                     "LEFT JOIN team_selection s ON s.job=t.job WHERE t.id=1").fetchone()
    if not row:
        return None
    ref=hashlib.sha256(row["job"].encode()).hexdigest()[:16]
    can_read=False
    if row["state"]=="failed" and row["mode"] in ("rest","revision") and row["selected"]:
        prior=db.execute("SELECT * FROM months WHERE month=?",(row["month"],)).fetchone()
        can_read=bool(interrupted_readback(db,prior,ref,[row["leader"]]))
    return dict(ref=ref, month=row["month"], mode=row["mode"], state=row["state"], updated=row["updated"],canReadback=can_read,
                count=len(json.loads(row["selected"] or "[]")), info=row["info"])
