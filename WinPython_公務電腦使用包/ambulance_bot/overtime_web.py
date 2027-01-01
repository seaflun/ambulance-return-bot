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
from werkzeug.exceptions import HTTPException
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

# Keep existing callers on this entry point while the feature modules own the implementation.
from .overtime_attendance import (
    notice_span,
    missed_rest,
    day_reasons,
    travel_duty_matches,
    travel_status,
    adjacent_travel,
    signed_hours,
    travel_review,
    approved_public_hours,
    keep_public_notice,
    office_leave, training_records, save_training, attach_training,
)
from .overtime_corrections import (
    change_review,
    pending_on_repayment,
    correction_items,
    ensure_corrections,
    rest_signature,
    log_corrections,
    compare_corrections,
    correction_histories,
    correction_source,
    review_current,
)
from .overtime_month_commands import queue_month_command
from .overtime_notices import (
    manual_notice_state,
    notice_revision,
    attach_manual_notices,
    manage_notice,
    notice_search_result,
    search_notice_api,
    receive_notice_ocr,
    read_ocr_chunk,
    decode_notice_image,
    manual_notice_api,
    save_notice_links,
)
from .overtime_queue import (
    close_status, month_locked,
    due_months,
    stats_sync_info,
    schedule_query,
    enqueue,
    claim_person_checks,
    hour_limits,
    annual_rule,
    apply_annual_rule,
    attachment_target,
    deployment_hold,
    interrupted_readback,
    claim_readback,
    visible_job,
    team_status,
)
from .overtime_rules import (
    stop_settings,
    project_stops,
    current_duty_month,
    fire_month,
    settle_rest,
    over_budget,
    staff_key,
    identity_warnings,
    check_person,
    valid_ids,
    bind_legacy,
    bind_current,
    valid_changes,
    safe_result,
    valid_notices,
    valid_attendance_dates,
    valid_result,
)
from .overtime_worker_dispatch import TEAM_WAITING_ACK, record_worker_state, claim_worker_job, office_rule
from .overtime_worker_results import adjacent_rows, month_resubmit, saved_preview, save_preview, preview_report, valid_rows, record_team_result, record_month_progress, finish_month_job


from .overtime_corrections import ensure_operations, operation, operation_rows, log_value, duty_cell, hour_spans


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


TAIWAN = timezone(timedelta(hours=8))


def cutoff_epoch(month,text):
    """H9 is a displayed date ending at 24:00, including that exact instant."""
    year,number=map(int,month.split("-"))
    prior=datetime(year+1911,number,1,tzinfo=TAIWAN)-timedelta(days=1)
    match=re.fullmatch(r"(\d{1,2})/(\d{1,2})\s*24:00結單",text.strip())
    if not match or int(match[1])!=prior.month:
        raise ValueError("invalid cutoff")
    end=prior.replace(day=int(match[2]))+timedelta(days=1)
    return int(end.timestamp())


def adjustment_cutoff(sheet,month):
    import csv
    from urllib.parse import urlencode
    from urllib.request import urlopen
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}",sheet):
        raise ValueError("invalid adjustment sheet")
    year,number=map(int,month.split("-"))
    query=urlencode(dict(sheet=f"{year}年{number}月",range="H9",headers=0,tqx="out:csv"))
    with urlopen(f"https://docs.google.com/spreadsheets/d/{sheet}/gviz/tq?{query}",timeout=8) as response:
        if response.headers.get_content_type()!="text/csv":
            raise ValueError("invalid deadline response")
        (row,)=csv.reader(io.StringIO(response.read(1024).decode("utf-8-sig")))
        (text,)=row
    return cutoff_epoch(month,text)


def revision_book(db,month):
    selected,files,_ = book_list(db,month)
    if (not BOOK_ROOT.is_dir() or (files and selected not in files)
            or (not files and db.execute("SELECT 1 FROM books WHERE month=?",(month,)).fetchone())):
        return None
    return selected if files else ""


class WorkbookProblem(Exception):
    """Saved Excel results cannot be used for an overtime query or correction."""


def formula_problem(raw,days=31,*,pending=None):
    import openpyxl
    from openpyxl.utils import get_column_letter

    book = openpyxl.load_workbook(io.BytesIO(raw),read_only=True,data_only=True,keep_links=False)
    empty = []
    try:
        for sheet in book:
            if "輪休" in sheet.title:
                # Older books used AH. Newer templates move the headcount column.
                rows = sheet.iter_rows(min_row=5,max_row=5+days,max_col=max(34,sheet.max_column or 0))
                columns = {33}
                for i,cell in enumerate(next(rows,())):
                    if "".join(str(cell.value or "").split())=="幹部+隊員":
                        columns.add(i)
                for row in rows:
                    for i in sorted(columns):
                        cell = row[i]
                        if cell.data_type=="e":
                            return f"輪休基準表 {cell.coordinate} 人數公式錯誤（{cell.value}）"
        for sheet in book:
            if not re.fullmatch(r"(?:[1-9]|[12]\d|3[01])號",sheet.title):
                continue
            if int(sheet.title[:-1])>days:
                continue
            rows = list(sheet.iter_rows(min_row=5,max_row=33,max_col=max(60,sheet.max_column or 0)))
            if len(rows)<2:
                continue
            if rows[1][44].data_type=="e":
                return f"{sheet.title} AS6 班別公式錯誤（{rows[1][44].value}）"
            col = next((i for row in rows[:3] for i,c in enumerate(row) if "休息" in str(c.value or "")),None)
            if col is None:
                continue
            slots = [r[col] for r in rows[5:]]
            for c in slots:
                if c.data_type=="e":
                    return f"{sheet.title} {c.coordinate} 休息公式錯誤（{c.value}）"
            if len(slots)==24 and all(c.value in (None,"") for c in slots):
                # BH5 is the daily sheet's explicit leader assignment status.
                unassigned = (rows[0][59].value=="請先填入班長番號"
                              and all(r[52].value in (None,"") for r in rows[4:14]))
                empty.append((sheet.title,col+1,unassigned))
    finally:
        book.close()
    if empty:
        # Blank cells alone are not proof of a failed formula.
        formulas = openpyxl.load_workbook(io.BytesIO(raw),read_only=True,data_only=False,keep_links=False)
        try:
            for title,col,unassigned in empty:
                rows = list(formulas[title].iter_rows(min_row=10,max_row=33,min_col=col,max_col=col))
                if len(rows)==24 and all(c.data_type=="f" for c, in rows):
                    if unassigned:
                        if pending is not None:
                            pending.append(int(title[:-1]))
                        continue
                    return f"{title} {get_column_letter(col)}10 至 {get_column_letter(col)}33 休息公式結果整欄空白"
        finally:
            formulas.close()
    return ""


_book_checks = ()


def book_bytes(folder, name):
    return checked_book(folder,name)[0]


def checked_book(folder,name):
    global _book_checks
    path = folder / name
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16*1024*1024:
        abort(409)
    try:
        before = path.stat()
        raw = path.read_bytes()
        after = path.stat()
    except OSError:
        raise WorkbookProblem("Excel 勤務表暫時無法讀取") from None
    if not raw or len(raw) != before.st_size or before.st_mtime_ns != after.st_mtime_ns:
        raise WorkbookProblem("Excel 勤務表讀取期間有變動或內容不完整")
    # Retain only a verdict keyed by content, never workbook bytes or a filename.
    digest = hashlib.sha256(raw).digest()
    days = 31
    if re.fullmatch(r"1[0-9]{2}",folder.parent.name) and re.fullmatch(r"(?:[1-9]|1[0-2])月",folder.name):
        days = calendar.monthrange(int(folder.parent.name)+1911,int(folder.name[:-1]))[1]
    key = digest,days
    for saved,problem,pending in _book_checks:
        if saved==key:
            break
    else:
        try:
            days_pending = []
            problem = formula_problem(raw,days,pending=days_pending)
            pending = tuple(sorted(days_pending))
        except Exception:
            raise WorkbookProblem("Excel 勤務表無法解析") from None
        # Immutable snapshot. Adjacent months must not evict this month's check on every claim.
        _book_checks = ((key,problem,pending),)+_book_checks[:3]
    if problem:
        raise WorkbookProblem(problem)
    return raw,pending


def check_selected_book(db,month):
    selected,files,folder = book_list(db,month)
    if selected in files:
        book_bytes(folder,selected)
    elif folder.is_dir() or db.execute("SELECT 1 FROM books WHERE month=?",(month,)).fetchone():
        raise WorkbookProblem("找不到已選擇的 Excel 勤務表")


def book_block_reason(db,month):
    try:
        check_selected_book(db,month)
    except WorkbookProblem as exc:
        return str(exc)+"，停止更新，請檢查勤務表後重查。"
    except (OSError,HTTPException):
        return "勤務表無法讀取或正在變更，請稍後重查。"
    return ""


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


def preview_rotation(raw,month):
    import openpyxl
    year,num = map(int,month.split("-"))
    days = calendar.monthrange(year+1911,num)[1]
    roster = {(no,name) for no,name,_ in book_roster(raw,month)}
    def read(cached):
        book = openpyxl.load_workbook(io.BytesIO(raw),read_only=True,data_only=cached,keep_links=False)
        try:
            sheet, = [s for s in book if "輪休" in s.title]
            return list(sheet.iter_rows(max_row=5+days,values_only=True))
        finally:
            book.close()
    headers,rows = read(True),read(False)
    title = re.search(r"(\d{2,3})年\s*(\d{1,2})月份",str(headers[2][2]))
    if (not title or tuple(map(int,title.groups()))!=(year,num) or len(headers)!=5+days
            or any(str(row[2]).strip()!=str(i) for i,row in enumerate(headers[5:],1))):
        raise ValueError
    symbols = {"":"","休":"○","月":"⊙","請":"△","補":"補","超":"補","公":"公","消":"消","喪":"喪","心":"❤","病":"病"}
    reference = []
    confirmed=set()
    for col,name in enumerate(headers[4][4:],4):
        if name=="番號":
            break
        no = headers[3][col]
        if not name and not no:
            continue
        name = "".join(str(name).split())
        # Non-roster summary columns between the last member and the lookup table.
        if no in (None,"") and name not in {person for _,person in roster} and not any(
                str(n or "").strip().isdigit() for n in headers[3][col:headers[4].index("番號") if "番號" in headers[4] else None]):
            break
        if not str(no).isdigit() or (int(no),name) not in roster:
            raise ValueError
        reference.append([int(no),name,[symbols[str(r[col]).strip() if r[col] is not None else ""] for r in rows[5:]]])
        confirmed.add((int(no),name))
    if not roster.issubset(confirmed) or not valid_rows(reference,month,reference=True):
        raise ValueError
    return reference


def make_plan_reader():
    """Per-app preview only. Keep one parsed plan, never workbook bytes."""
    from copy import deepcopy
    cached = None

    def read(raw, month, only_day=None):
        nonlocal cached
        key = (month, only_day, hashlib.sha256(raw).digest())
        entry = cached
        if entry is not None and entry[0] == key:
            return deepcopy(entry[1])
        plan = book_roster(raw, month, with_hours=True, only_day=only_day)
        cached = (key, deepcopy(plan))
        return plan
    return read


_edge_readers = {True:make_plan_reader(),False:make_plan_reader()}


def rest_edges(db,month):
    """Read the last duty day and next month repayment evidence from the selected books."""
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
            plans = _edge_readers[prior](book_bytes(folder,name),key,only_day=date.day if prior else None)
            for day in ([date.day] if prior else range(1,calendar.monthrange(date.year,date.month)[1]+1)):
                stamp = date.replace(day=day).date().isoformat()
                edges[stamp] = {person:days.get(day,[]) for _,person,days in plans}
        except (WorkbookProblem,HTTPException,OSError,ValueError,TypeError,KeyError,IndexError,BadZipFile):
            continue
    return edges


def personal_office_rule(db, data, folder):
    month, name = data.get("month"), data.get("name")
    if (not isinstance(month, str) or not re.fullmatch(r"1\d\d-(?:0[1-9]|1[012])", month)
            or not isinstance(name, str) or not name.strip()):
        abort(400)
    rule = office_rule(db, month, folder)
    edges = rule.pop("adjacent").get(name, {})
    rule.update(previous=edges.get("previous"), following=edges.get("following"))
    return dict(name=name, rule=rule)


def personal_rest_review(db, data, now, folder):
    """Use the same reviewed month as smart correction, without claiming a Worker job."""
    month, name, no = data.get("month"), data.get("name"), data.get("no")
    if (not isinstance(month, str) or not re.fullmatch(r"1\d\d-(?:0[1-9]|1[012])", month)
            or type(no) is not int or no <= 0 or not isinstance(name, str) or not name.strip()
            or not isinstance(data.get("digest"), str) or not re.fullmatch("[0-9a-f]{64}", data["digest"])):
        abort(400)
    row = db.execute("SELECT * FROM months WHERE month=?", (month,)).fetchone()
    saved = safe_result(row) if correction_source(row) else None
    if not saved:
        abort(409)
    matches = [p for p in saved["people"] if p["name"] == name or str(p["number"]) == str(no)]
    if (len(matches) != 1 or matches[0]["name"] != name or str(matches[0]["number"]) != str(no)
            or any(w.startswith("休息異動表") for w in matches[0].get("warnings", []))):
        abort(409)
    source = folder / "rest_sheet.txt"
    key = source.read_text("utf-8-sig").strip() if source.is_file() else ""
    if not re.fullmatch(r"[\w-]{20,128}", key):
        abort(409)
    selected, files, path = book_list(db, month)
    if selected not in files:
        abort(409)
    raw,pending_rest = checked_book(path,selected)
    if hashlib.sha256(raw).hexdigest() != data["digest"]:
        abort(409)
    plans = book_roster(raw, month, with_hours=True)
    if [(n, label) for n, label, _ in plans if label == name or n == no] != [(no, name)]:
        abort(409)
    candidates = correction_items(saved["people"], plans, "rest", int(month[:3]), saved.get("rule"),
                                  open_month=current_duty_month(month, now), closed=month < fire_month(now),
                                  expanded=True,pending_rest=pending_rest)
    review = [{k:v for k,v in item.items() if k not in ("personId", "label")}
              for item in candidates.values() if item["no"] == no and item["name"] == name]
    edges = {stamp:{name:people[name]} for stamp, people in rest_edges(db, month).items() if name in people}
    return dict(month=month, no=no, name=name, digest=data["digest"], role=matches[0]["role"],
                review=review, restSheet=key, restEdges=edges, rule=annual_rule(db, month))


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


def worker_reported(db):
    row=db.execute("SELECT updated FROM query_worker WHERE id=1").fetchone()
    return row[0] if row else None


def _activity_readback(db,month,job,state,entries):
    """A Worker receipt and the subsequent duty-system observation are separate checks."""
    observed={}
    if state=="done":
        for row in db.execute("SELECT number,name,day,actual FROM ot_operations "
                              "WHERE month=? AND job=? AND kind='勤務明細回查' AND status='已讀取'",(month,job)):
            key=row["number"],row["name"],row["day"]
            observed[key]=json.loads(row["actual"]) if key not in observed else None
    for item in entries:
        if item["status"]!="已確認":
            continue
        actual=observed.get((item["number"],item["name"],item["day"]))
        item["actual"]=""
        if not actual:
            item["status"]="等待回查" if state in ("queued","running") else "未確認"
            continue
        target=item["target"]
        top=actual.get("勤務","")
        if target.startswith(("休息 ","上班，休息 ")):
            day=item["day"]
            hours=rest_signature(dict(top=[""]*(day-1)+[top],details={str(day):actual.get("明細",[])}),day)
            if not isinstance(hours,list):
                item["status"]="未確認"
                continue
            value="休息 "+hour_spans(hours)
            matches=value==target.removeprefix("上班，") and bool(re.fullmatch(r"(休\d+)+","".join(top.split())))
        else:
            value=top
            matches="".join(top.split())=="".join(target.split())
        item.update(actual=value,status="已確認" if matches else "回查不符")


