"""Attach manual notices, keep revision links and validate search and image requests."""

import base64
import hashlib
import io
import calendar
import json
import re
import secrets

from flask import abort

from .overtime_attendance import notice_span, travel_duty_matches
from .overtime_corrections import correction_source
from .overtime_rules import staff_key, safe_result, stop_slots, valid_notices


def _public_then_comp(person,day,end,lower):
    """Only split a mixed cell when duty details prove one separate, adjacent comp leave."""
    match = re.fullmatch(r"公"+str(end-8)+r"\s*補([1-9]|1\d|2[0-3])",lower)
    if not match:
        return False
    hours = int(match[1])
    key = str(day)
    hourly = person.get("hourly_leave",{}).get(key,[])
    if hourly:
        finish = end+hours
        expected = {f"{end:02}-{finish:02}"} if finish<=24 else set()
        if finish>=24:
            expected.add(f"{end:02}-翌日 {finish-24:02}")
        if len(hourly)!=1 or hourly[0].replace(":00","").replace("–","-") not in expected:
            return False
    symbols = {"休息":"休","公假":"公","補休":"補"}
    parts,occupied,comp = [],set(),[]
    for row in person["details"].get(key,[]):
        if len(row)<3 or row[0] not in symbols or not re.fullmatch(r"[1-9]|1\d|2[0-4]",str(row[2])):
            return False
        slots = stop_slots(row[1],int(row[2]))
        if not slots or occupied.intersection(slots):
            return False
        occupied.update(slots)
        start = slots[0] if slots[0]>=8 else slots[0]+24
        finish = start+len(slots)
        if finish>32 or (row[0]=="公假" and finish>end):
            return False
        if row[0]=="補休":
            comp.append((start,len(slots)))
        parts.append((start,symbols[row[0]]+str(row[2])))
    top = "".join(person["top"][day-1].split())
    return comp==[(end,hours)] and top=="".join(label for _,label in sorted(parts))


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
        cell = lower[day-1].strip() if len(lower)>=day else ""
        if cell!="公"+str(expected) and not (split and not actual and len(prior)==1
                                            and _public_then_comp(person,day,end,cell)):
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


def read_ocr_chunk(db, token, lease, offset, now):
    # The caller holds one transaction for the lease check and the actual read.
    item = db.execute("SELECT rowid,length(raw) FROM notice_images "
                      "WHERE token=? AND lease=? AND state='running' AND saved=0 AND created>=?",
                      (token, lease, now-180)).fetchone()
    if not item:
        abort(409)
    rowid, size = item
    if type(offset) is not int or size is None or not 0 <= offset < size:
        abort(400)
    count = min(524288, size-offset)
    if hasattr(db, "blobopen"):
        with db.blobopen("notice_images", "raw", rowid, readonly=True) as stream:
            stream.seek(offset)
            return size, stream.read(count)
    part = db.execute("SELECT substr(raw,?,?) FROM notice_images WHERE rowid=?",
                      (offset+1, count, rowid)).fetchone()
    return size, part[0]


def receive_notice_ocr(db, data, now, *, response):
    token,lease=data.get("token"),data.get("lease")
    if not isinstance(token,str) or not isinstance(lease,str) or not lease:
        abort(400)
    if data["action"]=="ocrChunk":
        size, chunk = read_ocr_chunk(db, token, lease, data.get("offset"), now)
        return response(size=size,chunk=base64.b64encode(chunk).decode())
    if not db.execute("SELECT 1 FROM notice_images WHERE token=? AND lease=? AND state='running' "
                      "AND saved=0 AND created>=?",(token,lease,now-180)).fetchone():
        abort(409)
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


def decode_notice_image(data):
    from PIL import Image
    if not isinstance(data.get("image"),str):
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
    return mime, raw


def manual_notice_api(db,row,data,owner,now,*,decoded=None):
    month,action=data["month"],data["action"]
    token=data.get("token","")
    if not isinstance(token,str):
        abort(400)
    if action=="noticeUpload":
        if not row:
            abort(400)
        mime, raw = decoded if decoded is not None else decode_notice_image(data)
        db.execute("DELETE FROM notice_images WHERE saved=0 AND created<?",(now-86400,))
        if db.execute("SELECT count(*) FROM notice_images WHERE saved=0 AND created>?",(now-3600,)).fetchone()[0]>=30:
            abort(429)
        token=secrets.token_hex(24)
        state="queued" if data.get("ocr") is True else "manual"
        db.execute("INSERT INTO notice_images VALUES(?,?,?,?,?,?,?,0,'','{}')",
                   (token,month,owner,now,mime,raw,state))
        return dict(token=token,state=state)
    columns = "saved,owner,created,state,fields"
    if action == "noticeImage":
        columns += ",mime,raw"
    image=db.execute("SELECT "+columns+" FROM notice_images WHERE token=? AND month=?",(token,month)).fetchone()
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
