"""Handle Worker heartbeats and claim at most one eligible job in the active transaction."""

import json
import re
import secrets
from time import monotonic

from flask import abort

from .overtime_queue import month_locked, claim_close, TEAM_ACK_TIMEOUT, schedule_query, claim_person_checks, annual_rule, claim_readback, hour_limits
from .overtime_corrections import review_current
from .overtime_rules import bind_current, safe_result, stop_settings, stop_balance


TEAM_WAITING_ACK = "等待公務機確認接收校正資料"


def office_rule(db, period, folder):
    from .overtime_worker_results import adjacent_rows
    try:
        red = json.loads((folder/"office_calendar.json").read_bytes())[period]
    except (OSError,ValueError,TypeError,KeyError):
        red = None
    return dict(month=period, red=red, minimum=hour_limits(db,period).get("leaveDays",7),
                adjacent=adjacent_rows(db,period))


def record_worker_state(db, data, now, team, hold, *, worker_release, response):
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
                or detail["stage"] not in ("claim","fetch","driver","login","base","syncBase","sheet","members",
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


def _recover_readback(db,now,runner,names):
    """A later idle poll can replace one lost read lease, never a team write."""
    if runner["updated"]<now-30:
        return
    row=db.execute("SELECT m.*,p.changed,p.started,p.code FROM months m JOIN query_progress p "
                   "ON p.job=m.job AND p.month=m.month WHERE m.updated<? AND p.changed<=? "
                   "AND (m.state='running' OR (m.state='failed' AND m.info='查詢逾時，請確認公務機是否上線' "
                   "AND m.updated>=? AND p.code='claimed')) ORDER BY m.updated DESC LIMIT 1",
                   (runner["updated"],now-90,now-3600)).fetchone()
    if not row or (row["state"]=="running" and row["updated"]>now-90):
        return
    command=json.loads(row["command"])
    days=command.get("teamDays")
    if (not days or command.get("action")!="query" or command.get("month")!=row["month"]
            or command.get("leader") not in names or month_locked(db,row["month"])
            or set(command)-{"action","month","leader","teamDays","scheduleRefresh","smartBoard",
                             "restNames","recoveryRef","_reclaimed"}
            or not isinstance(days,list) or any(not isinstance(v,list) or len(v)!=3
                    or not str(v[0]).isdigit() or not isinstance(v[1],str) or not v[1]
                    or type(v[2])!=int or not 1<=v[2]<=31 for v in days)):
        return
    if row["state"]=="failed":
        # Only the latest completed batch may recover after the old timeout.
        proof=db.execute("SELECT r.items FROM team t JOIN team_review r ON r.job=t.job "
                         "WHERE t.month=? AND t.state='done' AND t.leader=?",
                         (row["month"],command["leader"])).fetchone()
        if not proof or json.loads(proof[0]).get("readbackJob")!=row["job"]:
            return
    if command.get("_reclaimed"):
        if row["state"]=="running":
            db.execute("UPDATE months SET state='failed',lease='',updated=?,info='總表回查未完成，請核對已確認明細，勿重送登打' WHERE job=?",
                       (now,row["job"]))
        return
    command["_reclaimed"]=True
    db.execute("UPDATE months SET state='queued',lease='',updated=?,command=?,info='正在重新接收唯讀回查，不重送登打' WHERE job=?",
               (now,json.dumps(command,ensure_ascii=False),row["job"]))


def _recover_unacknowledged_query(db,now,runner,names):
    # The client must post fetch with its lease before reading any book or logging in.
    row = db.execute("SELECT m.* FROM months m JOIN query_progress p ON m.job=p.job AND m.month=p.month "
                     "WHERE m.state='running' AND p.code='claimed' AND p.changed<=? AND m.updated=p.started "
                     "AND m.updated<? LIMIT 1",(now-45,runner["updated"])).fetchone()
    if not row:
        return
    command = json.loads(row["command"])
    allowed={"action","month","_reclaimed"}
    if command.get("action")=="restSheet":
        allowed.update({"book","digest"})
    elif command.get("action")=="query" and command.get("leader") in names:
        allowed.add("leader")
    else:
        return
    if command.get("teamDays"):
        return
    if command.get("_reclaimed") or set(command)-allowed:
        db.execute("UPDATE months SET state='failed',updated=?,lease='',info='接單後未收到進度，已保留原總表，請重新查詢' "
                   "WHERE job=?",(now,row["job"]))
        return
    command["_reclaimed"] = True
    db.execute("UPDATE months SET state='queued',lease='',updated=?,command=?,info='未收到接單確認，等待重新接收' "
               "WHERE job=?",(now,json.dumps(command,ensure_ascii=False),row["job"]))


def claim_worker_job(db, data, now, team, *, book_root, storage, rest_edges, response, book_block_reason=None, revision_book=None,
                     request_started=None):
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
    if independent and runner["state"]=="idle":
        if (data.get("readOnlyTeam") is True and data.get("teamRefresh") is True
                and (not team or team["state"] in ("done","failed","cancelled"))):
            _recover_readback(db,now,runner,names)
        _recover_unacknowledged_query(db,now,runner,names)
    if db.execute("SELECT 1 FROM months WHERE state='running'").fetchone():
        return response(task=None)
    if team and team["state"] in ("previewing","writing"):
        # The independent process polls serially. A heartbeat alone cannot prove a lost reply.
        # Fail closed on a later poll, never re-queue an issued write.
        if (independent and team["mode"]=="revision" and team["state"]=="writing"
                and team["info"]==TEAM_WAITING_ACK and team["updated"]<=now-90
                and runner["state"]=="idle" and runner["updated"]>team["updated"]
                and runner["updated"]>=now-30 and team["leader"] in names):
            db.execute("UPDATE team SET state='failed',updated=?,lease='',info=? "
                       "WHERE job=? AND lease=? AND state='writing' AND info=?",
                       (now,TEAM_ACK_TIMEOUT,team["job"],team["lease"],TEAM_WAITING_ACK))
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
    mounted = book_root.is_dir() or bool(db.execute("SELECT 1 FROM books LIMIT 1").fetchone())
    if mounted and data.get("books") is not True:
        return response(task=None)
    if team and team["state"] in ("queued","confirmed"):
        started = monotonic() if request_started is None else request_started
        revision = team["mode"]=="revision"
        if revision and (not independent or data.get("revisionSupport") is not True):
            return response(task=None)
        managed = team["mode"] in ("initial","sheetInitial","revision","sheet","dutyView","rest","rotation","schedule")
        sheet_initial = team["mode"]=="sheetInitial"
        if revision:
            selected = revision_book(db,team["month"]) if revision_book else None
            smart=db.execute("SELECT * FROM team_review WHERE job=?",(team["job"],)).fetchone()
            if smart:
                if not data.get("smartSupport") or not data.get("scheduleReview") or not data.get("staffSupport"):
                    return response(task=None)
                bundle=json.loads(smart["items"])
                if "cutoff" in bundle:
                    from .overtime_worker_results import before_cutoff
                    if not before_cutoff(bundle,now) or data.get("sheetCutoff") is not True:
                        db.execute("UPDATE team SET state='failed',updated=?,info=? WHERE job=?",
                                   (now,"已結單或超勤 Worker 未更新，請重新比對",team["job"]))
                        return response(task=None)
                    selected=""
                if bundle["book"]!=selected or (smart["source"] and not review_current(db,team["month"],smart)):
                    db.execute("UPDATE team SET state='failed',updated=?,info='班表或總表已變動，請重新比對' WHERE job=?",
                               (now,team["job"]))
                    return response(task=None)
            if selected is None:
                db.execute("UPDATE team SET state='failed',updated=?,info=? WHERE job=?",
                           (now,"Excel 掛載或選檔無法確認，請重新讀取勤務表。",team["job"]))
                return response(task=None)
            sheet_initial = not selected
        if sheet_initial and (not independent or data.get("sheetInitial") is not True):
            return response(task=None)
        view = {"sheet":"sheetPreview","dutyView":"dutyView"}.get(team["mode"])
        if view and (not independent or data.get(view) is not True or team["state"]!="queued"):
            return response(task=None)
        if team["mode"]=="schedule" and (not independent or data.get("scheduleReview") is not True
                                         or data.get("staffSupport") is not True):
            return response(task=None)
        if channel=="query" or (independent and (not managed or data.get("team") is not True)):
            return response(task=None)
        if managed and not independent and db.execute("SELECT 1 FROM query_worker").fetchone():
            return response(task=None)
    if data.get("team") is True and team and team["state"] in ("queued","confirmed"):
        direct = team["mode"] in ("rest","rotation","schedule")
        if direct and (channel not in ("desk","independent") or data.get("directReview") is not True or not mounted):
            return response(task=None)
        cleanup = team["mode"] in ("cleanup","rotation")
        if team["leader"] not in names or (cleanup and data.get("cleanup") is not True):
            return response(task=None)
        if not (view or sheet_initial) and mounted and book_block_reason:
            reason = book_block_reason(db,team["month"])
            if reason:
                db.execute("UPDATE team SET state='failed',updated=?,info=? WHERE job=?", (now,reason,team["job"]))
                return response(task=None)
        preview = team["state"] == "queued"
        extra = dict(nasBook=mounted and not sheet_initial)
        if revision:
            from .overtime_worker_results import future_swap_current, preplan_baseline
            extra["baseline"] = preplan_baseline(db,team["month"])
            extra["revisionBook"] = selected
            if smart:
                extra.update(smart=True,digest=smart["digest"])
        if team["mode"] in ("initial","sheetInitial","revision"):
            period = team["month"]
            extra["officeRule"] = office_rule(db, period, storage()/"overtime")
            if revision and smart:
                extra["officeRule"]["allowFutureSwap"]=True
                extra["officeRule"]["attendanceLeave"]=True
                if "cutoff" in bundle:
                    extra["officeRule"].update(cutoff=bundle["cutoff"],sheetSource=bundle["sheetSource"])
                if bundle.get("publicConversions"):
                    extra["officeRule"]["publicConversions"]={name:list(days) for name,days in bundle["publicConversions"].items()}
        if team["mode"]=="sheet":
            year,month = map(int,team["month"].split("-"))
            previous = f"{year-1}-12" if month==1 else f"{year}-{month-1:02d}"
            saved = safe_result(db.execute("SELECT * FROM months WHERE month=?",(previous,)).fetchone())
            extra = dict(sheetRoster=[[p["name"],p["number"]] for p in (saved or {}).get("people",[])])
        manual = team["mode"]=="manual"
        if manual and (channel!="desk" or data.get("manualExcel") is not True or not mounted):
            return response(task=None)
        if team["mode"] in ("manual","correct","rest","revision"):
            prior = db.execute("SELECT * FROM months WHERE month=?", (team["month"],)).fetchone()
            saved = safe_result(prior) if prior else None
            if prior and prior["result"] and not saved:
                return response(task=None)
            extra["protected"] = {p["name"]:sorted({d for a,b,*_ in p["moves"] for d in (a,b)})
                                  for p in (saved or {}).get("people",[]) if p["moves"]}
            if revision:
                for p in (saved or {}).get("people",[]):
                    days = set(extra["protected"].get(p["name"],[]))
                    days.update(int(d) for k in ("notices","public_leave","hourly_leave")
                                for d in p.get(k,{}) if str(d).isdigit() and p[k][d])
                    days.update(int(r[0]) for r in p.get("rest_changes",[]) if r)
                    extra["protected"][p["name"]] = sorted(days)
        if (direct or cleanup or manual or revision) and not preview:
            selection = db.execute("SELECT selected FROM team_selection WHERE id=1 AND job=?", (team["job"],)).fetchone()
            if not selection or not selection[0]:
                abort(409)
            extra["selected"] = json.loads(selection[0])
            if revision and smart:
                batches={}
                selected_ids=extra["selected"]
                extra["selected"]=[]
                extra["revisionDays"]=[]
                for token in selected_ids:
                    v=bundle["items"][token]
                    if v["kind"]=="revision":
                        if v.get("openSheet") and v["day"] in extra["protected"].get(v["name"],[]):
                            db.execute("UPDATE team SET state='failed',updated=?,info=? WHERE job=?",
                                       (now,"預排已有差勤異動，請重新比對",team["job"]))
                            return response(task=None)
                        if v.get("futureSwap") and (v["day"] in extra["protected"].get(v["name"],[])
                                or not future_swap_current(db,team["month"],v,now,baseline=extra["baseline"])):
                            db.execute("UPDATE team SET state='failed',updated=?,info=? WHERE job=?",
                                       (now,"未來調假條件已變動，請重新比對",team["job"]))
                            return response(task=None)
                        extra["selected"].append(token)
                        extra["revisionDays"].append([v["no"],v["name"],v["day"]])
                        if v.get("schedule"):
                            extra.setdefault("review",[]).append(v["schedule"])
                        if v.get("target")=="連公" and not v.get("openSheet") and not v.get("attendance"):
                            extra.setdefault("review",[]).append(bundle["publicConversions"][v["name"]][str(v["day"])])
                    else:
                        batches.setdefault(v["kind"],[]).append(v)
                extra["batches"]=batches
                if "rest" in batches or "schedule" in batches or extra.get("review"):
                    source=storage() / "overtime" / "rest_sheet.txt"
                    if source.is_file():
                        extra.update(restSheet=source.read_text("utf-8-sig").strip(),
                                     restEdges=rest_edges(db,team["month"]),rule=annual_rule(db,team["month"]))
            if direct:
                review = db.execute("SELECT * FROM team_review WHERE job=?",(team["job"],)).fetchone()
                if not review_current(db, team["month"], review):
                    db.execute("UPDATE team SET state='failed',updated=?,info='總表已變動，請重新預覽' WHERE job=?",
                               (now,team["job"]))
                    return response(task=None)
                items = json.loads(review["items"])
                extra["review"] = [items[k] for k in extra["selected"]]
                extra["digest"] = review["digest"]
                if team["mode"] in ("rest","schedule"):
                    source = storage() / "overtime" / "rest_sheet.txt"
                    if source.is_file():
                        extra["restSheet"] = source.read_text("utf-8-sig").strip()
                        extra["restEdges"] = rest_edges(db,team["month"])
                        extra["rule"] = annual_rule(db,team["month"])
        # The Worker waits 10 seconds including SQLite lock time. As for month queries,
        # finish cold workbook checks first and issue no lease on a slow request.
        if independent and monotonic()-started>=4:
            db.execute("UPDATE team SET info=? WHERE job=? AND state=?",
                       ("勤務表已檢查，等候公務機接收，尚未派發。",team["job"],team["state"]))
            return response(task=None)
        info="公務機正在預覽" if preview else "公務機正在核對刪除" if cleanup else "公務機正在逐人登打"
        if not preview and revision and smart and extra["nasBook"]:
            info=TEAM_WAITING_ACK
        lease = secrets.token_hex(24)
        db.execute("UPDATE team SET state=?,lease=?,updated=?,info=?",
                   ("previewing" if preview else "writing",lease,now,info))
        return response(task=dict(action="preview" if preview else "confirm", lease=lease, **extra,
                                  **{k:team[k] for k in ("job","month","leader","mode")}))
    if channel=="desk":
        return response(task=None)
    row = db.execute("SELECT * FROM months WHERE state='queued' ORDER BY updated LIMIT 1").fetchone()
    if independent and row:
        queued = json.loads(row["command"])
        if queued["action"]=="query" and queued.get("leader") not in names:
            row = None
    if not row and independent and data.get("monthClose") is True:
        closing = claim_close(db, now, names)
        if closing:
            return response(task=None, monthClose=closing)
    if not row and independent and data.get("personDuty") is True:
        row = claim_readback(db,storage()/"overtime"/"maintenance",now,names,runner["version"])
    if not row and data.get("completedList") is True:
        row = claim_person_checks(db, now)
    if not row and data.get("daily") is True and not db.execute(
            "SELECT 1 FROM months WHERE state='queued'").fetchone():
        row = schedule_query(db, now, names)
    if not row and independent and names and data.get("sheetPreview") is True:
        # Use the existing read-only sheet reader without replacing the shared team review.
        source=db.execute("SELECT month,job FROM preview_sources WHERE state='queued' AND created>? "
                          "ORDER BY created LIMIT 1",(now-90,)).fetchone()
        if source:
            lease=secrets.token_hex(24)
            db.execute("UPDATE preview_sources SET state='running',lease=? WHERE job=?",(lease,source["job"]))
            return response(task=dict(action="preview",mode="sheet",month=source["month"],leader=names[0],
                                      job=source["job"],lease=lease,sheetRoster=[]))
    if not row:
        return response(task=None)
    command = json.loads(row["command"])
    if command["action"]=="duty":
        if channel not in ("query","independent") or data.get("personDuty") is not True:
            return response(task=None)
        if "syncLeader" in command and data.get("attendanceSync") is not True:
            return response(task=None)
    if command.get("smartBoard") and not data.get("smartSupport"):
        return response(task=None)
    if command.get("scheduleRefresh") and (
            not independent or data.get("scheduleReview") is not True or data.get("staffSupport") is not True):
        return response(task=None)
    if command.get("teamDays") and not data.get("teamRefresh"):
        return response(task=None)
    if command.get("teamDays") and command.get("_reclaimed") and not data.get("readOnlyTeam"):
        return response(task=None)
    command.pop("_reclaimed",None)
    started = monotonic()
    if mounted and book_block_reason and command["action"] in ("query","duty","missing","restSheet"):
        reason = book_block_reason(db,row["month"])
        if reason:
            db.execute("UPDATE months SET state='failed',updated=?,info=? WHERE job=?", (now,reason,row["job"]))
            return response(task=None)
    if command["action"] in ("excelOnly","restSheet"):
        if not independent:
            return response(task=None)
        if not mounted or data.get("excelOnly") is not True:
            db.execute("UPDATE months SET state='failed',updated=?,info=? WHERE job=?",
                       (now,"請確認 NAS 勤務表與超勤 Worker 版本後再重新讀取 Excel",row["job"]))
            return response(task=None)
    command.setdefault("rule", annual_rule(db, row["month"]))
    if command["action"] in ("query","restSheet") and not command.get("teamDays"):
        command["readCalendar"] = command["action"]=="query"
        source = storage() / "overtime" / "rest_sheet.txt"
        if source.is_file():
            key = source.read_text("utf-8-sig").strip()
            if re.fullmatch(r"[\w-]{20,128}",key):
                command["restSheet"] = key
                command["restEdges"] = rest_edges(db,row["month"])
    if command["action"] in ("query","restSheet"):
        # Warm expensive workbook checks without issuing a lease that may never reach the client.
        if independent and monotonic()-started>=4:
            db.execute("UPDATE months SET info='勤務表已檢查，等待公務機接收' WHERE job=?",(row["job"],))
            return response(task=None)
    if command["action"]=="query":
        db.execute("INSERT INTO timing(month,started) VALUES(?,?) ON CONFLICT(month) "
                   "DO UPDATE SET started=excluded.started", (row["month"], now))
    lease = secrets.token_hex(24)
    db.execute("UPDATE months SET state='running',updated=?,lease=?,info='公務機查核中' WHERE month=?",
               (now,lease,row["month"]))
    db.execute("INSERT OR REPLACE INTO query_progress VALUES(?,?,?,?,?,0,0,'')",
               (row["month"],row["job"],now,now,"claimed"))
    previous = safe_result(row)
    if previous and command["action"] in ("query","missing","verify"):
        people = previous["people"]
        for p,day,choice in stop_settings(db,row["month"],people):
            if "index" in choice:
                continue  # Partial case choices must never suppress a whole-day lookup.
            p.setdefault("stopChoices",{})[day] = choice
            if choice["use"] and choice["fallback"]:
                p.setdefault("manualStops",[]).append(int(day))
        limits = hour_limits(db,row["month"]) if command["action"]=="missing" else None
        for p in people:
            if limits is not None:
                balance = stop_balance(p,limits)
                if balance and (balance[3] or not p["details"]):
                    hours={}
                    for key,h in balance[3].items():
                        day=key[0] if isinstance(key,tuple) else key
                        hours[day]=hours.get(day,0)+h
                    p["stopBalance"] = dict(comp=balance[2],hours=hours)
            p.pop("stopChoices",None)
    return response(task=dict(command, job=row["job"], lease=lease, nasBook=mounted,
                              previous=previous))