def team_activity(db,team,now,owned):
    """Expose only this session's approved dates and verified receipts."""
    if not owned:
        return None
    job,month=team["job"],team["month"]
    entries=[dict(row) for row in db.execute(
        "SELECT stamp,number,name,day,kind,prior,target,actual,status FROM ot_operations "
        "WHERE job=? AND month=? AND day>0 ORDER BY id",(job,month))]
    start=entries[0]["stamp"] if entries else db.execute(
        "SELECT MIN(stamp) FROM ot_operations WHERE job=? AND month=?",(job,month)).fetchone()[0]
    worker=db.execute("SELECT updated,state FROM query_worker WHERE id=1").fetchone()
    progress=dict(now=now,started=start or team["updated"],changed=team["updated"],entries=entries,
                  reported=worker["updated"] if worker else None,worker=worker["state"] if worker else "")
    if team["mode"]=="revision" and team["state"] in ("done","failed"):
        review=db.execute("SELECT items FROM team_review WHERE job=?",(job,)).fetchone()
        follow=json.loads(review[0]).get("readbackJob") if review else None
        if follow:
            row=db.execute("SELECT state,job,updated,info,command FROM months WHERE month=? AND job=?",(month,follow)).fetchone()
            progress["follow"]=dict(state=row["state"],info=row["info"],updated=row["updated"],
                                    progress=_month_progress(db,month,row,now,progress["reported"])) if row else dict(state="replaced")
            _activity_readback(db,month,follow,progress["follow"]["state"],entries)
    for entry in entries:
        if entry["status"]=="處理中" and team["state"] in ("failed","done"):
            entry["status"]="未確認"
        del entry["name"]
    return progress


def _month_progress(db,month,row,now,reported=None):
    if row["state"] not in ("running","queued","failed"):
        return None
    step = db.execute("SELECT started,changed,code,count,total,number FROM query_progress "
                      "WHERE month=? AND job=?", (month,row["job"])).fetchone()
    progress = dict(step) if step else dict(started=row["updated"],changed=row["updated"],
        code="queued" if row["state"]=="queued" else "legacy",count=0,total=0,number="")
    if "command" in row.keys() and row["command"] and "scheduled" in row["command"]:
        progress["scheduled"]=json.loads(row["command"]).get("scheduled") is True
    if "command" in row.keys() and row["command"] and "teamDays" in row["command"]:
        command=json.loads(row["command"])
        days=command.get("teamDays",[])
        if days:
            progress.update(readback=len(days),members=len({str(d[0]) for d in days}),
                            retry=bool(command.get("_reclaimed")))
    progress.update(now=now,ended=row["updated"],stalled=now-progress["changed"]>=90,reported=reported)
    return progress


def _report_snapshot(db, month, row, now, folder, seconds, limits, annual):
    """Fingerprint the inputs inside the authorized read transaction, excluding live progress."""
    first = datetime(int(month[:3]) + 1911, int(month[-2:]), 1)
    adjacent = tuple(f"{d.year - 1911:03}-{d.month:02}"
                     for d in (first - timedelta(days=1), first + timedelta(days=31)))
    digest = hashlib.sha256()

    def include(value):
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=list)
        digest.update(data.encode("utf-8", "surrogatepass"))
        digest.update(b"\0")

    include((month, fire_month(now), row["state"], row["job"], row["info"], row["stamp"],
             seconds, limits, annual))
    digest.update(row["result"].encode("utf-8", "surrogatepass"))
    digest.update(b"\0")
    for query, args in (
        ("SELECT month,result FROM months WHERE month IN (?,?)", adjacent),
        ("SELECT * FROM rest_corrections WHERE month=?", (month,)),
        ("SELECT * FROM travel_review WHERE month=?", (month,)),
        ("SELECT * FROM rest_reasons WHERE month=?", (month,)),
        ("SELECT * FROM public_reasons WHERE month IN (?,?,?)", (month, *adjacent)),
        ("SELECT * FROM notice_links WHERE month IN (?,?,?)", (month, *adjacent)),
        ("SELECT id,revision FROM training_periods WHERE active=1", ()),
        ("SELECT member,revision FROM unit_months WHERE month=?", (month,)),
        ("SELECT ref,revision FROM monthly_annotations WHERE month=?", (month,)),
    ):
        include([tuple(item) for item in db.execute(query, args)])
    sources = {}
    for name in ("signed_hours.json", "office_calendar.json"):
        try:
            sources[name] = (folder / name).read_text("utf8")
        except FileNotFoundError:
            sources[name] = None
        include(sources[name])
    return digest.digest(), sources


def confirmed_stop(person,day):
    key = str(day)
    if (person.get("approvals") or {}).get(key):
        return False
    rows = (person.get("stats") or {}).get(key,[])
    if len(rows)!=1 or len(rows[0])!=2:
        return False
    total,paid = rows[0]
    detail = [str(row[2]) for row in person["details"].get(key,[]) if len(row)>=3 and row[0]=="停休"]
    return (bool(detail) and all(h.isdecimal() and int(h)>0 for h in detail)
            and sum(map(int,detail))==total and paid in (0,total)
            and all(sum(map(int,re.findall(r"停(\d+)",person[k][day-1])))==total for k in ("top","lower")))


def case_evidence(root,month,people):
    """Derive only a category for an identified responder and overlapping duty hours."""
    year,number=map(int,month.split("-"))
    begin=datetime(year+1911,number,1,8)
    end=(begin+timedelta(days=31)).replace(day=1)
    records={}
    names={p["name"] for p in people if p.get("gaps") or any(
        r[0]=="停休" and len(r)>=4 and not r[3] for rows in p.get("details",{}).values() for r in rows)}
    if not names:
        return
    def stamp(value,hhmm):
        day=re.sub(r"\D","",str(value))
        if len(day)==7:
            day=str(int(day[:3])+1911)+day[3:]
        clock=str(hhmm).replace(":","")
        if len(day)!=8 or not re.fullmatch(r"\d{4}",clock):
            raise ValueError
        return datetime.strptime(day+clock,"%Y%m%d%H%M")
    def register(row,depart,back,label):
        if not label or back<=depart or back<=begin or depart>=end or not row.get("case_id"):
            return
        if not isinstance(row.get("personnel"),list) or row.get("two_vehicle"):
            return
        for member in row["personnel"]:
            if not isinstance(member,str):
                continue
            name="".join(member.split())
            if name in names:
                records.setdefault((name,str(row["case_id"])),set()).add((depart,back,label))
    try:
        files=list((root/"tasks").glob("*.json"))
    except OSError:
        return
    for path in files:
        try:
            if path.is_symlink() or path.stat().st_size>4000000:
                continue
            data=json.loads(path.read_bytes())
            if data.get("overall_status")!="desktop_fast_completed":
                continue
            row=data["task"]
            register(row,stamp(row["case_date"],row["case_time"]),
                     stamp(row["return_date"],row["return_time"]),"救護出勤")
        except (OSError,ValueError,KeyError,TypeError,AttributeError):
            continue
    try:
        for row in json.loads((root/"cases"/"latest.json").read_bytes()).get("cases",[]):
            try:
                category=row.get("category","")
                label="火警出勤" if "火警" in category else "救護出勤" if "救護" in category else ""
                register(row,stamp(row["case_date"],row["case_time_hhmm"]),
                         datetime.fromisoformat(row["return_time"].replace("/","-")),label)
            except (ValueError,KeyError,TypeError,AttributeError):
                continue
    except (OSError,ValueError,TypeError,AttributeError):
        pass
    for p in people:
        if p["name"] not in names or sum(a["name"]==p["name"] for a in people)!=1:
            continue
        mine=[next(iter(values)) for (name,_),values in records.items() if name==p["name"] and len(values)==1]
        def reason(day,slots):
            types=set()
            for h in slots:
                at=begin+timedelta(days=int(day)-1,hours=(h-8)%24)
                types.update(label for start,finish,label in mine if start<at+timedelta(hours=1) and finish>at)
            return types.pop() if len(types)==1 else ""
        from .overtime_rules import stop_slots
        for day,rows in p.get("details",{}).items():
            for row in rows:
                if len(row)>=4 and row[0]=="停休" and not row[3] and str(row[2]).isdigit():
                    why=reason(day,stop_slots(row[1],int(row[2])))
                    if why:
                        row[3]=why
                        p.setdefault("stopReasonEvidence",{}).setdefault(day,[]).append(row[1])
        for day in p.get("gaps",{}):
            if any(str(r[0])==day for r in p.get("rest_sheet",[])):
                continue
            for h in range(8,32):
                why=reason(day,[h])
                if why:
                    p.setdefault("dispatchHours",{}).setdefault(day,{})[str(h)]=why


def review_metadata(db,month,row,result,now):
    """Keep a human acknowledgement tied to one person and the evidence reviewed."""
    if not result or row["state"]!="done":
        return
    team=db.execute("SELECT r.items,r.digest FROM team_review r JOIN team t ON r.job=t.job "
                    "WHERE r.source=? AND t.month=? AND t.mode='revision' AND t.state='ready'",
                    (row["job"],month)).fetchone()
    choices={}
    selected,files,folder=book_list(db,month)
    book=None
    if selected in files:
        try:
            path=folder/selected
            stat=path.stat()
            book=(selected,stat.st_size,stat.st_mtime_ns)
            if team and hashlib.sha256(path.read_bytes()).hexdigest()==team[1]:
                for item in json.loads(team[0]).get("items",{}).values():
                    choices.setdefault((str(item["no"]),item["name"]),[]).append(item["day"])
        except OSError:
            book=None
    reasons=day_reasons(db,month,result)
    limits=hour_limits(db,month)
    for i,p in enumerate(result["people"]):
        days=choices.get((str(p["number"]),p["name"]))
        if days:
            p["correctableDays"]=sorted(set(days))
        if not book or not p.get("personId"):
            continue
        sources=[month,fire_month(now),book,p,result.get("rule"),result.get("redDays"),limits,reasons.get(str(i))]
        ref="verified:"+hashlib.sha256(json.dumps(sources,default=str).encode()).hexdigest()
        prior=db.execute("SELECT text,revision FROM monthly_annotations WHERE month=? AND ref=?",(month,ref)).fetchone()
        p["verification"]=dict(ref=ref,revision=prior[1] if prior else 0,
                               record=json.loads(prior[0]) if prior and prior[0] else None)


def _enrich_month_result(db,month,now,result,folder,logger,*,sources=None):
    """Enrich the response copy only, without persisting display-only changes."""
    if month < fire_month(now):
        for person in result["people"]:
            settle_rest(person)
    evidence = folder / "signed_hours.json"
    signed = sources["signed_hours.json"] if sources is not None else None
    if signed is not None or (sources is None and evidence.is_file()):
        try:
            records = json.loads(signed if signed is not None else evidence.read_text("utf8"))
            for person in result["people"]:
                signed_hours(person,month,records)
        except (OSError,ValueError,TypeError,KeyError):
            logger.warning("Cannot verify signed training hours")
    histories = correction_histories(db,month,result["people"])
    for person in result["people"]:
        person["warnings"] = identity_warnings(person)
        if person.get("pending") and person["role"]!="分隊長":
            person["pending"] = [d for d in person["pending"] if not confirmed_stop(person,d)]
        history = histories.get((person["name"],person.get("personId")))
        if history:
            person["corrections"] = history
    case_evidence(folder.parent,month,result["people"])
    result["people"] = project_stops(db,month,result["people"],hour_limits(db,month))
    leave_settings(db,month,result)
    travel_review(db,month,result)
    attach_manual_notices(db,result)
    return attach_office(db,result,month,folder/"office_calendar.json", now=now, sources=sources)


_SCHEMA_CHECK = """
    SELECT COUNT(*) FROM sqlite_master
    WHERE type = 'table' AND name IN (
        'month_close', 'access', 'annual_rules', 'books', 'daily', 'hour_limits', 'months', 'notice_images',
        'notice_links', 'notice_search', 'officers', 'person_checks', 'public_reasons',
        'query_blocked', 'query_faults', 'query_progress', 'query_worker', 'rest_corrections',
        'rest_reasons', 'runs', 'team', 'team_review', 'team_selection', 'timing',
        'travel_review','training_periods','unit_months','ot_users','ot_sessions','monthly_annotations','duty_preview','preview_sources','preplan_history','smart_history','ot_operations','ot_observed'
    ) OR (type = 'index' AND tbl_name = 'notice_images'
          AND name IN ('ot_notice_queue','ot_notice_unsaved'))
"""


def _ensure_schema(db):
    # Check in SQLite rather than allocating a Python row for each table on every poll.
    # Application tables and the two partial notice indexes.
    if db.execute(_SCHEMA_CHECK).fetchone()[0] == 38:
        return
    db.execute("CREATE TABLE IF NOT EXISTS month_close (month TEXT PRIMARY KEY,job TEXT UNIQUE,state TEXT,"
               "leader TEXT,actor TEXT,lease TEXT,updated INTEGER,info TEXT,snapshot TEXT,notes TEXT,receipt TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS preview_sources (month TEXT PRIMARY KEY,job TEXT UNIQUE, "
               "lease TEXT,state TEXT,created INTEGER,checked INTEGER,payload TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS smart_history (job TEXT,token TEXT,month TEXT,stamp INTEGER,actor TEXT,"
               "source TEXT,label TEXT,result TEXT,PRIMARY KEY(job,token))")
    db.execute("CREATE TABLE IF NOT EXISTS preplan_history (job TEXT PRIMARY KEY,month TEXT NOT NULL,"
               "updated INTEGER NOT NULL,source TEXT NOT NULL,payload TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS duty_preview (month TEXT PRIMARY KEY,payload TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS ot_users (username TEXT PRIMARY KEY,role TEXT NOT NULL,digest TEXT,"
               "enabled INTEGER NOT NULL,temporary INTEGER NOT NULL,failures INTEGER NOT NULL,retry INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS ot_sessions (id TEXT PRIMARY KEY,username TEXT NOT NULL,expires INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS monthly_annotations (month TEXT, ref TEXT, text TEXT, "
               "revision INTEGER, PRIMARY KEY(month,ref))")
    db.execute("CREATE TABLE IF NOT EXISTS unit_months (month TEXT, member TEXT, name TEXT, enabled INTEGER, "
               "revision INTEGER, PRIMARY KEY(month,member))")
    db.execute("CREATE TABLE IF NOT EXISTS training_periods (id INTEGER PRIMARY KEY, revision INTEGER, active INTEGER, info TEXT)")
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
    db.execute("CREATE INDEX IF NOT EXISTS ot_notice_queue ON notice_images(created) WHERE state='queued'")
    db.execute("CREATE INDEX IF NOT EXISTS ot_notice_unsaved ON notice_images(created) WHERE saved=0")
    db.execute("CREATE TABLE IF NOT EXISTS notice_links(month TEXT,day INTEGER,person TEXT,name TEXT,"
               "token TEXT,info TEXT,PRIMARY KEY(month,day,person))")
    ensure_operations(db)


_EXPIRED_MONTH = "(state='queued' AND updated<?) OR (state='running' AND updated<?)"


def _expired_cutoffs(now):
    return now - 600, now - 1200


def _poll_payload(month, known, values, progress):
    if isinstance(known, str) and values["state"] in ("running", "queued"):
        # Include the enriched result, limits, notices and job. Only progress may vary.
        raw = json.dumps([month, values], ensure_ascii=False, separators=(",", ":"))
        tag = hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()
        if tag == known:
            return dict(progressOnly=True, reportTag=tag, job=values["job"],
                        state=values["state"], progress=progress)
        values["reportTag"] = tag
    return dict(values, progress=progress)


def preview_comparison(db,month,saved,storage):
    try:
        red = json.loads((storage()/"overtime"/"office_calendar.json").read_bytes())[month]
        if not isinstance(red,list) or not red or not all(type(i)==int and 1<=i<=31 for i in red):
            red = None
    except (OSError,ValueError,KeyError,TypeError):
        red = None
    return preview_report(month,saved,red,hour_limits(db,month),adjacent_rows(db,month))


