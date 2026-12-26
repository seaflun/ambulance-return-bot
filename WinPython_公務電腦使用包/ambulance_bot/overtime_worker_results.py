"""Validate Worker progress and results before updating the current lease or team record."""

import calendar
import json
import re
import secrets

from flask import abort

from .overtime_queue import (
    stats_sync_info,
    enqueue,
    annual_rule,
    apply_annual_rule,
    attachment_target,
    team_status,
)
from .overtime_attendance import keep_public_notice, office_leave
from .overtime_corrections import log_corrections, compare_corrections, correction_source
from .overtime_rules import staff_key, safe_result, valid_result


def record_team_result(db, team, data, now, job, lease, *, response):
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
        if capture_preview(db,team,data,now) is False:
            text += "\n第一列資料未能唯一核對，未更新預覽，請唯讀查詢，勿重送。"
        ready = team["mode"] not in ("sheet","dutyView") and team["state"] == "previewing" and data.get("ready") is True
        if ready and team["mode"] in ("cleanup","manual"):
            choices = data.get("choices")
            if (not isinstance(choices,dict) or not choices or len(choices)>1240 or any(
                    not re.fullmatch("[0-9a-f]{32}",k) or not isinstance(label,str)
                    or not 1 <= len(label) <= 120 or re.search(r"[a-z][1289]\d{8}|tyfd\d+",label,re.I)
                    for k,label in choices.items())):
                abort(400)
            db.execute("INSERT OR REPLACE INTO team_selection VALUES(1,?,?,NULL)",
                       (job,json.dumps(choices,ensure_ascii=False)))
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
        db.execute("UPDATE team SET state=?,updated=?,lease='',info=?",
                   ("ready" if ready else "done", now,text))
    else:
        abort(400)
    return response()


def record_month_progress(db, row, data, now, job, phase):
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
    if command.get("targets"):
        info = "指定人員補查完成"
        group = [p for p in result["people"] if [p.get("personId",str(p["number"])),p["name"]] in command["targets"]]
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
    if any(p["pending"] for p in result["people"]):
        info += "，仍有停休待查"
    if command["action"] in ("query","duty","verify","missing"):
        keep_public_notice(safe_result(row),result)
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


def capture_preview(db,team,data,now):
    mode,month = team["mode"],team["month"]
    if mode=="sheet":
        saved = saved_preview(db,month)
        if not saved or saved.get("source")=="Excel":
            return
    elif mode=="dutyView" or (mode in ("initial","sheetInitial") and team["state"]=="writing"):
        first = data.get("firstRows") or legacy_rows(month,data["text"])
        if not valid_rows(first,month):
            return False if data.get("firstRows") else None
        saved = dict(firstRows=first,updated=now)
        previous = saved_preview(db,month)
        if previous and previous.get("source")=="Excel" and mode!="initial":
            saved.update(source="Excel",reference=previous["reference"])
    else:
        return
    ref = data.get("reference")
    if saved.get("source")!="Excel" and valid_rows(ref,month,reference=True):
        saved.update(reference=ref,source="Excel" if mode=="initial" else "GSheet")
    save_preview(db,month,saved)


def preview_report(month,saved,red,limits):
    lookup = {name:(no,plan) for no,name,plan in saved.get("reference",[])}
    people = []
    for number,name,top in saved["firstRows"]:
        no,plan = lookup.pop(name,(number,None))
        warnings = {}
        if red is not None:
            info = office_leave(dict(top=top,lower=[""]*len(top),details={}),month,set(red),None,None,
                                limits.get("leaveDays",7),limits.get("publicMin",8))
            warnings = info.get("errors",{})
        differences = {}
        converted = set()
        if plan and red is not None and any(v in ("連△","連○") for v in top):
            source = office_leave(dict(top=plan,lower=[""]*len(plan),details={}),month,set(red),None,None,
                                  limits.get("leaveDays",7),limits.get("publicMin",8))
            converted = set(source["days"])
        for i,expected in enumerate(plan or [],1):
            actual = top[i-1].strip()
            if (i in converted and expected in ("△","○")
                    and actual==("連○" if i in red else "連△")):
                continue
            if expected!=actual and not (not expected and re.fullmatch(r"休\d+",actual)):
                differences[i] = expected or "未排假"
        people.append(dict(number=no,name=name,top=top,warnings=warnings,differences=differences,
                           matched=plan is not None))
    return dict(people=sorted(people,key=lambda p:p["number"] or 1000),red=red,updated=saved["updated"],
                source=saved.get("source",""),missing=list(lookup))
