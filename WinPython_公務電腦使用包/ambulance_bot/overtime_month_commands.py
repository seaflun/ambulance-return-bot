"""Validate monthly requests and queue jobs within the current transaction."""

import calendar
import json
import secrets

from flask import abort

from .overtime_queue import (
    enqueue,
    hour_limits,
    annual_rule,
    apply_annual_rule,
    attachment_target,
    visible_job,
)
from .overtime_attendance import day_reasons
from .overtime_rules import check_person, safe_result


def queue_month_command(db, month, row, data, action, now, *, response):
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
    if action == "query" or (action=="duty" and "syncLeader" in data):
        key = "leader" if action=="query" else "syncLeader"
        record = db.execute("SELECT names FROM officers WHERE id=1 AND updated>=?", (now-60,)).fetchone()
        if not record or data.get(key) not in json.loads(record[0]):
            abort(409)
        command[key] = data[key]
        if action=="query":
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
            limits = data["limits"].copy() if isinstance(data["limits"],dict) else None
            thresholds = {"leaveDays":31,"publicMin":24,"dailyCredit":24,"compCredit":24,"officeCredit":24}
            if (not isinstance(limits,dict) or not {"duty","overtime"}<=set(limits)
                    or set(limits)-{"duty","overtime","monthlyOvertime"}-set(thresholds)
                    or any(x is not None and (type(x) not in (int,float) or not 0<=x<=744)
                           for x in (limits["duty"],limits["overtime"]))
                    or any(type(limits[k]) is not int or not 1<=limits[k]<=cap
                           for k,cap in thresholds.items() if k in limits)):
                abort(400)
            current=hour_limits(db,month)
            old=current.get("monthlyOvertime",{})
            if "monthlyOvertime" in limits:
                changes=limits["monthlyOvertime"]
                months={f"{m:02}" for m in range(1,13)}
                if (not isinstance(changes,dict) or set(changes)-months
                        or any(type(x) not in (int,float) or not 0<=x<=744 for x in changes.values())):
                    abort(400)
                if (old!=data.get("previousMonthlyOvertime")
                        or any(old.get(m)!=changes.get(m) for m in months if m!=month[-2:])):
                    abort(409)
            elif old:
                # An older client may be displaying the exception instead of the annual default.
                abort(409)
            else:
                limits["monthlyOvertime"]={}
            for k,x in current.items():
                if k in thresholds:
                    limits.setdefault(k,x)
            db.execute("INSERT OR REPLACE INTO hour_limits VALUES(?,?)",(month[:3],json.dumps(limits)))
            if (not previous or previous["rule"]==rule) and annual_rule(db,month)==rule:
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