def _make_month_reader(storage, logger, response):
    # One immutable pair per app, never a report, name or session. A race can only cause a miss.
    previous_report = None

    # Old sealed reports may lack calendar colours. Keep presentation separate
    # from the signed report and never look for a workbook on a closed read.
    try:
        calendar_days = json.loads((storage()/"overtime"/"office_calendar.json").read_bytes())
    except (OSError,ValueError):
        calendar_days = {}

    def display_days(month, result):
        days = (result or {}).get("redDays")
        if not days and isinstance(calendar_days,dict):
            days = calendar_days.get(month)
        return days if isinstance(days,list) and all(type(d)==int and 1<=d<=31 for d in days) else []

    def read_month(db, month, row, now, *, known=None):
        nonlocal previous_report
        closing=close_status(db,month)
        if closing and closing["state"] in ("queued","running","closed"):
            frozen=json.loads(closing["snapshot"])
            frozen.pop("ok",None)
            frozen.setdefault("displayDays",display_days(month,frozen.get("result")))
            frozen.update(closure=dict(state=closing["state"],info=closing["info"],job=closing["job"]))
            return response(**frozen)
        def first_row():
            saved = saved_preview(db,month)
            # Only a replacement report supersedes a readback. Timeouts and
            # cancellations advance the job clock, not the saved report stamp.
            if not saved or (row and row["result"] and saved["updated"]<=(row["stamp"] or 0)):
                return None
            return preview_comparison(db,month,saved,storage)

        if not row:
            return response(state="empty", limits=hour_limits(db, month), annual=annual_rule(db, month),
                            dutyPreview=first_row())
        timing = db.execute("SELECT elapsed FROM timing WHERE month=?", (month,)).fetchone()
        seconds = timing[0] if timing else None
        limits, annual = hour_limits(db, month), annual_rule(db, month)
        folder = storage() / "overtime"
        snapshot = sources = None
        if (isinstance(known, str) and row["state"] in ("running", "queued")
                and isinstance(row["result"], str) and row["result"]):
            try:
                snapshot, sources = _report_snapshot(db, month, row, now, folder, seconds, limits, annual)
            except (OSError, ValueError, TypeError):
                pass  # Fall back to the normal reader if a reference file cannot be read.
            if snapshot is not None and previous_report == (snapshot, known):
                return response(progressOnly=True, reportTag=known, job=row["job"], state=row["state"],
                                progress=_month_progress(db, month, row, now, worker_reported(db)))
        result = safe_result(row)
        if row["state"] == "done" and not result:
            return response(state="invalid", job=visible_job(row), result=None, limits=hour_limits(db, month), annual=annual_rule(db, month),
                            info="舊查詢資料異常，已隱藏。值班台更新後請重新查詢全隊。")
        progress = _month_progress(db,month,row,now,worker_reported(db))
        public_reasons = {}
        if result:
            public_reasons = _enrich_month_result(db,month,now,result,folder,logger,sources=sources)
            review_metadata(db,month,row,result,now)
            attach_manual_notes(db,result,month)
            adjacent=adjacent_rows(db,month)
            for person in result["people"]:
                person["resubmitDays"]=month_resubmit(person,adjacent.get(person["name"],{}))
        info = row["info"]
        if result and info and not any(p["pending"] for p in result["people"]):
            info = info.removesuffix("，仍有停休待查")
        values = dict(state=row["state"], info=info, stamp=row["stamp"],
                      seconds=seconds, job=row["job"],
                      limits=limits, annual=annual, result=result,
                      canPreviewSaved=row["state"]=="cancelled" and correction_source(row),
                      publicReasons=public_reasons, restReasons=day_reasons(db, month, result))
        if not result or row["state"] in ("done","failed","cancelled"):
            preview = first_row()
            if preview:
                values["dutyPreview"] = preview
        if result and row["state"]=="done":
            values["closeTag"]=hashlib.sha256(json.dumps(values,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
            if closing and closing["state"]=="failed":
                values["closure"]=dict(state="failed",info=closing["info"],job=closing["job"])
        if result:
            values["displayDays"]=display_days(month,result)
        payload = _poll_payload(month, known, values, progress)
        if snapshot is not None and result:
            previous_report = (snapshot, payload["reportTag"])
        return response(**payload)
    return read_month


def month_books(db, month, row, data, action, now, *, team_row, response):
    selected, files, folder = book_list(db, month)
    name = data.get("name")
    if not isinstance(name, str) or name not in files:
        abort(400)
    try:
        raw,pending = checked_book(folder,name)
        members = book_roster(raw, month)
    except WorkbookProblem:
        raise
    except Exception:
        abort(422)
    if action == "roster":
        return response(members=members,pendingRest=pending)
    active = team_row(db, now)
    if ((row and row["state"] in ("queued","running")) or
            (active and active["month"] == month and active["state"] in
             ("queued","previewing","confirmed","writing"))):
        abort(409)
    if active and active["month"] == month and active["state"] == "ready" and name != selected:
        db.execute("UPDATE team SET state='done',info='勤務表已切換，請重新預覽'")
    selected = name
    db.execute("INSERT OR REPLACE INTO books VALUES(?,?)", (month,name))
    return book_response(selected,files,folder,response,pending)


def book_response(selected,files,folder,response,pending=None):
    problem = ""
    if pending is None and selected in files:
        try:
            _,pending = checked_book(folder,selected)
        except WorkbookProblem as exc:
            problem = str(exc)
    return response(bookProblem=problem,pendingRest=pending or (),files=[dict(name=n,mtime=files[n]) for n in sorted(files)],
                    selected=selected if selected in files else "", mounted=BOOK_ROOT.is_dir())


def month_schedule(db, row, data, action, now, *, team_row, worker_release, response):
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
    if worker and active and active["state"] in ("previewing","writing") and worker["state"]!="offline":
        worker["state"] = ("unconfirmed" if worker["state"]=="idle" and now-active["updated"]>=90 else "busy")
    status=team_status(db)
    if (status and status["state"]=="failed" and row and row["state"]=="done"
            and row["month"]==status["month"] and row["command"]):
        command=json.loads(row["command"])
        if command.get("recoveryRef")==status["ref"] and len(command.get("teamDays",[]))==status["count"]:
            status.update(recovered=True,canReadback=False)
    return response(leaders=names, daily=config[0] if config else "",worker=worker,
                    current_job=visible_job(row), teamStatus=status)


def read_worker_book(db, data, team, job, lease, *, response):
    command = {}
    if team and team["job"] == job and team["lease"] == lease and team["state"] in ("previewing","writing"):
        month = team["month"]
    else:
        item = db.execute("SELECT month,command FROM months WHERE job=? AND lease=? AND state='running'",
                          (job,lease)).fetchone()
        command = json.loads(item["command"]) if item else {}
        if command.get("action") not in ("query","duty","verify","missing","restSheet","excelOnly"):
            abort(409)
        month = item["month"]
    name, files, folder = book_list(db, month)
    if name not in files:
        abort(409)
    raw = book_bytes(folder, name)
    if command.get("action") in ("excelOnly","restSheet") and "digest" in command and (name!=command["book"] or hashlib.sha256(raw).hexdigest()!=command["digest"]):
        abort(409)
    offset = data.get("offset")
    if type(offset) is not int or not 0 <= offset < len(raw):
        abort(400)
    if not offset:
        try:
            book_roster(raw, month)
        except Exception:
            abort(422)
        if team and team["job"]==job and team["state"]=="writing" and team["info"]==TEAM_WAITING_ACK:
            db.execute("UPDATE team SET info=?,updated=? WHERE job=? AND lease=? AND state='writing' AND info=?",
                       ("公務機已接收校正資料，正在讀取 Excel",int(time.time()),job,lease,TEAM_WAITING_ACK))
    return response(size=len(raw), digest=hashlib.sha256(raw).hexdigest(),
                    chunk=base64.b64encode(raw[offset:offset+786432]).decode())



def stop_history(db, month, annual):
    """Copy only saved results while holding the read transaction. Excel is read afterwards."""
    year, number = map(int,month.split("-"))
    previous = f"{year:03}-{number-1:02}" if number>1 else f"{year-1:03}-12"
    start = f"{year:03}-01" if annual else previous
    saved = []
    for row in db.execute("SELECT month,result,state FROM months WHERE month BETWEEN ? AND ? ORDER BY month",
                          (start,month)):
        data = safe_result(row)
        if not data or not data["people"]:
            continue
        key = row["month"]
        data["people"] = project_stops(db,key,data["people"],hour_limits(db,key))
        book = db.execute("SELECT name FROM books WHERE month=?",(key,)).fetchone()
        saved.append((data,row["state"],book[0] if book else None))
    return saved


def stop_summary(saved, month, annual, folder, overrides):
    from .overtime_rules import stop_report, STOP_GROUPS
    if (not isinstance(overrides,dict) or len(overrides)>256 or
            any(not re.fullmatch("[a-f0-9]{64}",k) or v not in STOP_GROUPS for k,v in overrides.items())):
        abort(400)
    try:
        calendar_data = json.loads((folder/"office_calendar.json").read_text("utf8"))
    except (ValueError,OSError):
        calendar_data = {}
    samples, notes, previous = [], [], None
    for data,state,book in saved:
        key = data["month"]
        case_evidence(folder.parent,key,data["people"])
        if not annual and key!=month:
            previous = stop_report([(data,[],None,{})],{})["months"][0]
            previous["state"] = state
            continue
        if state!="done":
            notes.append(key+" 沿用上次保存結果")
        red = data.get("redDays") or (calendar_data.get(key) if isinstance(calendar_data,dict) else None)
        if not isinstance(red,list) or not all(type(d)==int and 1<=d<=31 for d in red):
            red = None
        roster, plans = [], {}
        year, n = map(int,key.split("-"))
        name = book or f"新坡勤務表{year}年{n}月.xlsm"
        path = BOOK_ROOT/str(year)/f"{n}月"
        try:
            if Path(name).name!=name or path.is_symlink() or path.parent.is_symlink():
                raise ValueError
            raw = book_bytes(path,name)
            roster = book_roster(raw,key)
            if any("停" in v and not re.search("[○⊙]",v) for p in data["people"] for v in p["top"]):
                plans = {(str(no),who):plan for no,who,plan in book_roster(raw,key,with_hours=True)}
        except (OSError,ValueError,WorkbookProblem,HTTPException,TypeError,IndexError,KeyError):
            notes.append(key+" Excel 無法核對，班別或時段待核")
        samples.append((data,roster,red,plans))
    if not samples:
        abort(409)
    report = stop_report(samples,overrides)
    for item in report["months"]:
        absent = item["missingNumbers"]
        if absent:
            notes.append(f'{item["month"]} 名冊 {item["roster"]} 人，'+
                         "、".join(map(str,absent))+" 番缺查詢資料，未列入統計")
    available = {x["month"] for x in report["months"]}
    missing = [f"{month[:3]}-{n:02}" for n in range(1,int(month[-2:])+1)] if annual else [month]
    report.update(notes=notes,missing=[m for m in missing if m not in available],
                  previous=previous,groups=STOP_GROUPS)
    return report


def operation_workbook(rows):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    book=Workbook()
    page=book.active
    page.title="操作紀錄"
    cols=("at","finished","batch","actor","kind","source","number","name","day","before","target","after","status","reason")
    page.append(["操作時間（台灣）","完成時間","批次","操作帳號","操作類型","依據","番號","姓名","勤務日",
                 "修改前","預計修改","回查或儲存結果","狀態","原因"])
    for row in rows:
        page.append([ILLEGAL_CHARACTERS_RE.sub("",str(row[k])) for k in cols])
    for col,width in enumerate((23,23,21,18,22,36,9,16,10,46,46,46,14,50),1):
        page.column_dimensions[get_column_letter(col)].width=width
    for cells in page:
        for cell in cells:
            cell.data_type="s"
            cell.alignment=Alignment(wrap_text=True,vertical="top")
            if cell.row==1:
                cell.font=Font(color="FFFFFF",bold=True)
                cell.fill=PatternFill("solid",fgColor="15596B")
    page.freeze_panes="E2"
    page.auto_filter.ref=page.dimensions
    out=io.BytesIO()
    book.save(out)
    return out.getvalue()


def stop_workbook(report, title):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    book = Workbook()
    def sheet(name, headers, rows, widths):
        page = book.active if name=="全隊統計" else book.create_sheet()
        page.title = name
        for i,values in enumerate([headers,*rows],1):
            for j,value in enumerate(values,1):
                if isinstance(value,str):
                    value = ILLEGAL_CHARACTERS_RE.sub("",value)
                cell = page.cell(i,j,value)
                if isinstance(value,str):
                    cell.data_type = "s"
                cell.alignment = Alignment(vertical="center",wrap_text=True)
                if i==1:
                    cell.font = Font(color="FFFFFF",bold=True)
                    cell.fill = PatternFill("solid",fgColor="15596B")
            page.row_dimensions[i].height = 28 if i==1 else 36
        for i,width in enumerate(widths,1):
            page.column_dimensions[get_column_letter(i)].width = width
        page.freeze_panes = "B2"
        page.auto_filter.ref = page.dimensions
    def metrics(r):
        return [r["hours"],r["count"],r["days"],round(r["hours"]/r["days"],2) if r["days"] else "—",
                r["paid"],r["comp"],r["pending"],r["rescue"]]
    heads = ["停休時數","筆數","勤務人日","每勤務日","超勤加班費","補休","用途待核","救護"]
    rows = [[title,*metrics(report)]]+[[team,*metrics(r)] for team,r in report["teams"].items()]
    rows.extend([[m["month"]+" 截至 "+str(m["through"])+" 日",*metrics(m)] for m in report["months"]])
    rows.extend([[m+" 缺資料"] for m in report["missing"]])
    rows.extend([[n] for n in report["notes"]])
    rows.append(["無逐筆明細以人日計，衝突未計入者見明細"])
    rows.append(["未分配時段 "+str(report["unplaced"])+" 小時"])
    rows.extend([[m["month"]+" 查詢於 "+m["queried"]] for m in report["months"]])
    sheet("全隊統計",["範圍",*heads],rows,[36,15,14,14,24,14,14,14,14])
    cats = sorted(report["reasons"],key=report["reasons"].get,reverse=True)
    sheet("個人統計",["番號","姓名","班別",*heads,*[c+"時數" for c in cats]],
          [[p["number"],p["name"],"、".join(p["teams"]),*metrics(p),*[p["reasons"].get(c,0) for c in cats]]
           for p in report["people"]],[10,16,18]+[16]*(len(heads)+len(cats)))
    reasons = [[c,report["reasons"][c],f'{report["reasons"][c]/report["hours"]:.1%}',
                *[m["reasons"].get(c,0) for m in report["months"]]] for c in cats]
    sheet("原因分析",["停休原因","時數","占比",*[m["month"] for m in report["months"]]],
          reasons,[26,16,16]+[16]*len(report["months"]))
    keys = ("date","number","name","team","span","raw","hours","use","category","reason","warning","source","purposeSource")
    sheet("原始停休明細",["勤務日","番號","姓名","班別","時段","原時數","計入時數","用途","原因分類","基準表事由","查核","來源","用途來源"],
          [[e[k] for k in keys] for e in report["rows"]],[16,10,15,12,19,12,12,16,16,48,42,18,18])
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


def freeze_submitted_december(db, read, confirmation, now):
    """Import the already filed December report once, without a download job."""
    month = "115-12"
    if close_status(db, month):
        return
    row = db.execute("SELECT * FROM months WHERE month=? AND state='done'", (month,)).fetchone()
    if not row or not row["result"]:
        return
    digest = hashlib.sha256(row["result"].encode()).hexdigest()
    if confirmation != f"{row['stamp']} {digest}":
        return
    if db.execute("SELECT 1 FROM team WHERE month=? AND state IN "
                  "('queued','previewing','ready','confirmed','writing')", (month,)).fetchone():
        return
    snapshot = read(db, month, row, now)
    if not snapshot.get("closeTag") or len(snapshot["result"]["people"]) != 27:
        return
    job = secrets.token_hex(16)
    info = "115 年 12 月已送出，沿用原清冊，未重新匯出。"
    db.execute("INSERT INTO month_close VALUES(?,?,'closed','','系統','',?,?,?,'[]','')",
               (month, job, now, info, json.dumps(snapshot, ensure_ascii=False)))
    operation(db, month, now, "系統", "結案", "既有清冊", job=job, reason=info)


def apply_festival_limit(path):
    """Migrate the approved February 116 exception once, keeping an explicit reset intact."""
    if not path.is_file() or path.is_symlink():
        return
    with closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True)) as db, db:
        if db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN "
                      "('hour_limits','ot_operations')").fetchone()[0]!=2:
            return
        row=db.execute("SELECT limits FROM hour_limits WHERE year='116'").fetchone()
        if not row:
            return
        limits=json.loads(row[0])
        if limits.get("overtime")!=112 or "monthlyOvertime" in limits:
            return
        limits["monthlyOvertime"]={"02":172}
        if db.execute("UPDATE hour_limits SET limits=? WHERE year='116' AND limits=?",
                      (json.dumps(limits),row[0])).rowcount==1:
            operation(db,"116-02",int(time.time()),"系統","指定月份超勤上限","春節",
                      before=112,target=172,after=172)


def install_overtime(app, storage, admin_secret, gui_authorized):
    @app.errorhandler(WorkbookProblem)
    def invalid_book(exc):
        return jsonify(ok=False,bookProblem=str(exc)),422

    read_plan = make_plan_reader()
    try:
        root=(storage()/"overtime").resolve()
        maintain_audit(root)
        ready = True
    except (sqlite3.Error, OSError, ValueError):
        app.logger.error("Overtime database verification failed")
        ready = False
    if ready:
        try:
            apply_festival_limit(root/"audit.sqlite")
        except (sqlite3.Error,OSError,ValueError):
            app.logger.error("Overtime February limit migration failed, check month settings")

    @contextmanager
    def transaction(*, read_at=None, snapshot_only=False):
        if not ready:
            abort(503)
        root = storage() / "overtime"
        root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(root / "audit.sqlite", timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            _ensure_schema(db)
            if read_at is None:
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("BEGIN")
                if not snapshot_only and db.execute("SELECT 1 FROM months WHERE " + _EXPIRED_MONTH + " LIMIT 1",
                              _expired_cutoffs(read_at)).fetchone():
                    # Never upgrade a shared lock in place. Recheck after acquiring the writer.
                    db.rollback()
                    db.execute("BEGIN IMMEDIATE")
                    expire(db, read_at)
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

    def account_name(value):
        if not isinstance(value,str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{2,39}",value.strip()):
            return ""
        return value.strip().lower()

    def session_info(db,row):
        if row and row["secret"] and row["digest"]:
            try:
                nonce=session_signer(row["secret"]).loads(request.cookies.get("ot_session",""),max_age=idle_seconds)
                if isinstance(nonce,str) and re.fullmatch("[0-9a-f]{64}",nonce):
                    actor=db.execute("SELECT u.username,u.role,u.temporary,s.expires FROM ot_sessions s "
                                     "JOIN ot_users u ON u.username=s.username WHERE s.id=? AND s.expires>? "
                                     "AND u.enabled=1",(hashlib.sha256(nonce.encode()).hexdigest(),int(time.time()))).fetchone()
                    if actor:
                        return nonce,actor
            except BadData:
                pass
        return None,None

    def require_session(db,auth,action):
        nonce,actor=session_info(db,auth)
        if not actor or actor["temporary"]:
            abort(403)
        if actor["role"]!="owner" and action in ("restartWorker","rules","schedule"):
            abort(403)
        if actor["role"]=="viewer" and action not in ("read","leaders","books","restPlan","noticeImage","stopReport"):
            abort(403)
        return nonce

    def profile(actor):
        return dict(username=actor["username"],role=actor["role"],temporary=bool(actor["temporary"]))

    def signed_session(db,secret,actor,nonce=None):
        nonce=nonce or secrets.token_hex(32)
        now=int(time.time())
        db.execute("DELETE FROM ot_sessions WHERE expires<=?",(now,))
        db.execute("INSERT OR REPLACE INTO ot_sessions VALUES(?,?,?)",
                   (hashlib.sha256(nonce.encode()).hexdigest(),actor["username"],now+idle_seconds))
        resp=response(unlocked=True,remaining=idle_seconds,**profile(actor))
        resp.set_cookie("ot_session",session_signer(secret).dumps(nonce),
                        max_age=idle_seconds,secure=request.is_secure,httponly=True,
                        samesite="Strict",path=session_path())
        return resp

    def invalidate_session(db,row,nonce):
        if nonce:
            owner=hmac.digest(row["secret"].encode(),nonce.encode(),"sha256")
            db.execute("UPDATE team SET owner=NULL WHERE owner=?",(owner,))
            db.execute("DELETE FROM ot_sessions WHERE id=?",(hashlib.sha256(nonce.encode()).hexdigest(),))

    def valid_new(password):
        return (isinstance(password,str) and 10<=len(password)<=256 and bool(password.strip())
                and password!=admin_secret() and not re.search(r"[\ud800-\udfff]",password))

    def manage_accounts(db,action,data,actor,row):
        if not actor or actor["role"]!="owner" or actor["temporary"] or console_entry():
            abort(403)
        if action=="users":
            users=db.execute("SELECT username,role,enabled,temporary FROM ot_users WHERE role!='owner' ORDER BY username")
            return response(users=[dict(**profile(u),enabled=bool(u["enabled"])) for u in users])
        username=account_name(data.get("username"))
        if not username:
            abort(400)
        prior=db.execute("SELECT role,enabled,temporary FROM ot_users WHERE username=?",(username,)).fetchone()
        if action=="createUser":
            if prior:
                abort(409)
        elif not prior or prior["role"]=="owner":
            abort(409)
        if action=="disableUser":
            db.execute("UPDATE ot_users SET enabled=0 WHERE username=?",(username,))
        else:
            password=data.get("password")
            role=data.get("role")
            if role not in ("operator","viewer") or not valid_new(password):
                abort(400)
            if check_password_hash(row["digest"],password):
                abort(400)
            db.execute("INSERT OR REPLACE INTO ot_users VALUES(?,?,?,1,1,0,0)",
                       (username,role,generate_password_hash(password)))
        db.execute("DELETE FROM ot_sessions WHERE username=?",(username,))
        current=db.execute("SELECT role,enabled,temporary FROM ot_users WHERE username=?",(username,)).fetchone()
        value=dict(current)
        now=int(time.time())
        operation(db,fire_month(now),now,actor["username"],
                  {"createUser":"新增帳號","resetUser":"重設帳號","disableUser":"停用帳號"}[action],
                  "帳號設定",name=username,before=dict(prior) if prior else "未建立",target=value,after=value)
        return response()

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
        action=data.get("action")
        if console_entry() and action not in ("status","login","renew","lock","changePassword"):
            abort(403)
        now=int(time.time())
        with transaction() as db:
            row=db.execute("SELECT * FROM access WHERE id=1").fetchone()
            configured=bool(row and row["digest"])
            # Bind the existing password hash once. Never send the owner's login to an anonymous browser.
            owner=db.execute("SELECT username FROM ot_users WHERE role='owner'").fetchone()
            if configured and not owner:
                try:
                    seed=account_name((storage()/"overtime"/"owner_login.txt").read_text("utf-8-sig"))
                except (OSError,UnicodeError):
                    seed=""
                if seed:
                    db.execute("INSERT INTO ot_users VALUES(?,'owner',NULL,1,0,0,0)",(seed,))
                    owner=(seed,)
            nonce,actor=session_info(db,row)
            if action=="status":
                return response(configured=configured,unlocked=bool(actor),
                                remaining=max(0,actor["expires"]-now) if actor else 0,
                                **(profile(actor) if actor else {}))
            if action=="renew":
                if not actor:
                    abort(403)
                return signed_session(db,row["secret"],actor,nonce)
            if action=="lock":
                if actor:
                    operation(db,fire_month(now),now,actor["username"],"登出","帳號管理",after="已登出")
                invalidate_session(db,row,nonce)
                resp=response()
                resp.delete_cookie("ot_session",path=session_path())
                return resp
            if action in ("users","createUser","resetUser","disableUser"):
                return manage_accounts(db,action,data,actor,row)
            if action not in ("setup","login","changePassword"):
                abort(400)
            if action=="changePassword" and not actor:
                abort(403)
            username=actor["username"] if action=="changePassword" else account_name(data.get("username"))
            password=data.get("password")
            if not isinstance(password,str) or not 1<=len(password)<=256 or re.search(r"[\ud800-\udfff]",password):
                abort(400)
            user=db.execute("SELECT * FROM ot_users WHERE username=?",(username,)).fetchone()
            bucket=user if user and action!="setup" else row
            if bucket and bucket["retry"]>now:
                abort(429)
            if action=="setup":
                if not username or not valid_new(password):
                    abort(400)
                admin=admin_secret()
                valid=admin and hmac.compare_digest(admin.encode(),str(data.get("admin","")).encode("utf8","replace"))
                if valid and owner and username!=owner[0]:
                    abort(409)
            else:
                supplied=data.get("current") if action=="changePassword" else password
                if not isinstance(supplied,str) or not 1<=len(supplied)<=256 or re.search(r"[\ud800-\udfff]",supplied):
                    abort(400)
                digest=user["digest"] if user and user["role"]!="owner" else row["digest"] if configured else None
                valid=digest and check_password_hash(digest,supplied) and user and user["enabled"]
            if not valid:
                failures=(bucket["failures"] if bucket else 0)+1
                retry=now+60 if failures%5==0 else 0
                if user and action!="setup":
                    db.execute("UPDATE ot_users SET failures=?,retry=? WHERE username=?",(failures,retry,username))
                else:
                    db.execute("INSERT INTO access VALUES(1,'','',?,?) ON CONFLICT(id) DO UPDATE "
                               "SET failures=excluded.failures,retry=excluded.retry",(failures,retry))
                return jsonify(ok=False),403
            if action=="setup":
                secret=secrets.token_hex(32)
                db.execute("INSERT OR REPLACE INTO access VALUES(1,?,?,0,0)",(generate_password_hash(password),secret))
                db.execute("INSERT OR REPLACE INTO ot_users VALUES(?,'owner',NULL,1,0,0,0)",(username,))
                db.execute("DELETE FROM ot_sessions")
            else:
                secret=row["secret"]
                if action=="changePassword":
                    if not valid_new(password) or password==supplied:
                        abort(400)
                    if user["role"]=="owner":
                        db.execute("UPDATE access SET digest=? WHERE id=1",(generate_password_hash(password),))
                    else:
                        db.execute("UPDATE ot_users SET digest=?,temporary=0 WHERE username=?",
                                   (generate_password_hash(password),username))
                    db.execute("DELETE FROM ot_sessions WHERE username=?",(username,))
                db.execute("UPDATE ot_users SET failures=0,retry=0 WHERE username=?",(username,))
            invalidate_session(db,row,nonce)
            user=db.execute("SELECT * FROM ot_users WHERE username=?",(username,)).fetchone()
            operation(db,fire_month(now),now,username,{"setup":"初始設定","login":"登入","changePassword":"變更密碼"}[action],
                      "帳號管理",after="已完成")
            return signed_session(db,secret,user)

    def actor_name(db):
        auth=db.execute("SELECT * FROM access WHERE id=1").fetchone()
        actor=session_info(db,auth)[1]
        if not actor or actor["temporary"]:
            abort(403)
        return actor["username"]

    @contextmanager
    def month_log(db,month,action,data,now):
        queued={"query":"全隊查詢","duty":"勤務查詢","verify":"本人補查","missing":"缺漏補查",
                "review":"休息遞補","signed":"核准單查詢","excelOnly":"重新讀取 Excel",
                "selectedRest":"指定日期回查","rules":"年度規則","restSheet":"休息異動表"}
        actions={"selectBook":"選擇勤務表","schedule":"每日排程","cancel":"取消查詢",
                 "restartWorker":"要求重啟超勤 Worker","trainingSave":"訓練設定","trainingArchive":"封存訓練",
                 "noticeSave":"公假通報","noticeSheetSave":"公假通報","noticeEdit":"修改公假通報",
                 "noticeRemove":"移除公假通報","noticeUpload":"上傳公假通報","noticeSearch":"查詢公假通報",
                 "travelReview":"路程假確認","restReason":"休息事由","publicReason":"公假事由"}
        if action not in queued and action not in actions:
            yield
            return
        actor=actor_name(db)
        def state():
            if action=="schedule":
                r=db.execute("SELECT leader FROM daily WHERE id=1").fetchone()
                return r[0] if r and r[0] else "停用"
            if action=="selectBook":
                return book_list(db,month)[0]
            if action=="rules":
                return dict(rule=annual_rule(db,month),limits=hour_limits(db,month))
            if action.startswith("training"):
                records={}
                for key,active,info in db.execute("SELECT id,active,info FROM training_periods"):
                    record=json.loads(info)
                    people=record["members"]
                    for field in ("checks","rests"):
                        if isinstance(record.get(field),dict):
                            record[field]={people.get(k,"未識別"):v for k,v in record[field].items()}
                    record["members"]=list(people.values())
                    record["active"]=bool(active)
                    records[key]=record
                return records
            if action in ("noticeSave","noticeSheetSave","noticeEdit","noticeRemove"):
                return {(name,day):{k:v for k,v in json.loads(info).items() if k in ("title","hours","leave")}
                        for name,day,info in db.execute("SELECT name,day,info FROM notice_links WHERE month=?",(month,))}
            if action=="restartWorker":
                r=db.execute("SELECT state,restart FROM query_worker WHERE id=1").fetchone()
                return "等待重啟" if r and r[1] else r[0] if r else "離線"
            return ""
        old=state()
        row=db.execute("SELECT * FROM months WHERE month=?",(month,)).fetchone()
        if action=="travelReview" and row:
            copy=safe_result(row)
            leave_settings(db,month,copy)
            travel_review(db,month,copy)
            travel_before=next((p.get("travel",{}).get(str(data.get("day")),"") for i,p in enumerate(copy["people"])
                                if i==data.get("index")),"")
        yield
        new=state()
        batch=secrets.token_hex(16)
        saved=safe_result(row) if row else None
        people=(saved or {}).get("people",[])
        numbers={p["name"]:p["number"] for p in people}
        def record(name,day,prior,value):
            operation(db,month,now,actor,actions[action],"手動設定",job=batch,name=name,day=day,
                      number=numbers.get(name,""),before=prior,target=value,after=value)
        if action in queued:
            current=db.execute("SELECT * FROM months WHERE month=?",(month,)).fetchone()
            pending=current and (not row or row["job"]!=current["job"]) and current["state"]=="queued"
            person=people[data["index"]] if type(data.get("index"))==int and 0<=data["index"]<len(people) else {}
            prior=person.get("moves",[]) if action=="review" else old if action=="rules" else (saved or {}).get("queried","")
            target=data.get("moves") if action=="review" else dict(rule=data["rule"],limits=new["limits"]) if action=="rules" else queued[action]
            if pending:
                operation(db,month,now,actor,queued[action],data.get("book") if action=="excelOnly" else "超勤管理",
                          job=current["job"],name=person.get("name",""),number=person.get("number",""),
                          before=prior,target=target,status="處理中")
            elif action=="rules":
                operation(db,month,now,actor,queued[action],"手動設定",before=old,target=target,after=new)
            return
        if isinstance(old,dict):
            for key in sorted(old.keys()|new.keys()):
                a,b=old.get(key),new.get(key)
                if a==b:
                    continue
                if action.startswith("training"):
                    names=list(dict.fromkeys((a or {}).get("members",[])+(b or {}).get("members",[])))
                    for name in names:
                        record(name,0,a,b)
                else:
                    record(*key,a,b)
        elif action in ("restReason","publicReason","travelReview"):
            p=people[data["index"]]
            day=data["day"]
            if action=="travelReview":
                leave_settings(db,month,saved)
                travel_review(db,month,saved)
                record(p["name"],day,travel_before,p.get("travel",{}).get(str(day),""))
            else:
                result=day_reasons(db,month,saved,public=action=="publicReason")
                record(p["name"],day,data["previous"],result.get(str(data["index"]),{}).get(str(day),""))
        else:
            if action=="cancel":
                old,new=row["state"],"已取消"
            operation(db,month,now,actor,actions[action],"超勤管理",before=old,target=new,after=new)

    def expire(db, now):
        db.execute("UPDATE month_close SET state='failed',lease='',info='結案未收到回覆，請核對 NAS 後重試' "
                   "WHERE (state='queued' AND updated<?) OR (state='running' AND updated<?)", (now-120,now-300))
        db.execute("UPDATE months SET state='failed',updated=?,info='查詢逾時，請確認公務機是否上線',lease='' "
                   "WHERE " + _EXPIRED_MONTH, (now,*_expired_cutoffs(now)))

    def team_row(db, now):
        db.execute("UPDATE team SET state='failed',updated=?,lease='',info=CASE "
                   "WHEN state='confirmed' THEN '等候接單逾時，未執行。請重新預覽。' "
                   "WHEN state='ready' THEN '預覽已過期，請重新預覽。' "
                   "ELSE '逾時，請先回查，勿重送' END "
                   "WHERE (state IN ('queued','confirmed','ready') AND updated<?) "
                   "OR (state IN ('previewing','writing') AND updated<?)", (now,now-600,now-1200))
        return db.execute("SELECT * FROM team WHERE id=1").fetchone()

    @app.post("/task-entry/overtime/team", endpoint="console_ot_team")
    @app.post("/admin/overtime/team")
    def team_entry():
        payload = browser()
        window={}
        period=payload.get("month")
        if (payload.get("mode")=="revision" and payload.get("smart") is True and payload.get("action")=="preview"
                and isinstance(period,str) and re.fullmatch(r"1\d\d-(?:0[1-9]|1[012])",period)):
            today=datetime.now(TAIWAN)
            if period>f"{today.year-1911:03}-{today.month:02}":
                # Never hold a SQLite writer across the remote lookup.
                with transaction(snapshot_only=True,read_at=int(time.time())) as db:
                    require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),"team")
                    if month_locked(db,period):
                        abort(423)
                pointer=storage()/"overtime"/"adjustment_sheet.txt"
                if pointer.is_file():
                    try:
                        source=pointer.read_text("utf-8-sig").strip()
                        end=adjustment_cutoff(source,period)
                    except (OSError,ValueError):
                        return response(cutoffIssue="無法確認調假表 H9 結單時間，預排待確認，未登打。")
                    if time.time()<=end:
                        window=dict(cutoff=end,sheetSource=source)
            if payload.get("cutoffOnly") is True and not window:
                return response(useExcel=True)
        now = int(time.time())
        with transaction() as db:
            auth = db.execute("SELECT * FROM access WHERE id=1").fetchone()
            nonce = require_session(db,auth,"read" if payload.get("action")=="read" else "team")
            if payload.get("action")!="read" and isinstance(period,str) and month_locked(db,period):
                abort(423)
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
                status=team_status(db)
                if payload.get("activity") is True:
                    status["activity"]=team_activity(db,row,now,row["owner"]==owner)
                if row["mode"] in ("initial","sheetInitial") and can_confirm:
                    plan=db.execute("SELECT items FROM team_review WHERE job=?",(row["job"],)).fetchone()
                    if plan:
                        status["plan"]=json.loads(plan[0])
                if row["mode"]=="revision":
                    review=db.execute("SELECT items FROM team_review WHERE job=?",(row["job"],)).fetchone()
                    if review:
                        bundle=json.loads(review[0])
                        if "items" in bundle:
                            status.update(notes=bundle["blocked"],basis=bundle["basis"],smart={
                                k:{field:v.get(field) for field in ("kind","no","day","name","category","partner","partners","hours","old","before","target","top")}
                                for k,v in bundle["items"].items() if k in choices})
                if row["mode"]=="rest" and row["state"] in ("ready","done"):
                    info,_,excluded=status["info"].partition("\n\n無法校正\n")
                    if excluded:
                        status.update(info=info,blocked=excluded.splitlines())
                return response(**status, job=row["job"], leader=row["leader"],
                                choices=choices, changeIds=change_ids, can_confirm=can_confirm)
            month, leader, mode = (payload.get(k) for k in ("month","leader","mode"))
            if (not isinstance(month,str) or not re.fullmatch(r"1\d\d-(?:0[1-9]|1[012])", month)
                    or mode not in ("initial","sheetInitial","revision","sheet","dutyView","correct","cleanup","manual","rest","rotation","schedule")
                    or (mode in ("sheet","dutyView") and action!="preview")):
                abort(400)
            record = db.execute("SELECT names FROM officers WHERE id=1 AND updated>=?", (now-60,)).fetchone()
            if not record or leader not in json.loads(record[0]):
                abort(409)
            if action == "counts" and mode not in ("rest","rotation","schedule"):
                abort(400)
            if action in ("preview","counts"):
                if row and row["state"] in ("queued","confirmed","previewing","writing"):
                    abort(409)
                if mode not in ("revision","sheetInitial","sheet","dutyView","rest","rotation","schedule"):
                    check_selected_book(db,month)
                if action=="preview" and row and row["mode"]=="dutyView" and row["state"]=="done":
                    saved = saved_preview(db,row["month"])
                    if saved:
                        save_preview(db,row["month"],saved)
                job = secrets.token_hex(16)
                smart=mode=="revision" and payload.get("smart") is True
                if action=="preview":
                    kind={"initial":"Excel 預排預覽","sheetInitial":"GSheet 預排預覽","sheet":"GSheet 唯讀查詢",
                          "dutyView":"勤務唯讀查詢","revision":"智慧校正比對"}.get(mode,"校正預覽")
                    operation(db,month,now,actor_name(db),kind,"超勤管理",job=job,
                              status="已完成" if mode in ("rest","rotation","schedule") else "處理中")
                if smart:
                    book="" if window else revision_book(db,month)
                    if book is None or not window and book!=(payload.get("book") or ""):
                        abort(409)
                    prior=db.execute("SELECT * FROM months WHERE month=?",(month,)).fetchone()
                    use_saved=bool(book and correction_source(prior) and safe_result(prior))
                    if payload.get("restJob") and not window:
                        if not use_saved or prior["job"]!=payload["restJob"]:
                            abort(409)
                        refresh=json.loads(prior["command"])
                        if (refresh.get("action")!="restSheet" or refresh.get("book")!=book or
                                refresh.get("digest")!=hashlib.sha256(book_bytes(book_list(db,month)[2],book)).hexdigest()):
                            abort(409)
                    if not use_saved:
                        if book:
                            check_selected_book(db,month)
                        digest=hashlib.sha256(book_bytes(book_list(db,month)[2],book)).hexdigest() if book else ""
                        basis=(book or "GSheet")+" · 無有效全隊查核，僅比對預排"
                        if window:
                            close=datetime.fromtimestamp(window["cutoff"],TAIWAN)-timedelta(days=1)
                            basis=f"GSheet · {close.month}/{close.day} 24:00 結單，依輪休基準表校正"
                        bundle=dict(book=book,basis=basis,direct={},blocked=[],**window)
                        db.execute("INSERT OR REPLACE INTO team_review VALUES(1,?,?,?,?)",
                                   (job,"",digest,json.dumps(bundle,ensure_ascii=False)))
                if mode in ("rest","rotation","schedule") or (smart and use_saved):
                    prior = db.execute("SELECT * FROM months WHERE month=?", (month,)).fetchone()
                    filename, files, folder = book_list(db,month)
                    if filename not in files or filename!=payload.get("book"):
                        abort(409)
                    if action=="counts":
                        # Counts are advisory. Release the SQLite writer before parsing the workbook.
                        db.rollback()
                    raw,pending_rest = checked_book(folder,filename)
                    saved = safe_result(prior)
                    if not saved or not correction_source(prior):
                        abort(409)
                    try:
                        plans = book_roster(raw,month,with_hours=True)
                        excluded=[]
                        def candidates(kind):
                            return correction_items(saved["people"],plans,kind,int(month[:3]),saved.get("rule"),
                                                    open_month=current_duty_month(month,now),closed=month<fire_month(now),
                                                    pending_rest=pending_rest,expanded=smart,blocked=excluded if kind=="rest" and action=="preview" else None)
                        if action=="counts":
                            return response(counts={kind:len(candidates(kind)) for kind in ("rest","schedule","rotation")})
                        if smart:
                            items={}
                            for kind in ("schedule","rotation","rest"):
                                for token,item in candidates(kind).items():
                                    item["kind"]=kind
                                    items[token]=item
                        else:
                            items = candidates(mode)
                    except (ValueError,KeyError,TypeError,IndexError):
                        abort(422)
                    members = {(p["name"],p.get("personId")):p for p in saved["people"]}
                    histories = correction_histories(db,month,saved["people"])
                    for item in items.values():
                        key = (item["name"],item.get("personId","") if item.get("byName") else item.get("personId"))
                        if key not in members:
                            continue
                        item["before"] = rest_signature(members[key],item["day"])
                        records = histories.get(key,{}).get(str(item["day"]))
                        if records and item["before"] is not None and item["before"]!=records[0]["after"]:
                            item["label"] += "（校正後再次異動）"
                    if smart:
                        people={str(p["number"]):p["name"] for p in saved["people"]}
                        notes=[]
                        for text in excluded:
                            m=re.match(r"(\d+) 番　([\d、]+) 日　(.+)",text)
                            if m:
                                for day in m[2].split("、"):
                                    notes.append(dict(name=people.get(m[1],m[1]+" 番"),day=int(day),reason=m[3],advisory=True))
                        for p in saved["people"]:
                            for warning in p.get("warnings",[]):
                                m=re.match(r"(\d+)日(臨時請假|差勤待確認)：",warning)
                                if m:
                                    notes.append(dict(name=p["name"],day=int(m[1]),reason=warning))
                        by_name={p["name"]:p for p in saved["people"]}
                        for v in items.values():
                            p=by_name[v["name"]]
                            day=str(v["day"])
                            rows=p["details"].get(day,[])
                            if any(r[0]=="休息" and any(str(s).strip() for s in r[3:]) for r in rows):
                                v["lockReason"]="休息已有人工註記，請核對原始明細"
                            elif any(p.get(field,{}).get(day) for field in ("public_leave","hourly_leave","notices")):
                                v["lockReason"]="涉及請假或公假通報，請核對實際假別"
                            elif v["kind"]=="rotation" and any(r[0] not in ("輪休","月輪休","月休","停休","休息") for r in rows):
                                v["lockReason"]="輪休日含其他假別，請核對明細"
                            if v["kind"]=="rest":
                                v["category"]=("休息異動及補回" if v.get("changes") else
                                               "休息時數" if v["old"]!=len(v["hours"]) else "休息時間")
                        conversions={}
                        for p in saved["people"]:
                            for d,top in enumerate(p["top"],1):
                                if top!="連補" or not p.get("personId") or p["lower"][d-1]!="公8":
                                    continue
                                rows=p["details"].get(str(d),[])
                                refs=p.get("notices",{}).get(str(d),[])
                                if (approved_public_hours(refs)!=8 or len(rows)!=1 or len(rows[0])!=4
                                        or rows[0][0]!="連休(補休)" or rows[0][1:]!=["08–20","8",""]
                                        or any(d in r[:2] for r in p["moves"]) or any(d==r[0] for r in p.get("rest_changes",[]))
                                        or p.get("hourly_leave",{}).get(str(d))):
                                    continue
                                conversions.setdefault(p["name"],{})[str(d)]=dict(no=int(p["number"]),name=p["name"],
                                    day=d,role=p["role"],personId=p["personId"],lower="公8",top=top,target="連公")
                        bundle=dict(book=book,basis=f"{filename} · 全隊查核 {saved['queried']}",direct=items,blocked=notes,
                                    publicConversions=conversions)
                        db.execute("INSERT OR REPLACE INTO team_review VALUES(1,?,?,?,?)",
                                   (job,prior["job"],hashlib.sha256(raw).hexdigest(),json.dumps(bundle,ensure_ascii=False)))
                        db.execute("INSERT OR REPLACE INTO team VALUES(1,?,'queued',?,?,?,?,'',?,'等待智慧比對')",
                                   (job,month,leader,mode,owner,now))
                        return response(job=job)
                    choices = {k:v["label"] for k,v in items.items()}
                    db.execute("INSERT OR REPLACE INTO team_review VALUES(1,?,?,?,?)",
                               (job,prior["job"],hashlib.sha256(raw).hexdigest(),json.dumps(items,ensure_ascii=False)))
                    db.execute("INSERT OR REPLACE INTO team_selection VALUES(1,?,?,NULL)",
                               (job,json.dumps(choices,ensure_ascii=False)))
                    info = f"依 {saved['queried']} 查核結果及 {filename} 預覽，共 {len(items)} 筆候選。確認後逐筆核對，變動即跳過。"
                    if excluded:
                        info+="\n\n無法校正\n"+"\n".join(excluded)
                    if mode=="schedule" and not items:
                        info += " 僅列有明確班表假別與單一休息時段的上班、輪休差異。若總表尚未依 Excel 輪休基準表查核，請先重新查詢全隊。"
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
            if mode not in ("sheetInitial","revision"):
                check_selected_book(db,month)
            if mode in ("rest","rotation","schedule"):
                review = db.execute("SELECT * FROM team_review WHERE job=?",(row["job"],)).fetchone()
                if not review_current(db, month, review):
                    abort(409)
            if mode in ("cleanup","manual","revision","rest","rotation","schedule"):
                ids = payload.get("selected")
                if (not selection or not isinstance(ids,list) or not ids or len(ids)>1240 or
                        not all(isinstance(k,str) for k in ids) or len(ids)!=len(set(ids)) or
                        not set(ids).issubset(json.loads(selection["choices"]))):
                    abort(400)
                smart=db.execute("SELECT * FROM team_review WHERE job=?",(row["job"],)).fetchone() if mode=="revision" else None
                if smart:
                    bundle=json.loads(smart["items"])
                    items=bundle["items"]
                    from .overtime_worker_results import before_cutoff
                    if "cutoff" in bundle and not before_cutoff(bundle,time.time()):
                        abort(409)
                    if ("cutoff" not in bundle and revision_book(db,month)!=bundle["book"] or (smart["source"] and not review_current(db,month,smart))
                            or any(k not in items for k in ids)):
                        abort(409)
                    swaps=[items[k] for k in ids if items[k].get("futureSwap")]
                    if swaps:
                        from .overtime_worker_results import future_swap_current, preplan_baseline
                        baseline=preplan_baseline(db,month)
                        if not all(future_swap_current(db,month,v,now,baseline=baseline) for v in swaps):
                            abort(409)
                if mode=="rest" or smart:
                    if not smart:
                        items = json.loads(review["items"])
                    linked={(items[k]["name"],items[k]["day"]):items[k] for k in ids}
                    if any(pending_on_repayment(v.get("changes",[])) for v in linked.values()):
                        abort(409)
                    if any(v["day"] not in other.get("partners",[other.get("partner")])
                           for v in linked.values() for d in v.get("partners",[v.get("partner")]) if d
                           for other in [linked.get((v["name"],d),{})]):
                        abort(409)
                    if any(bool(items[k].get("restore")) != (month<fire_month(now))
                           for k in ids for r in items[k].get("changes",[]) if r[2]=="missed" and not r[5]):
                        abort(409)
                    blocked = over_budget([items[k] for k in ids],month,now)
                    if blocked is not None:
                        return response(overBudget=blocked)
                if smart:
                    actor=session_info(db,auth)[1]["username"]
                    db.executemany("INSERT INTO smart_history VALUES(?,?,?,?,?,?,?,?)",[
                        (row["job"],k,month,now,actor,bundle["basis"],items[k]["label"],"未確認，請回查") for k in ids])
                db.execute("UPDATE team_selection SET selected=? WHERE job=?", (json.dumps(ids),row["job"]))
            audit=db.execute("SELECT items FROM team_review WHERE job=?",(row["job"],)).fetchone()
            details=json.loads(audit[0]) if audit else {}
            actor=actor_name(db)
            basis="GSheet" if mode=="sheetInitial" else "Excel"
            records=[]
            if mode in ("initial","sheetInitial","correct") and isinstance(details,list):
                for no,name,d,top,lower,target in details:
                    records.append(("月初預排" if mode!="correct" else "暫排校正",no,name,d,
                                    {"勤務":top or "空白","差勤":lower or "空白"},target))
            elif mode in ("revision","rest","schedule","rotation") and details:
                if mode=="revision":
                    basis=details["basis"]
                    details=details["items"]
                for token in ids:
                    v=details[token]
                    kind=v.get("kind",mode)
                    title={"rest":"休息校正","schedule":"班表校正","rotation":"輪休誤登","revision":"預排異動"}[kind]
                    before={"勤務":v["top"],"差勤":v.get("lower") or "空白"}
                    if isinstance(v.get("before"),list) and (v["before"] or "休0" in v["top"]):
                        before["休息"]=hour_spans(v["before"])
                    if kind=="rest":
                        target="休息 "+hour_spans(v["hours"])
                    elif kind=="rotation":
                        target=re.sub("休[0-9]+","",v["top"])
                    else:
                        target=v.get("target") or "上班，休息 "+hour_spans(v.get("hours",[]))
                    records.append((v.get("category") or title,v["no"],v["name"],v["day"],before,target))
            if not records:
                choices=json.loads(selection["choices"]) if selection else {}
                labels=[choices[k] for k in json.loads(db.execute("SELECT selected FROM team_selection WHERE job=?",(row["job"],)).fetchone()[0] or "[]")] if selection else []
                records=[("勤務登打","","",0,"舊版未提供逐日資料",label) for label in labels or [row["info"]]]
            for kind,no,name,day,before,target in records:
                operation(db,month,now,actor,kind,basis,job=row["job"],name=name,number=no,day=day,
                          before=before,target=target,status="處理中")
            info = "已確認，等待公務機逐筆核對刪除" if mode in ("cleanup","rotation") else "已確認，等待公務機逐人登打"
            db.execute("UPDATE team SET state='confirmed', updated=?, info=?", (now,info))
            return response()

    read_month = _make_month_reader(storage, app.logger, response)

    def filing_snapshot(db, month, row, now):
        snapshot = read_month(db, month, row, now).get_json()
        selected, files, folder = book_list(db, month)
        if selected in files:
            try:
                raw, pending = checked_book(folder, selected)
                snapshot["frozenRest"] = dict(plans=read_plan(raw,month), pendingRest=pending)
            except (ValueError,OSError,KeyError,WorkbookProblem,IndexError):
                pass  # A missing workbook must not replace the official exports.
        return snapshot

    if ready:
        marker = root / "maintenance" / "submitted-11512.once"
        try:
            if marker.is_file() and not marker.is_symlink() and marker.stat().st_size <= 100:
                with app.app_context(), transaction() as db:
                    freeze_submitted_december(db, filing_snapshot, marker.read_text("ascii").strip(), int(time.time()))
                    imported = close_status(db, "115-12")
                if imported:
                    marker.rename(marker.with_suffix(".done"))
        except Exception:
            app.logger.error("Could not freeze the previously submitted December report")

    def month_closing(db, month, row, action, data, now):
        prior = close_status(db, month)
        actor = actor_name(db)
        if deployment_hold(db,storage()/"overtime"/"maintenance",now):
            abort(503)
        if action=="reopenMonth":
            if not prior or prior["state"]!="closed" or prior["job"]!=data.get("closeJob"):
                abort(409)
            db.execute("UPDATE month_close SET state='open',updated=?,info='',snapshot='',notes='' WHERE month=?",
                       (now,month))
            operation(db,month,now,actor,"解除結案","超勤管理",job=prior["job"])
            return response()
        if (month_locked(db,month) or not row or row["state"]!="done" or row["job"]!=data.get("job")
                or row["stamp"]!=data.get("stamp") or not safe_result(row)):
            abort(409)
        team=team_row(db,now)
        if team and team["month"]==month and team["state"] in ("queued","previewing","ready","confirmed","writing"):
            abort(409)
        leaders=db.execute("SELECT names FROM officers WHERE id=1 AND updated>=?",(now-90,)).fetchone()
        leader=data.get("leader")
        if not leaders or not leader or leader not in json.loads(leaders[0]):
            abort(409)
        snapshot=filing_snapshot(db,month,row,now)
        if not snapshot.get("closeTag") or snapshot["closeTag"]!=data.get("closeTag"):
            abort(409)
        people=snapshot["result"]["people"]
        notes=data.get("notes")
        if (not isinstance(notes,list) or len(notes)!=len(people)
                or not any(p["name"]==leader and p["role"] in ("副分隊長","小隊長","副小隊長","分隊長") for p in people)):
            abort(400)
        for p,group in zip(people,notes):
            if (not isinstance(group,list) or not 1<=len(group)<=256
                    or any(not isinstance(pair,list) or len(pair)!=2 or
                           not all(isinstance(v,str) and len(v)<=2048 for v in pair) or not pair[1].strip()
                           for pair in group)):
                abort(400)
        job=secrets.token_hex(16)
        db.execute("INSERT OR REPLACE INTO month_close VALUES(?,?,'queued',?,?,'',?,'等待超勤 Worker',?,?, '')",
                   (month,job,leader,actor,now,json.dumps(snapshot,ensure_ascii=False),json.dumps(notes,ensure_ascii=False)))
        operation(db,month,now,actor,"申請結案","超勤管理",job=job)
        return response()

    def close_result(db,data,now):
        record=db.execute("SELECT * FROM month_close WHERE job=? AND lease=? AND state='running'",
                          (data.get("job"),data.get("lease"))).fetchone()
        if not record:
            abort(409)
        if data["action"]=="closeProgress":
            text={"download":"正在下載兩份原檔","verify":"正在核對人員、每日勤務與時數",
                  "publish":"正在寫入 NAS 並逐檔驗證"}.get(data.get("stage"))
            if not text:
                abort(400)
            db.execute("UPDATE month_close SET info=?,updated=? WHERE job=?",(text,now,record["job"]))
            return response()
        state,location="failed",""
        info={"download":"下載失敗，請確認幹部帳號及勤務系統",
              "verify":"原檔與總表不符或格式異常，請重新查詢全隊後再結案",
              "publish":"NAS 寫入或回讀失敗，請檢查清冊資料夾"}.get(data.get("stage"),"匯出未完成")
        if data.get("success") is True:
            proofs=data.get("hashes")
            if not isinstance(proofs,list) or len(proofs)!=3 or not all(
                    isinstance(v,str) and re.fullmatch("[a-f0-9]{64}",v) for v in proofs):
                abort(400)
            year,number=record["month"].split("-")
            location=f"{year}年/{number}"
            sequence=data.get("sequence")
            if type(sequence)!=int or sequence<1:
                abort(400)
            state,info="closed",f"已結案 · 每月超勤清冊/{location} · 第 {sequence} 版"
            location=json.dumps(dict(path=location,sequence=sequence,hashes=proofs),ensure_ascii=False)
        db.execute("UPDATE month_close SET state=?,info=?,updated=?,lease='',receipt=? WHERE job=?",
                   (state,info,now,location,record["job"]))
        operation(db,record["month"],now,record["actor"],"結案完成" if state=="closed" else "結案失敗",
                  "超勤管理",job=record["job"])
        return response()

    @app.post("/task-entry/overtime/month", endpoint="console_ot_month")
    @app.post("/admin/overtime/month")
    def overtime_month():
        upload=request.headers.get("X-Notice-Upload")=="1"
        data = browser(8500000 if upload else 262144)
        if upload and data.get("action")!="noticeUpload":
            abort(400)
        if console_entry() and data.get("action") == "restartWorker":
            abort(403)
        month = data.get("month")
        if not isinstance(month,str) or not re.fullmatch(r"1\d\d-(?:0[1-9]|1[012])", month):
            abort(400)
        if data.get("action") in ("books","previewSources","previewExcel","restPlan"):
            with transaction(read_at=int(time.time()),snapshot_only=True) as db:
                require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),data["action"])
                if month_locked(db,month):
                    abort(423)
        if data.get("action")=="books":
            # Cold workbook validation can exceed SQLite's busy timeout. Close
            # even the read transaction before parsing so leaders can commit.
            with transaction(read_at=int(time.time()),snapshot_only=True) as db:
                require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),"books")
                selected,files,folder = book_list(db,month)
            return book_response(selected,files,folder,response)
        if data.get("action")=="operations":
            filters=data.get("filters",{})
            if (not isinstance(filters,dict) or set(filters)-{"actor","person","kind","status","day"}
                    or any(not isinstance(v,str) or len(v)>100 for v in filters.values())):
                abort(400)
            with transaction(read_at=int(time.time()),snapshot_only=True) as db:
                auth=db.execute("SELECT * FROM access WHERE id=1").fetchone()
                require_session(db,auth,"operations")
                rows=operation_rows(db,month,filters)
                actor=actor_name(db)
            if data.get("export") is True:
                binary=operation_workbook(rows)
                with transaction() as db:
                    if actor_name(db)!=actor:
                        abort(403)
                    operation(db,month,int(time.time()),actor,"匯出操作紀錄","操作紀錄",after=f"{len(rows)} 筆")
                return response(workbook=base64.b64encode(binary).decode("ascii"))
            return response(rows=rows)
        if data.get("action")=="preplanHistory":
            with transaction(read_at=int(time.time()),snapshot_only=True) as db:
                require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),"read")
                history = []
                for updated,source,raw in db.execute(
                        "SELECT updated,source,payload FROM preplan_history WHERE month=? ORDER BY rowid DESC",(month,)):
                    entry = json.loads(raw)
                    history.append(dict(updated=updated,source=source,mode=entry["mode"],
                                        rows=entry["firstRows"],previous=entry.get("previous",{}),changed=entry["changed"]))
                log=[dict(at=r[0],actor=r[1],source=r[2],label=r[3],result=r[4]) for r in db.execute(
                    "SELECT stamp,actor,source,label,result FROM smart_history WHERE month=? ORDER BY rowid DESC",(month,))]
                return response(history=history,corrections=log)
        if data.get("action")=="stopReport":
            annual = data.get("annual") is True
            with transaction(read_at=int(time.time()),snapshot_only=True) as db:
                require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),"stopReport")
                saved = stop_history(db,month,annual)
            report = stop_summary(saved,month,annual,storage()/"overtime",data.get("categories",{}))
            if data.get("export") is True:
                title = month+(" 年度累計" if annual else " 全隊")
                return response(workbook=base64.b64encode(stop_workbook(report,title)).decode("ascii"))
            return response(report=report)
        if data.get("action")=="previewSources":
            now=int(time.time())
            ticket=data.get("request")
            def source_snapshot(db):
                require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),"previewSources")
                saved=saved_preview(db,month)
                row=db.execute("SELECT stamp,result,state FROM months WHERE month=?",(month,)).fetchone()
                if (not saved or saved["updated"]!=data.get("updated") or
                        row and (row["state"] in ("queued","running") or
                                 row["result"] and (row["stamp"] or 0)>=saved["updated"])):
                    abort(409)
                return saved
            with transaction(read_at=now if ticket else None,snapshot_only=True) as db:
                saved=source_snapshot(db)
                ref=db.execute("SELECT * FROM preview_sources WHERE month=?",(month,)).fetchone()
                if ticket:
                    if not ref or ref["job"]!=ticket:
                        abort(409)
                else:
                    if deployment_hold(db,storage()/"overtime"/"maintenance",now):
                        abort(503)
                    if not ref or ref["state"] not in ("queued","running") or ref["created"]<=now-90:
                        ticket=secrets.token_hex(16)
                        db.execute("INSERT OR REPLACE INTO preview_sources VALUES(?,?,'','queued',?,0,'')",
                                   (month,ticket,now))
                        ref=db.execute("SELECT * FROM preview_sources WHERE month=?",(month,)).fetchone()
                    ticket=ref["job"]
                pending=ref["state"] in ("queued","running") and ref["created"]>now-90
                if pending and data.get("request"):
                    return response(request=ticket,pending=True)
                sheet=json.loads(ref["payload"]) if ref["state"]=="done" else None
                name,files,folder=book_list(db,month)
            if pending and name not in files:
                return response(request=ticket,pending=True)
            excel=None
            status="尚無 Excel" if not files else "請選擇 Excel 勤務表"
            if name in files:
                try:
                    raw=book_bytes(folder,name)
                    excel=preview_rotation(raw,month)
                    status="Excel 已核對"
                except (WorkbookProblem,HTTPException,OSError,ValueError,KeyError,IndexError,TypeError):
                    status="Excel 無法核對"
            # A display-only comparison must never change the saved duty rows or preplan baseline.
            with transaction(read_at=now,snapshot_only=True) as db:
                if source_snapshot(db)!=saved or book_list(db,month)!=(name,files,folder):
                    abort(409)
                if excel and book_bytes(folder,name)!=raw:
                    abort(409)
                if excel or sheet:
                    saved.update(source="Excel" if excel else "GSheet",reference=excel or sheet,
                                 referenceAt=now if excel else ref["checked"],referenceStale=False)
                else:
                    saved["referenceStale"]=True
                report=preview_comparison(db,month,saved,storage)
                if excel and sheet:
                    roster={n:cells for _,n,cells in sheet}
                    by_name={n:cells for _,n,cells in excel}
                    for person in report["people"]:
                        n=person["name"]
                        if n not in roster:
                            person["sheetMissing"]=True
                        elif n in by_name:
                            person["sheetDifferences"]={d:b or "上班" for d,(a,b) in
                                enumerate(zip(by_name[n],roster[n]),1) if a!=b}
                    report["sheetExtra"]=sorted(set(roster)-set(by_name))
                return response(request=ticket,pending=pending,preview=report,excel=status,
                                sheet="正在讀取 GSheet…" if pending else "GSheet 已核對" if sheet else "GSheet 未能核對")
        if data.get("action")=="previewExcel":
            now=int(time.time())
            def checked(db):
                require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),"previewExcel")
                selected,files,folder = book_list(db,month)
                saved = saved_preview(db,month)
                if not saved or selected!=data.get("book") or selected not in files:
                    abort(409)
                return saved,folder,selected
            with transaction(read_at=int(time.time()),snapshot_only=True) as db:
                saved,folder,selected = checked(db)
            path = folder/selected
            try:
                stamp = path.stat()
                raw = book_bytes(folder,selected)
                reference = preview_rotation(raw,month)
            except Exception:
                abort(422)
            with transaction() as db:
                if checked(db)!=(saved,folder,selected) or saved["updated"]!=data.get("updated"):
                    abort(409)
                try:
                    current = path.stat()
                except OSError:
                    abort(409)
                if (current.st_mtime_ns,current.st_size,current.st_ino)!=(stamp.st_mtime_ns,stamp.st_size,stamp.st_ino):
                    abort(409)
                actor=actor_name(db)
                batch=secrets.token_hex(16)
                prior={name:days for _,name,days in saved.get("reference",[])}
                operation(db,month,now,actor,"更新預排依據",selected,job=batch,before=saved.get("source",""),target="Excel",after="Excel")
                for no,name,days in reference:
                    for day,value in enumerate(days,1):
                        if name in prior and prior[name][day-1]!=value:
                            operation(db,month,now,actor,"班表來源差異",selected,job=batch,number=no,name=name,day=day,
                                      before=prior[name][day-1] or "上班",target=value or "上班",after=value or "上班")
                saved.update(reference=reference,source="Excel",referenceAt=now,referenceStale=False)
                save_preview(db,month,saved)
            return response()
        if data.get("action") == "restPlan":
            with transaction() as db:
                require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),"restPlan")
                selected, files, folder = book_list(db, month)
                if selected != data.get("name") or selected not in files:
                    abort(409)
            raw,pending = checked_book(folder,selected)
            try:
                return response(plans=read_plan(raw, month),pendingRest=pending)
            except Exception:
                abort(422)
        now = int(time.time())
        action = data.get("action")
        decoded = None
        if action == "noticeUpload":
            # Bound the expensive image validation by an authorized read. Recheck
            # the session, job and deployment hold before committing the upload.
            with transaction(read_at=now) as db:
                require_session(db,db.execute("SELECT * FROM access WHERE id=1").fetchone(),"noticeUpload")
                pending = db.execute("SELECT job FROM months WHERE month=?", (month,)).fetchone()
                if not pending or not isinstance(data.get("token",""), str):
                    abort(400)
            decoded = decode_notice_image(data)
            now = int(time.time())
        reading = action in ("read", "noticeStatus", "noticeSearchStatus", "noticeImage")
        with transaction(read_at=now if reading else None) as db, month_log(db,month,action,data,now):
            auth = db.execute("SELECT * FROM access WHERE id=1").fetchone()
            nonce = require_session(db,auth,action)
            if not reading:
                expire(db, now)
            if reading and action != "read":
                row = None  # Attachment and search status lookups do not consume the monthly report.
            else:
                row = db.execute("SELECT * FROM months WHERE month=?", (month,)).fetchone()
            if action in ("closeMonth","reopenMonth"):
                if console_entry() or session_info(db,auth)[1]["role"]!="owner":
                    abort(403)
                return month_closing(db,month,row,action,data,now)
            if action not in ("read","leaders","schedule","restartWorker","noticeImage") and month_locked(db,month):
                abort(423)
            if decoded is not None and (not row or row["job"] != pending["job"]):
                abort(409)
            if action in ("query","duty","verify","missing","review","rules","signed","selectedRest","excelOnly","restSheet","trainingSave","trainingArchive","unitMonth","acknowledge","officeNote","publicNote","manualNote","manualNoteEdit","manualNoteDelete","stopUse","leaveTimes",
                          "noticeSearch","noticeUpload") and deployment_hold(db,storage()/"overtime"/"maintenance",now):
                abort(503)
            if action=="acknowledge":
                saved=safe_result(row)
                index,reason=data.get("index"),data.get("reason")
                if (not saved or row["state"]!="done" or row["job"]!=data.get("job")
                        or row["stamp"]!=data.get("stamp") or type(index)!=int or not 0<=index<len(saved["people"])):
                    abort(409)
                if not isinstance(reason,str) or not reason.strip() or not reason.isprintable() or len(reason)>160:
                    abort(400)
                _enrich_month_result(db,month,now,saved,storage()/"overtime",app.logger)
                review_metadata(db,month,row,saved,now)
                person=saved["people"][index]
                meta=person.get("verification")
                if (not meta or meta["ref"]!=data.get("ref") or meta["revision"]!=data.get("revision")
                        or person.get("correctableDays") or person.get("pending")):
                    abort(409)
                actor=actor_name(db)
                record=dict(actor=actor,at=now,reason=reason.strip())
                db.execute("INSERT OR REPLACE INTO monthly_annotations VALUES(?,?,?,?)",
                           (month,meta["ref"],json.dumps(record,ensure_ascii=False),meta["revision"]+1))
                operation(db,month,now,actor,"查核確認","確認無誤",number=person["number"],name=person["name"],
                          before="待確認",target=reason.strip(),after=reason.strip())
                return response()
            if action in ("manualNote","manualNoteEdit","manualNoteDelete"):
                if (not row or row["state"]!="done" or row["job"]!=data.get("job")
                        or row["stamp"]!=data.get("stamp") or not (saved:=safe_result(row))):
                    abort(409)
                _enrich_month_result(db,month,now,saved,storage()/"overtime",app.logger)
                save_manual_note(db,month,now,actor_name(db),saved,data)
                return response()
            if action=="publicNote":
                saved=safe_result(row)
                if (not saved or row["job"]!=data.get("job") or row["stamp"]!=data.get("stamp")
                        or row["state"] in ("queued","running")):
                    abort(409)
                _enrich_month_result(db,month,now,saved,storage()/"overtime",app.logger)
                save_public_notes(db,month,now,actor_name(db),saved,data)
                return response()
            if action in ("officeNote","stopUse","leaveTimes"):
                text = data.get("text")
                if (not isinstance(text,str) or len(text)>160 or not text.isprintable() or
                        type(data.get("revision"))!=int or not isinstance(data.get("ref"),str)):
                    abort(400)
                saved = safe_result(row)
                if (not saved or row["job"]!=data.get("job") or row["stamp"]!=data.get("stamp")
                        or row["state"] in ("queued","running")):
                    abort(409)
                if action=="officeNote":
                    _enrich_month_result(db,month,now,saved,storage()/"overtime",app.logger)
                    matches = [label for p in saved["people"] for label in p.get("office",{}).get("labels",[])
                               if label["ref"] and label["ref"]==data["ref"]]
                elif action=="leaveTimes":
                    matches=[item for item in leave_settings(db,month,saved)
                             if item["ref"]==data["ref"] and (not text or not item["official"])]
                else:
                    if text not in ("","補休","超勤加班費"):
                        abort(400)
                    matches = [dict(c,name=p["name"],number=p["number"],day=int(d)) for p,d,c in stop_settings(db,month,saved["people"])
                               if c["ref"]==data["ref"] and (not text or c["fallback"])]
                if len(matches)!=1 or matches[0]["revision"]!=data["revision"]:
                    abort(409)
                item=matches[0]
                if action=="stopUse":
                    person=item
                    before=item["use"] or "待核"
                elif action=="leaveTimes":
                    person=next(p for p in saved["people"] if any(v is item for v in p.get("leaveTimes",{}).values()))
                    before=item["text"] or "未手動設定"
                else:
                    person=next(p for p in saved["people"] if any(v is item for v in p.get("office",{}).get("labels",[])))
                    before=[item["start"],item["end"],item["text"]]
                text = text.strip()
                if action=="leaveTimes" and text:
                    try:
                        text=normalize_leave_times(text,matches[0]["hours"])
                    except ValueError:
                        abort(400)
                if action=="officeNote":
                    label = matches[0]
                    dates = ""
                    if text:
                        start = data.get("start",label["start"])
                        end = data.get("end",label["end"])
                        try:
                            for date in (start,end):
                                if not isinstance(date,str) or datetime.fromisoformat(date).date().isoformat()!=date:
                                    abort(400)
                        except ValueError:
                            abort(400)
                        if start>end:
                            abort(400)
                        if [start,end]!=label["original"]:
                            dates = start+"/"+end
                        if text==label["default"]:
                            text = ""
                    db.execute("INSERT OR REPLACE INTO monthly_annotations VALUES(?,?,?,?)",
                               (month,"dates:"+data["ref"],dates,data["revision"]+1))
                    if label.get("anchor"):
                        db.execute("INSERT OR REPLACE INTO monthly_annotations VALUES(?,?,?,?)",
                                   (month,label["anchor"],label["ref"] if text or dates else "",data["revision"]+1))
                db.execute("INSERT OR REPLACE INTO monthly_annotations VALUES(?,?,?,?)",
                           (month,data["ref"],text,data["revision"]+1))
                stored=db.execute("SELECT text FROM monthly_annotations WHERE month=? AND ref=?",(month,data["ref"])).fetchone()[0]
                after=stored or ("待核" if action=="stopUse" else "未手動設定")
                if action=="officeNote":
                    after=[*(dates.split("/") if dates else item["original"]),stored or item["default"]]
                operation(db,month,now,actor_name(db),{"officeNote":"內勤連假備註","stopUse":"停休用途","leaveTimes":"請假時段"}[action],
                          "手動設定",number=person["number"],name=person["name"],day=item["day"],before=before,
                          target=after,after=after)
                return response()
            if action=="unitMonth":
                saved=safe_result(row)
                if (not saved or row["job"]!=data.get("job") or row["stamp"]!=data.get("stamp")
                        or row["state"] in ("queued","running")):
                    abort(409)
                if (type(data.get("enabled"))!=bool or type(data.get("revision"))!=int
                        or not isinstance(data.get("member"),str)):
                    abort(400)
                members=unit_month_members(db,saved,month)
                person=members.get(data["member"])
                if not person or data["revision"]!=person["unitRevision"]:
                    abort(409)
                operation(db,month,now,actor_name(db),"跨單位設定","手動設定",name=person["name"],number=person["number"],
                          before=bool(person.get("unitMonth")),target=data["enabled"],after=data["enabled"])
                db.execute("INSERT OR REPLACE INTO unit_months VALUES(?,?,?,?,?)",
                           (month,data["member"],person["name"],int(data["enabled"]),data["revision"]+1))
                return response()
            if action in ("trainingSave","trainingArchive"):
                save_training(db,row,data,safe_result(row))
                return response()
            if action in ("excelOnly","restSheet"):
                active = team_row(db,now)
                if (not row or row["state"] not in ("done","failed","cancelled") or not safe_result(row)
                        or row["job"]!=data.get("job") or row["stamp"]!=data.get("stamp")
                        or (active and active["state"] in ("queued","previewing","confirmed","writing"))
                        or not db.execute("SELECT 1 FROM query_worker WHERE id=1 AND updated>=? AND state IN ('idle','waiting','busy')",
                                          (now-90,)).fetchone()):
                    abort(409)
                name,files,folder = book_list(db,month)
                if name not in files or name!=data.get("book"):
                    abort(409)
                digest = hashlib.sha256(book_bytes(folder,name)).hexdigest()
                if active and active["month"]==month and active["state"]=="ready":
                    db.execute("UPDATE team SET state='done',info='Excel 重新讀取，請重新預覽' WHERE id=1")
                refresh_job=secrets.token_hex(16)
                enqueue(db,dict(action=action,month=month,book=name,digest=digest),now,refresh_job)
                if action=="restSheet":
                    return response(job=refresh_job)
                return response()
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
                owner=hmac.digest(auth["secret"].encode(),nonce.encode(),"sha256")
                if action in ("noticeSearch","noticeSearchStatus","noticeSheetSave"):
                    return response(**search_notice_api(db,row,data,owner,now))
                return response(**manual_notice_api(db,row,data,owner,now,decoded=decoded))
            if action in ("selectBook","roster"):
                return month_books(db, month, row, data, action, now, team_row=team_row, response=response)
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
                return month_schedule(db, row, data, action, now, team_row=team_row, worker_release=worker_release, response=response)
            if action == "read":
                return read_month(db, month, row, now, known=data.get("knownReport"))
            if action == "travelReview":
                if not row or row["job"]!=data.get("job") or row["state"] in ("queued","running"):
                    abort(409)
                saved = safe_result(row)
                check_person(saved,data)
                leave_settings(db,month,saved)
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
                db.execute("UPDATE months SET state='cancelled',updated=?,lease='',info='已取消' WHERE month=?", (now,month))
                return response()
            if action in ("query","duty","restSheet","missing"):
                check_selected_book(db,month)
            return queue_month_command(db, month, row, data, action, now, response=response)

    @app.post("/api/sinposmart/overtime")
    def overtime_worker():
        request_started=time.monotonic()
        if not gui_authorized():
            abort(403)
        data = body(1048576)
        now = int(time.time())
        if data.get("action") in ("personalRestReview", "personalOfficeRule"):
            with transaction(read_at=now, snapshot_only=True) as db:
                folder = storage()/"overtime"
                if deployment_hold(db, folder/"maintenance", now, signal_ready=False):
                    abort(409)
                if data["action"] == "personalOfficeRule":
                    result = personal_office_rule(db, data, folder)
                else:
                    result = personal_rest_review(db, data, now, folder)
                if db.execute("SELECT 1 FROM team WHERE month=? AND state IN ('confirmed','writing')",
                              (data["month"],)).fetchone():
                    abort(409)
                return response(**result)
        with transaction() as db:
            expire(db, now)
            team = team_row(db, now)
            hold=deployment_hold(db,storage()/"overtime"/"maintenance",now)
            if hold and data.get("action")=="claim":
                return response(task=None)
            if data.get("action") in ("closeProgress","closeResult"):
                return close_result(db,data,now)
            if data.get("action")=="noticeSearchResult":
                notice_search_result(db,data,now)
                return response()
            if data.get("action") in ("ocrChunk","ocrResult"):
                return receive_notice_ocr(db, data, now, response=response)
            if data.get("action") == "worker":
                return record_worker_state(
                    db, data, now, team, hold, worker_release=worker_release, response=response,
                )
            if data.get("action") == "claim":
                return claim_worker_job(
                    db, data, now, team, book_root=BOOK_ROOT, storage=storage, revision_book=revision_book,
                    rest_edges=rest_edges, response=response, book_block_reason=book_block_reason,
                    request_started=request_started,
                )
            job, lease = data.get("job"), data.get("lease")
            if not isinstance(job,str) or not isinstance(lease,str) or not lease:
                abort(400)
            if data.get("action") in ("team_result","failed"):
                pending=db.execute("SELECT * FROM preview_sources WHERE job=?",(job,)).fetchone()
                if pending:
                    if (pending["state"]!="running" or pending["lease"]!=lease or pending["created"]<=now-90):
                        abort(409)
                    ref=data.get("reference")
                    ok=(data["action"]=="team_result" and data.get("outcome")=="read" and
                        data.get("ready") is False and valid_rows(ref,pending["month"],reference=True))
                    db.execute("UPDATE preview_sources SET state=?,lease='',checked=?,payload=? WHERE job=?",
                               ("done" if ok else "failed",now,json.dumps(ref,ensure_ascii=False) if ok else "",job))
                    return response()
            if data.get("action") == "book":
                return read_worker_book(db, data, team, job, lease, response=response)
            if team and team["job"] == job:
                if data.get("action")=="revisionSource":
                    if team["mode"]!="revision" or team["state"]!="writing" or team["lease"]!=lease:
                        abort(409)
                    review=db.execute("SELECT items FROM team_review WHERE job=?",(job,)).fetchone()
                    bundle=json.loads(review[0]) if review else {}
                    if "cutoff" in bundle:
                        from .overtime_worker_results import before_cutoff
                        if not before_cutoff(bundle,time.time()):
                            abort(409)
                        return response(revisionBook="")
                    current = revision_book(db,team["month"])
                    if current is None:
                        abort(409)
                    return response(revisionBook=current)
                return record_team_result(db, team, data, now, job, lease, response=response)
            row = db.execute("SELECT * FROM months WHERE job=? AND lease=? AND state='running'",(job,lease)).fetchone()
            if not row:
                abort(409)
            phase = data.get("action")
            if phase in ("progress","failed"):
                record_month_progress(db, row, data, now, job, phase)
            elif phase == "done":
                command = json.loads(row["command"])
                if command["action"]=="excelOnly" or command["action"]=="restSheet" and "digest" in command:
                    try:
                        name,files,folder = book_list(db,row["month"])
                        same = (name in files and name==command["book"] and
                                hashlib.sha256(book_bytes(folder,name)).hexdigest()==command["digest"])
                    except (WorkbookProblem,OSError,HTTPException):
                        same = False
                    if not same:
                        db.execute("UPDATE months SET state='failed',lease='',updated=?,info=? WHERE job=?",
                                   (now,"Excel 在比對期間變更或無法讀取，已保留原總表，請重新讀取",job))
                        return response()
                if command["action"] in ("query","duty","restSheet","missing"):
                    reason = book_block_reason(db,row["month"])
                    if reason:
                        db.execute("UPDATE months SET state='failed',lease='',updated=?,info=? WHERE job=?",
                                   (now,reason,job))
                        return response()
                return finish_month_job(db, row, data, now, job, response=response)
            else:
                abort(400)
            return response()


def normalize_leave_times(text,hours):
    spans=[]
    for part in re.split("[、,，]",text):
        m=re.fullmatch(r"\s*(\d{1,2})(?::00)?\s*[-~～–]\s*(\d{1,2})(?::00)?\s*",part)
        if not m:
            raise ValueError
        start,end=map(int,m.groups())
        if start>23 or end>24:
            raise ValueError
        start+=24 if start<8 else 0
        end+=24 if end<=8 else 0
        if start>=end or any(start<b and end>a for a,b in spans):
            raise ValueError
        spans.append((start,end))
    if hours is not None and sum(b-a for a,b in spans)!=hours:
        raise ValueError
    return "、".join(f"{a%24:02}-{b%24:02}" for a,b in sorted(spans))


def manual_note_members(result):
    # Keep notes with one verified identity across queries, even if numbers change.
    from collections import Counter
    people=result["people"]
    ids=[p.get("personId") or p.get("trainingId") for p in people]
    counts=Counter(ids)
    return {hashlib.sha256(json.dumps([key,p["name"]]).encode()).hexdigest():p
            for key,p in zip(ids,people) if key and counts[key]==1}


def attach_manual_notes(db,result,month):
    for p in result["people"]:
        p.pop("manualMember",None)
        p.pop("manualNotes",None)
    members=manual_note_members(result)
    for member,p in members.items():
        p["manualMember"]=member
    for ref,text,revision in db.execute("SELECT ref,text,revision FROM monthly_annotations WHERE month=? "
                               "AND ref LIKE 'manual:%' ORDER BY rowid",(month,)):
        _,member,day,_=ref.split(":")
        if member in members:
            members[member].setdefault("manualNotes",[]).append(
                dict(day=int(day),date=f"{month[-2:]}/{int(day):02}",text=text,ref=ref,revision=revision))


def save_manual_note(db,month,now,actor,result,item):
    members=manual_note_members(result)
    action=item.get("action","manualNote")
    before=""
    if action in ("manualNoteEdit","manualNoteDelete"):
        old,revision=item.get("ref"),item.get("revision")
        if (not isinstance(old,str) or not re.fullmatch(r"manual:[a-f0-9]{64}:[1-9][0-9]?:[a-f0-9]{64}",old)
                or type(revision)!=int or not 0<revision<2**53):
            abort(400)
        _,key,prior_day,_=old.split(":")
        prior=members.get(key)
        match=(month,old,revision)
        criteria=" WHERE month=? AND ref=? AND revision=?"
        row=db.execute("SELECT text FROM monthly_annotations"+criteria,match).fetchone()
        if not prior or not row:
            abort(409)
        before=f"{prior['number']} 番 {prior['name']} {month[-2:]}/{int(prior_day):02} {row[0]}"
        if action=="manualNoteDelete":
            if not db.execute("DELETE FROM monthly_annotations"+criteria,match).rowcount:
                abort(409)
            operation(db,month,now,actor,"刪除手動備註","手動新增",number=prior["number"],name=prior["name"],
                      day=int(prior_day),before=before)
            return
    member,day,text=item.get("member"),item.get("day"),item.get("text")
    year,m=map(int,month.split("-"))
    if (not isinstance(member,str) or type(day)!=int or not 1<=day<=calendar.monthrange(year+1911,m)[1]
            or not isinstance(text,str) or not text.strip() or not text.isprintable() or len(text)>160):
        abort(400)
    person=members.get(member)
    if not person:
        abort(409)
    text=text.strip()
    ref=f"manual:{member}:{day}:{hashlib.sha256(text.encode()).hexdigest()}"
    # A deleted note can be added again with the same ref. Keep old dialogs stale.
    version=secrets.randbits(48)+2
    if action=="manualNoteEdit":
        if ref==old:
            return
        changed=db.execute("UPDATE OR IGNORE monthly_annotations SET ref=?,text=?,revision=?"+criteria,
                           (ref,text,version,*match))
        kind="修改手動備註"
    else:
        changed=db.execute("INSERT OR IGNORE INTO monthly_annotations VALUES(?,?,?,?)",(month,ref,text,version))
        kind="手動新增備註"
    if not changed.rowcount:
        abort(409)
    operation(db,month,now,actor,kind,"手動新增",number=person["number"],name=person["name"],
              day=day,before=before,after=text)


def note_anchor(month,member,day,kind):
    return "note:"+hashlib.sha256(json.dumps([month,member,day,kind]).encode()).hexdigest()


def note_override(wording,ref,anchor):
    previous=wording.get(anchor,("",0))[0]
    text,revision=wording.get(ref,("",0))
    if previous and previous!=ref and not revision:
        return wording.get(previous,("",0))[0],revision,previous
    return text,revision,""


def public_note_choices(person,month,member,wording,reasons):
    """Use the same unedited groups as monthlyEvents, including split duty intervals."""
    if not member:
        return {}
    def clean(value):
        return re.sub(r"[\t\r\n]+"," ",str(value or "")).strip()
    notes={}
    for day,(upper,lower) in enumerate(zip(person["top"],person["lower"]),1):
        d=str(day)
        if person.get("travel",{}).get(d) in ("auto","confirmed","provisional"):
            continue
        groups={}
        for row in person["details"].get(d,[]):
            if len(row)>=4 and "公假" in row[0]:
                groups.setdefault((row[0],row[3] or ""),[]).append(row[1:3])
        if not groups:
            if not re.search("[公□●路]",upper+lower):
                continue
            groups[("","")]=[]
        training=person.get("training",{}).get(d,{})
        entered=(reasons.get(d) if upper.strip()=="連公" else "") or (
            training.get("title") if training.get("public") else "")
        sources=[n for n in person.get("notices",{}).get(d,[]) if n.get("source") and not n.get("linkedDay") and not n.get("travel")]
        titles="、".join(dict.fromkeys(clean(n.get("title")) for n in sources if clean(n.get("title"))))
        for (kind,why),intervals in groups.items():
            label=kind.strip()
            confirmed="、".join(dict.fromkeys(clean(n.get("title")) for n in sources
                                            if (n.get("state")=="符合" or n.get("manual")) and clean(n.get("title"))))
            reason=entered or confirmed or clean(why) or titles or "事由待補"
            if kind and "●" in upper and re.search("健康檢查|健檢",why):
                original="不算服勤時數公假 健康檢查"
            elif label in ("連休(公假)","連休（公假）","連休公假"):
                original="連休公假 "+reason
            elif sources or (label in ("公假","輪休公假") and training.get("public") and clean(training.get("reference"))):
                original=(label or "公假")+" "+reason
            elif not kind:
                original="公假類 "+clean(lower or upper)+" "+(entered or "事由待補")
            else:
                try:
                    hours=f"{sum(float(h) for _,h in intervals):g}"
                except (TypeError,ValueError):
                    hours="0"
                times="、".join(re.sub("[~～–—]","-",re.sub(r":00\b","",str(t or ""))) for t,_ in intervals)
                original=f"{clean(kind)}{hours if hours!='0' else '待核'}小時({times})   "+(entered or clean(why) or "事由待補")
            identity=["publicNote",month,member,day,kind,why,intervals,original]
            ref=hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            anchor=note_anchor(month,member,day,["public",kind]) if sum(k==kind for k,_ in groups)==1 else ""
            text,revision,prior=note_override(wording,ref,anchor)
            if prior:
                person.setdefault("noteChanges",[]).append(day)
            notes.setdefault(d,[]).append(dict(kind=kind,why=why,day=day,ref=ref,revision=revision,
                                                anchor=anchor,sourceChanged=bool(prior),
                                                original=original,text=text,custom=bool(text)))
    return notes


def save_public_notes(db,month,now,actor,saved,data):
    """Validate the whole selection before changing any display text or writing the audit."""
    items,text=data.get("items"),data.get("text")
    if (not isinstance(items,list) or not 1<=len(items)<=96 or not isinstance(text,str)
            or len(text)>160 or not text.isprintable() or (text and not text.strip())):
        abort(400)
    available={v["ref"]:(p,v) for p in saved["people"] for group in p.get("publicNotes",{}).values() for v in group}
    chosen={}
    for item in items:
        if (not isinstance(item,dict) or not isinstance(item.get("ref"),str) or item["ref"] in chosen
                or type(item.get("revision"))!=int or not isinstance(item.get("original"),str)):
            abort(400)
        pair=available.get(item["ref"])
        if not pair or any(item[k]!=pair[1][k] for k in ("original","revision")):
            abort(409)
        chosen[item["ref"]]=pair
    person,first=next(iter(chosen.values()))
    if any(p is not person or v["original"]!=first["original"] or v["text"]!=first["text"]
           for p,v in chosen.values()):
        abort(409)
    batch=secrets.token_hex(16)
    custom=text.strip() if text.strip()!=first["original"] else ""
    for ref,(_,v) in chosen.items():
        db.execute("INSERT OR REPLACE INTO monthly_annotations VALUES(?,?,?,?)",
                   (month,ref,custom,v["revision"]+1))
        if v.get("anchor"):
            db.execute("INSERT OR REPLACE INTO monthly_annotations VALUES(?,?,?,?)",
                       (month,v["anchor"],ref if custom else "",v["revision"]+1))
        after=custom or v["original"]
        operation(db,month,now,actor,"公假備註","手動設定" if custom else "還原原文",
                  job=batch,number=person["number"],name=person["name"],day=v["day"],
                  before=v["text"] or v["original"],target=after,after=after)


def leave_settings(db,month,result):
    """Overlay the web view only. Official periods always win."""
    if db is None:
        return []
    saved={ref:(text,rev) for ref,text,rev in db.execute(
        "SELECT ref,text,revision FROM monthly_annotations WHERE month=?",(month,))}
    choices=[]
    for member,p in unit_month_members(db,result,month).items():
        for day,(top,low) in enumerate(zip(p["top"],p["lower"]),1):
            hourly=re.findall(r"[補△請](\d+)",top) if re.fullmatch(r"(?:[休補△請]\d+\s*)+",top.strip()) else []
            if not hourly and "公" not in low+top:
                continue
            key=str(day)
            field="hourly_leave" if hourly else "public_leave"
            amounts=re.findall(r"公假?(\d+)",low)
            hours=sum(map(int,hourly)) if hourly else sum(map(int,amounts)) if amounts else None
            rows=[r[:3] for r in p.get("details",{}).get(key,[])]
            identity=json.dumps(["leave",month,member,p["name"],day,top,low,rows])
            ref=hashlib.sha256(identity.encode()).hexdigest()
            text,revision=saved.get(ref,("",0))
            official=p.get(field,{}).get(key,[])
            conflict=False
            if text and official:
                try:
                    conflict=normalize_leave_times("、".join(official).replace("翌日","").replace("07:59","08"),hours)!=text
                except ValueError:
                    conflict=True
            elif text:
                p.setdefault(field,{})[key]=[
                    ("翌日 " if not hourly and int(span[:2])<8 else "")+span
                    for span in text.split("、")]
            item=dict(ref=ref,revision=revision,day=day,hours=hours,text=text,
                      official=official,conflict=conflict)
            p.setdefault("leaveTimes",{})[key]=item
            choices.append(item)
    return choices


def unit_month_members(db,result,month,roster=None):
    """Scope an unavailable attendance source to a single month and unique verified identity."""
    from .overtime_attendance import training_roster
    from collections import Counter
    if roster is None:
        roster=training_roster(result,training_records(db))
    counts=Counter(p.get("trainingId") or p.get("personId") for p in result["people"])
    saved={key:(name,bool(enabled),rev) for key,name,enabled,rev in db.execute(
        "SELECT member,name,enabled,revision FROM unit_months WHERE month=?",(month,))}
    members={}
    for p in result["people"]:
        p.pop("unitMonth",None)
        p.pop("unitRevision",None)
        key=p.get("trainingId") or p.get("personId")
        if not key or counts[key]!=1 or roster.get(key) is not p:
            continue
        name,enabled,revision=saved.get(key,(p["name"],False,0))
        if name==p["name"]:
            p["unitRevision"]=revision
            if enabled:
                p["unitMonth"]=True
            members[key]=p
    return members


def attach_office(db, result, month, calendar_file, *, now=None, sources=None):
    y,m = map(int,month.split("-"))
    first = datetime(y+1911,m,1)
    records = training_records(db)
    roster=attach_training(result,records,month)
    unit_month_members(db,result,month,roster)
    for p in result["people"]:
        if p.get("trainingId") and not p.get("personId"):
            p["warnings"]=["未連結差勤帳號，已略過本人補查" if w=="固定身分待核，已略過本人補查" else w
                           for w in p.get("warnings",[]) if w!="固定身分待核，未連結跨月資料"]

    def report_key(p):
        return staff_key(p) if p.get("personId") else (p["name"],p["trainingId"]) if p.get("trainingId") else None

    def adjacent(date):
        key = f"{date.year-1911}-{date.month:02}"
        saved = safe_result(db.execute("SELECT month,result FROM months WHERE month=?",(key,)).fetchone())
        if saved:
            attach_manual_notices(db,saved)
            attach_training(saved,records,key)
            for index,reasons in day_reasons(db,key,saved,public=True).items():
                saved["people"][int(index)]["publicReasons"] = reasons
        members = {}
        if not saved:
            return members
        for p in result["people"]:
            identity = report_key(p)
            if not identity:
                continue
            matches = [q for q in saved["people"] if q["name"]==p["name"] and report_key(q)]
            exact = [q for q in matches if report_key(q)==identity]
            if len(exact)==1:
                members[identity] = exact[0]
            elif (len(matches)==1 and not (p.get("personId") and matches[0].get("personId"))
                  and sum(q["name"]==p["name"] for q in result["people"])==1
                  and sum(q["name"]==p["name"] for q in saved["people"])==1):
                members[identity] = matches[0]
        return members
    previous = first-timedelta(days=1)
    before = adjacent(previous)
    if f"{previous.year-1911:03}-{previous.month:02}" < fire_month(time.time() if now is None else now):
        for p in result["people"]:
            prior = before.get(report_key(p))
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
    try:
        raw = calendar_file.read_text("utf8") if sources is None else sources["office_calendar.json"]
        official = json.loads(raw).get(month) if raw is not None else None
        if not isinstance(official,list) or not all(type(d)==int and 1<=d<=31 for d in official):
            official = None
    except (OSError,ValueError,AttributeError):
        official = None
    conflicts = set(red)^set(official) if red and official else set()
    if not red:
        red = official or None
        source = "人事行政總處辦公日曆" if red else "待查"
    limits = hour_limits(db,month)
    reasons = day_reasons(db,month,result,public=True)
    wording = {ref:(text,revision) for ref,text,revision in db.execute(
        "SELECT ref,text,revision FROM monthly_annotations WHERE month=?",(month,))}
    for index,p in enumerate(result["people"]):
        key = report_key(p)
        if p.get("personId"):
            adjacent_travel(p,before.get(key),after.get(key))
        person = dict(p,publicReasons=reasons.get(str(index),{}),calendarConflicts=conflicts)
        public_notes=public_note_choices(p,month,key,wording,person["publicReasons"])
        if public_notes:
            p["publicNotes"]=public_notes
        info = office_leave(person,month,red,before.get(key),after.get(key),
                            limits.get("leaveDays",7),limits.get("publicMin",8))
        if any(info.values()):
            labels = []
            for day,left,right,body,training in info.pop("summaries",[]):
                span = f"{left:%m/%d}-{right:%m/%d}"
                identity = json.dumps([month,key,span,body])
                ref = hashlib.sha256(identity.encode()).hexdigest() if key else ""
                # Keep the original wording in the identity so existing date and text overrides still resolve.
                anchor=note_anchor(month,key,day,["office",training]) if key else ""
                text,revision,prior=note_override(wording,ref,anchor)
                if prior:
                    p.setdefault("noteChanges",[]).append(day)
                body = body.replace("接續","接著")
                text = text.replace("接續","接著")
                original = [left.date().isoformat(),right.date().isoformat()]
                dates = wording.get("dates:"+(prior or ref),("",0))[0]
                start,end = dates.split("/") if dates else original
                display = start[5:].replace("-","/")+"-"+end[5:].replace("-","/")
                if dates and not text:
                    body = body.removesuffix("（跨月）").removesuffix("(跨月)")
                    if start[:7]!=end[:7]:
                        body += "（跨月）"
                labels.append(dict(day=day,span=display,text=text or body,default=body,training=training,
                                   start=start,end=end,original=original,custom=bool(text or dates),
                                   ref=ref,revision=revision,anchor=anchor,sourceChanged=bool(prior)))
            info["labels"] = labels
            info["approvedHours"] = {day:approved_public_hours(refs)
                                     for day,refs in p.get("notices",{}).items() if int(day) in info["days"]}
            p["office"] = dict(info,source=source)
    return reasons
