"""Isolated SQLite transaction and month polling regression tests."""

import contextlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


class OvertimePreviewTests(unittest.TestCase):
    def test_safe_expanded_rest_and_partial_payments(self):
        from ambulance_bot.overtime_corrections import correction_items
        p=dict(name="甲",number="23",personId="a"*32,role="隊員",top=["休2","休2","休2"],lower=[""]*3,
               workdays=3,rest_total=6,moves=[],warnings=[],details={str(d):[["休息","10–12","2",""]] for d in (1,2,3)})
        plan={1:[10,11],2:[10,11,12],3:[10,11,12]}
        def review():
            return list(correction_items([p],[(23,"甲",plan)],"rest",115,open_month=True,expanded=True).values())
        self.assertTrue(all(x["exact"] for x in review()))
        p["rest_sheet"]=[[1,1,"勤務",2],[1,1,"勤務",3]]
        p["rest_changes"]=[]
        for d in (2,3):
            why=["勤務","2026-12-01",f"2026-12-0{d}"]
            p["rest_changes"].extend([[1,[8+d],"missed",*why],[d,[12],"paid",*why]])
        self.assertEqual([v["partners"] for v in review()],[[2,3],[1,3],[1,2]])
        p["details"]["2"][0][3]="人工註記"
        self.assertFalse(review())

    def test_custom_note_changes_keep_manual_text(self):
        from ambulance_bot.overtime_web import public_note_choices
        p=dict(top=["公8"],lower=["公"],details={"1":[["公假","08–16","8","訓練"]]})
        def note(data):
            return public_note_choices(p,"115-12",("甲","id"),data,{})["1"][0]
        old=note({})
        p["details"]["1"][0][3]="新訓練"
        new=note({old["ref"]:("人工內容",1),old["anchor"]:(old["ref"],1)})
        self.assertEqual(new["text"],"人工內容")
        self.assertEqual(p["noteChanges"],[1])
        self.assertNotEqual(old["ref"],new["ref"])

    def test_review_case_overnight(self):
        from ambulance_bot.overtime_web import case_evidence
        with tempfile.TemporaryDirectory() as tmp:
            tasks=Path(tmp)/"tasks"
            tasks.mkdir()
            row={"overall_status":"desktop_fast_completed","task":dict(personnel=["甲"],case_id="1",
                 case_date="2026/12/31",case_time="2350",return_date="2027/01/01",return_time="0930")}
            (tasks/"case.json").write_text(json.dumps(row),encoding="utf8")
            p=dict(name="甲",gaps={},details={"1":[["停休","08-10","2",""]]},approvals={})
            case_evidence(Path(tmp),"116-01",[p])
            self.assertEqual(p["details"]["1"][0][3],"救護出勤")
            self.assertEqual(p["details"]["1"][0][1],"08-10")

    def test_review_case_inference(self):
        from ambulance_bot.overtime_rules import estimate_stops
        p=dict(top=["○停2停4","○停8"],lower=["停6","停8"],stats={},approvals={},details={
            "1":[["停休","08-10","2",""],["停休","10-14","4",""]],"2":[["停休","08-16","8",""]]},
            workdays=0,rest_total=0,basic_hours=0,duty_hours=14,overtime_hours=4)
        self.assertEqual(estimate_stops(p,{})["cases"]["1"],["補休","超勤加班費"])
        self.assertEqual(estimate_stops(p,{})["days"],{"2":"補休"})
        self.assertFalse(estimate_stops(dict(p,overtime_hours=3),{})["days"])

    def test_review_fire_month_and_mixed_duty(self):
        from ambulance_bot.overtime_queue import due_months
        from ambulance_bot.overtime_worker_results import preview_report
        now=datetime(2027,1,1,2,tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual([m for _,m in due_months(now.timestamp())],["115-12"])
        self.assertEqual(due_months(now.timestamp()),due_months((now+timedelta(hours=6)).timestamp()))
        self.assertEqual([m for _,m in due_months((now+timedelta(days=1)).timestamp())],["116-01","115-12"])
        for code,alert in [("休1休1",True),("休1公7休2",True),("○停8",False),("公",False),("休2補8",False)]:
            saved=dict(firstRows=[[1,"甲",[code,"補"]+["休2"]*29]],updated=10,leaveAtEight={"甲":{"2":"補休 08–12"}})
            self.assertEqual(bool(preview_report("116-01",saved,None,{}, {})["people"][0]["resubmit"]),alert,code)

    def test_month_resubmit_uses_actual_leave_window_and_end_of_shift(self):
        from ambulance_bot.overtime_worker_results import month_resubmit
        def check(prior="休2",kind="補休",span="08–20",records=None):
            p=dict(top=[prior,"補"],details={"1":records or [],"2":[[kind,span,"8"]]})
            return month_resubmit(p,{})
        self.assertEqual(check(),[2])
        for kind in ("輪休","月輪休","月補","消防節假","停休","休息","連休(輪休)"):
            self.assertEqual(check(kind=kind),[])
        for prior in ("○","連○","⊙","公","消","○停1"):
            self.assertEqual(check(prior),[])
        self.assertEqual(check(span="12–20"),[])
        self.assertEqual(check(span="08:30–16"),[])
        self.assertEqual(check("休1公7休2",records=[["公假","09–16","7"]]),[2])
        self.assertEqual(check("休2公8",records=[["公假","00–08","8"]]),[])
        first=dict(top=["△"],details={"1":[["請休","08–20","8"]]})
        self.assertEqual(month_resubmit(first,{}),[])
        self.assertEqual(month_resubmit(first,{"previous":["休1休1"]}),[1])

    def test_resubmit_advisory_is_separate_and_crosses_year(self):
        import sqlite3
        from ambulance_bot import overtime_web as web, overtime_worker_results as results
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        month="116-01"
        team=dict(mode="dutyView",month=month,state="previewing",job="test")
        cells=["補","事","休0","△","休2","公","休4","○","休2","⊙","休2","消","休2","連○"]+["休2"]*17
        first=[[1,"甲",cells]]
        payload=dict(firstRows=first,leaveAtEight={"甲":[[1,"補休","12"],[2,"事假","17"],[4,"請休","08"],
            [8,"輪休","20"],[10,"月輪休","20"],[12,"消防節","20"],[14,"連休(輪休)","20"]]})
        results.save_preview(db,"115-12",dict(updated=10,firstRows=[[9,"甲",["休2"]*31]]))
        results.capture_preview(db,team,payload,100)
        saved=results.saved_preview(db,month)
        def person(neighbors):
            return results.preview_report(month,saved,None,{},neighbors)["people"][0]
        p=person(results.adjacent_rows(db,month))
        self.assertEqual(p["resubmit"],{1:"補休 08–12",4:"請休 08–翌08"})
        self.assertFalse(p["warnings"] or p["differences"])
        self.assertEqual(person({})["resubmit"],{4:"請休 08–翌08"})
        self.assertTrue(person({})["previousUnknown"])
        payload["leaveAtEight"]["甲"]=[[1,"補休","08:30"],[4]]
        results.capture_preview(db,team,payload,150)
        saved=results.saved_preview(db,month)
        partial=person(results.adjacent_rows(db,month))
        self.assertTrue(partial["leaveIncomplete"])
        self.assertEqual(partial["resubmit"],{1:"補休 08–08:30"})
        results.capture_preview(db,team,dict(firstRows=first),200)
        saved=results.saved_preview(db,month)
        self.assertIsNone(person({})["resubmit"])

    def test_preview_reference_survives_read_error(self):
        import sqlite3
        from ambulance_bot import overtime_web as web, overtime_worker_results as results
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        month="116-01"
        team=dict(mode="dutyView",month=month,state="previewing",job="test")
        first=[[1,"甲",["休2"]*31]]
        reference=[[1,"甲",["○"]+[""]*30],[2,"乙",[""]*31]]
        def capture(payload,now):
            results.capture_preview(db,team,payload,now)
            return results.preview_report(month,results.saved_preview(db,month),[1],{})
        capture(dict(firstRows=first,reference=reference),100)
        first[0][2][2]="休3"
        stale=capture(dict(firstRows=first),200)
        self.assertEqual((stale["source"],stale["referenceAt"],stale["updated"]),("GSheet",100,200))
        self.assertTrue(stale["referenceStale"])
        self.assertEqual(stale["people"][0]["top"][2],"休3")
        self.assertEqual(stale["people"][0]["differences"],{1:"○"})
        self.assertEqual(stale["missingNumbers"],{"乙":2})
        team.update(mode="sheet")
        self.assertTrue(capture(dict(reference=[]),250)["referenceStale"])
        fresh=capture(dict(reference=reference),300)
        self.assertEqual((fresh["updated"],fresh["referenceAt"],fresh["referenceStale"]),(200,300,False))
        saved=results.saved_preview(db,month)
        saved["source"]="Excel"
        results.save_preview(db,month,saved)
        team.update(mode="dutyView")
        self.assertEqual(capture(dict(firstRows=first,reference=reference),400)["source"],"Excel")

    def test_unplanned_following_suppresses_only_missing_next_month(self):
        from ambulance_bot.overtime_worker_results import preview_report
        def warnings(last,following=None):
            top=["△"]+["休2"]*(30-len(last))+last
            neighbors={} if following is None else {"甲":dict(following=following)}
            saved=dict(firstRows=[[1,"甲",top]],reference=[[1,"甲",top]],source="GSheet",updated=1)
            return preview_report("116-01",saved,[],{},neighbors)["people"][0]["warnings"]
        for following in (None,[],[""]*28,[" "]*28):
            self.assertEqual(set(warnings(["△"],following)),{1})
            self.assertEqual(warnings(["△"]*7,following)[31],"內勤應登連△")
        self.assertIn("下月",warnings(["△"],[""]+["休2"]*27)[31])

    def test_adjacent_preview(self):
        import sqlite3
        from ambulance_bot import overtime_web as web, overtime_worker_results as results
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        first=[[23,"甲",["△"]*4+["休2"]*27]]
        saved=dict(firstRows=first,updated=200)
        results.save_preview(db,"115-12",dict(updated=100,firstRows=[
            [23,"乙",["休2"]*31],[24,"甲",["休2"]*28+["△"]*3]]))
        neighbors=results.adjacent_rows(db,"116-01")
        def preview():
            return results.preview_report("116-01",saved,[1,2,3],{},neighbors)["people"][0]
        self.assertEqual(preview()["warnings"],{1:"內勤應登連○",2:"內勤應登連○",3:"內勤應登連○",4:"內勤應登連△"})
        self.assertEqual(results.adjacent_rows(db,"115-11")["甲"]["following"][-1],"△")
        saved.update(reference=[[23,"甲",list(first[0][2])]],source="GSheet")
        first[0][2][:4]=["連○"]*3+["連△"]
        self.assertFalse(preview()["differences"])
        self.assertFalse(preview()["warnings"])
        first[0][2][:4]=["△"]*4
        neighbors["甲"]["previous"]=[""]*29+["△","○"]
        self.assertIn("跨月",preview()["warnings"][1])
        neighbors["甲"]["previous"]=["休2"]*28+["連○","連△","連△"]
        self.assertIn("跨月",preview()["warnings"][1])
        neighbors.clear()
        self.assertIn("跨月",preview()["warnings"][1])
        first[0][2][:4]=["休2"]*4
        self.assertFalse(preview()["warnings"])


class FutureSwapTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        from ambulance_bot import overtime_web as web
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory=sqlite3.Row
        web._ensure_schema(self.db)
        self.now=int(datetime(2027,1,1,23,59,59,tzinfo=timezone(timedelta(hours=8))).timestamp())
        self.db.execute("INSERT INTO team VALUES(1,'job','queued','116-01','幹部','revision',NULL,'',?,'')",(self.now,))
        self.db.execute("INSERT INTO team_review VALUES(1,'job','','',?)",(json.dumps(dict(book="",direct={},blocked=[])),))
        self.folder=Path(self.enterContext(tempfile.TemporaryDirectory()))

    def claim(self,now):
        from ambulance_bot.overtime_worker_dispatch import claim_worker_job
        data=dict(channel="independent",books=True,pid=42,version="2026.12.26.1737",leaders=["幹部"],team=True,
                  teamWriter=True,directReview=True,cleanup=True,revisionSupport=True,smartSupport=True,
                  sheetInitial=True,staffSupport=True,scheduleReview=True,sheetCutoff=True)
        self.db.execute("INSERT OR REPLACE INTO query_worker VALUES(1,42,?,?,?,'')",(data["version"],"idle",now))
        team=self.db.execute("SELECT * FROM team").fetchone()
        return claim_worker_job(self.db,data,now,team,book_root=self.folder,storage=lambda:self.folder,
                                rest_edges=lambda *_:{},response=dict,revision_book=lambda *_:"")["task"]

    def report(self,task,**data):
        from ambulance_bot.overtime_worker_results import record_team_result
        team=self.db.execute("SELECT * FROM team").fetchone()
        record_team_result(self.db,team,dict(action="team_result",text="核對",source="GSheet",**data),
                           self.now,"job",task["lease"],response=lambda:None)

    def preview(self):
        task=self.claim(self.now)
        top=["○","○","休2","○","○","○","○","○"]+[""]*23
        target=["","","○"]+[""]*28
        lower=[""]*3+["停1"]+[""]*27
        rows={str(day)*32:dict(no=1,name="甲",day=day,top=top[day-1],target=target[day-1],
                              before=[8,9] if day==3 else [],hours=[] if day==3 else [8,9],futureSwap=True)
              for day in range(1,9)}
        rows["5"*32]["hours"]=[9,10]
        rows["6"*32]["no"]=2
        rows["7"*32]["target"]="△"
        rows["8"*32].pop("futureSwap")
        self.report(task,ready=True,outcome="ready",smartRows=rows,smartDigest="",smartBlocked=[],
                    choices={k:f"{r['day']} 日" for k,r in rows.items()},smartObserved={"甲":[1,"隊員",top,lower,target]})
        return json.loads(self.db.execute("SELECT items FROM team_review").fetchone()[0])

    def select(self,*days):
        self.db.execute("UPDATE team_selection SET selected=?",(json.dumps([str(d)*32 for d in days]),))
        self.db.execute("UPDATE team SET state='confirmed'")

    def test_cutoff_rows(self):
        from ambulance_bot.overtime_web import cutoff_epoch
        from ambulance_bot.overtime_worker_results import before_cutoff,open_sheet_matches
        end=cutoff_epoch("116-01","12/30 24:00結單")
        self.assertEqual(end,1798646400)
        for bad in ("","11/30 24:00結單","12/32 24:00結單","12/30 未指定"):
            with self.assertRaises(ValueError):
                cutoff_epoch("116-01",bad)
        bundle=dict(book="",cutoff=end)
        self.assertTrue(before_cutoff(bundle,end))
        self.assertFalse(before_cutoff(bundle,end+1))
        self.assertFalse(before_cutoff(dict(bundle,book="Excel"),end-1))
        x=dict(kind="revision",no=15,name="甲",day=20,top="△",target="補",hours=[],before=[])
        live={"甲":[15,"隊員",["△"]*31,[""]*31,["補"]*31]}
        self.assertTrue(open_sheet_matches(x,live,"116-01"))
        self.assertFalse(open_sheet_matches(dict(x,target="○"),live,"116-01"))
        live["甲"][3][19]="停1"
        self.assertFalse(open_sheet_matches(x,live,"116-01"))

    def test_open_sheet_rest_resize(self):
        from ambulance_bot.overtime_worker_results import open_sheet_matches
        for role,old,new in (("隊員",4,2),("小隊長",2,4)):
            item=dict(kind="revision",no=14,name="甲",day=31,top=f"休{old}",target="",
                      before=list(range(8,8+old)),hours=list(range(8,8+new)))
            live={"甲":[14,role,[""]*30+[item["top"]],[""]*31,[""]*31]}
            self.assertTrue(open_sheet_matches(item,live,"116-01"))
            self.assertFalse(open_sheet_matches(item,live,"115-12"))
            for extra in (dict(before=[10,11]),dict(hours=[]),dict(hours=item["before"])):
                self.assertFalse(open_sheet_matches(dict(item,**extra),live,"116-01"))
            live["甲"][3][-1]="停1"
            self.assertFalse(open_sheet_matches(item,live,"116-01"))

    def test_open_sheet_confirm_and_archive_without_snapshot(self):
        from ambulance_bot.overtime_worker_results import preplan_baseline
        self.now=1798646340
        bundle=dict(book="",cutoff=self.now+60,sheetSource="x"*30,direct={},blocked=[])
        self.db.execute("UPDATE team_review SET items=?",(json.dumps(bundle),))
        task=self.claim(self.now)
        self.assertEqual(task["officeRule"]["cutoff"],self.now+60)
        self.assertFalse(task["nasBook"])
        key="1"*32
        item=dict(name="甲",no=15,day=20,top="△",target="補",before=[],hours=[],openSheet=True)
        live={"甲":[15,"隊員",["△"]*31,[""]*31,["補"]*31]}
        self.report(task,ready=True,outcome="ready",smartRows={key:item},smartDigest="",smartBlocked=[],
                    choices={key:"15 番 20 日 △ → 補"},smartObserved=live)
        self.select(1)
        write=self.claim(self.now+1)
        self.assertEqual(write["revisionDays"],[[15,"甲",20]])
        self.report(write,ready=False,verified=[[15,20]],confirmedDays=[["甲",20,[]]],
                    firstRows=[[15,"甲",["補"]*31]],reference=[[15,"甲",["補"]*31]])
        self.assertEqual(preplan_baseline(self.db,"116-01"),{"甲":{"20":["補","補",[]]}})

    def test_future_swap_only_for_smart_dispatch(self):
        self.assertTrue(self.claim(self.now)["officeRule"]["allowFutureSwap"])
        self.db.execute("DELETE FROM team_review")
        for mode in ("revision","initial","sheetInitial"):
            self.db.execute("UPDATE team SET state='queued',mode=?",(mode,))
            self.assertNotIn("allowFutureSwap",self.claim(self.now)["officeRule"])

    def test_future_swap_requires_exact_preview_and_unowned_day(self):
        self.db.execute("INSERT INTO preplan_history VALUES('base','116-01',1,'GSheet',?)",
                        (json.dumps(dict(baseline={"甲":{"3":["","休2",[8,9]]}})),))
        result=self.preview()
        self.assertEqual(set(result["items"]),{"2"*32,"8"*32})
        self.assertTrue(result["items"]["2"*32]["futureSwap"])
        self.assertEqual({v["day"] for v in result["blocked"]},{1,3,4,5,6,7})

    def test_future_swap_checks_role_and_unique_observed_number(self):
        from ambulance_bot.overtime_worker_results import future_swap_matches
        observed={"甲":[1,"小隊長",["休4"]*31,[""]*31,["○"]*31]}
        item=dict(kind="revision",name="甲",no=1,day=2,top="休4",before=[8,9,10,11],target="○",hours=[])
        self.assertTrue(future_swap_matches(item,observed,"116-01"))
        self.assertFalse(future_swap_matches(item,observed,"115-01"))
        observed["甲"][1]="隊員"
        self.assertFalse(future_swap_matches(item,observed,"116-01"))
        observed["甲"][1]="分隊長"
        observed["乙"]=observed["甲"]
        self.assertFalse(future_swap_matches(item,observed,"116-01"))

    def test_future_swap_rejects_mismatched_or_unselected_receipts(self):
        from ambulance_bot.overtime_worker_results import preplan_baseline
        from ambulance_bot.overtime_corrections import operation
        self.preview()
        for day,hours in ((2,[9,10]),(3,[])):
            self.select(2)
            operation(self.db,"116-01",self.now,"測試","預排異動","GSheet",job="job",name="甲",number=1,day=2,
                      target="休2",status="處理中")
            self.report(self.claim(self.now),ready=False,outcome="verified",firstRows=[[1,"甲",["","休2","○"]+[""]*28]],
                        reference=[[1,"甲",["","","○"]+[""]*28]],verified=[[1,day]],confirmedDays=[["甲",day,hours]])
            self.assertFalse(preplan_baseline(self.db,"116-01"))
            self.assertEqual(self.db.execute("SELECT status FROM ot_operations ORDER BY id DESC LIMIT 1").fetchone()[0],
                             "未確認")

    def test_future_swap_expires_at_fire_day_boundary(self):
        self.now+=8*3600
        self.preview()
        self.select(2)
        self.assertIsNone(self.claim(self.now+1))
        self.assertEqual(self.db.execute("SELECT state FROM team").fetchone()[0],"failed")

    def test_future_swap_only_selected_verified_days_seed_history(self):
        from ambulance_bot.overtime_worker_results import preplan_baseline
        self.preview()
        self.select(2,3,8)
        task=self.claim(self.now)
        self.report(task,ready=False,outcome="partial",firstRows=[[1,"甲",["","休2","○"]+[""]*4+["休2"]+[""]*23]],
                    reference=[[1,"甲",["","","○"]+[""]*28]],verified=[[1,2],[1,8]],
                    confirmedDays=[["甲",2,[8,9]],["甲",8,[8,9]]])
        self.assertEqual(preplan_baseline(self.db,"116-01"),{"甲":{"2":["","休2",[8,9]]}})
        saved=json.loads(self.db.execute("SELECT payload FROM preplan_history").fetchone()[0])
        self.assertEqual(saved["previous"],{"甲":{"2":"○"}})


class OvertimeConcurrencyTests(unittest.TestCase):
    def test_operation_number_search(self):
        import io,sqlite3,openpyxl
        from ambulance_bot import overtime_web as web
        from ambulance_bot.overtime_corrections import operation, operation_rows
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        month="116-01"
        for no,name in ((1,"王明甲"),("01","林明乙"),("　０１番 ","陳志丙"),(10,"吳志丁"),("",""),("0","未編號")):
            operation(db,month,100,"測試","預排","勤務",number=no,name=name)
        def search(value):
            return operation_rows(db,month,{"person":value})
        for value in ("1","01","1番","01番","　０１ 番 ","００１"):
            with self.subTest(value=value):
                rows=search(value)
                self.assertEqual([r["name"] for r in rows],["陳志丙","林明乙","王明甲"])
                self.assertTrue(all(isinstance(r["number"],str) for r in rows))
        self.assertEqual([r["name"] for r in search(" 明　")],["林明乙","王明甲"])
        self.assertEqual(len(search("")),6)
        for value in ("０","000番","00","　 ","番","01番番","-1","%","1.0"):
            self.assertEqual(search(value),[],value)
        book=openpyxl.load_workbook(io.BytesIO(web.operation_workbook(search("０１番"))))
        self.assertEqual(book.active.max_row,4)
        self.assertEqual(book.active["G3"].value,"01")

    def test_operation_external_diff_partial_read(self):
        import sqlite3
        from ambulance_bot import overtime_web as web
        from ambulance_bot.overtime_corrections import observe_duty, operation_rows
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        month="116-01"
        def watch(now,**fields):
            observe_duty(db,month,[dict(number=23,name="甲",**fields)],now,str(now))
        def saved():
            return json.loads(db.execute("SELECT record FROM ot_observed").fetchone()[0])
        watch(1,top=["休2"],lower=["停1"],details={"1":[["休息","08–10","2",""]]})
        watch(2,top=["○"])
        self.assertEqual(saved()["差勤"],"停1")
        self.assertEqual(saved()["_observed"],{"勤務":2,"差勤":1,"明細":1})
        before=db.total_changes
        watch(3,top=["○"],details={},warnings=["個人明細未完整讀取"])
        watch(4,top=["○"])
        self.assertEqual(db.total_changes,before)
        watch(5,top=["○"],lower=[""],details={"1":[["輪休","08–20","8",""]]})
        rows=operation_rows(db,month,{})
        self.assertEqual(len(rows),2)
        self.assertIn("停1",rows[0]["before"])
        self.assertIn("08–10",rows[0]["before"])
        self.assertEqual(json.loads(rows[0]["after"])["差勤"],"")
        self.assertEqual(saved()["_observed"],{"勤務":2,"差勤":5,"明細":5})
        watch(6,top=[""],lower=[""],details={})
        self.assertEqual(saved()["勤務"],"")
        self.assertEqual(saved()["明細"],[])

    def test_operation_external_diff_receipt(self):
        import sqlite3
        from ambulance_bot import overtime_web as web
        from ambulance_bot.overtime_corrections import observe_duty, operation_rows
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        month="116-01"
        def watch(now,top,rows=None,owned=(),lower=""):
            p=dict(number=23,name="甲",top=[top])
            if rows is not None:
                p.update(details={"1":rows},lower=[lower])
            observe_duty(db,month,[p],now,str(now),owned=owned)
        watch(1,"休2",[["休息","08–10","2",""]],lower="停1")
        watch(2,"○",owned={("甲",1):[]})
        watch(3,"○",[["輪休","08–20","8",""]],lower="停1")
        watch(4,"休2",owned={("甲",1):[12,13]})
        watch(5,"休2",[["休息","12–14","2",""]],lower="停1")
        self.assertEqual(operation_rows(db,month,{}),[])
        watch(6,"休2",owned={("甲",1):[16,17]})
        watch(7,"休2",[["休息","20–22","2",""]],lower="")
        row,=operation_rows(db,month,{})
        self.assertIn("20–22",row["after"])
        self.assertIn("停1",row["before"])
        watch(8,"休2",[["休息","16–18","2",""]])
        self.assertEqual(len(operation_rows(db,month,{})),2)
        watch(9,"休2",owned={("甲",1):[12,13]})
        watch(10,"休2",[["休息","16–18","2",""]])
        row=operation_rows(db,month,{})[0]
        self.assertEqual(row["kind"],"回查不符待核")
        self.assertIn("12–14",row["before"])
        self.assertIn("16–18",row["after"])
        watch(11,"休2",[["休息","16–18","2",""]])
        self.assertEqual(len(operation_rows(db,month,{})),3)
        watch(12,"休2",owned={("甲",1):[8,9]})
        watch(13,"休2",[])
        self.assertEqual(len(operation_rows(db,month,{})),3)
        watch(14,"休2",[["休息","08–10","2",""]])
        self.assertEqual(len(operation_rows(db,month,{})),3)

    def test_operation_external_diff(self):
        import sqlite3
        from ambulance_bot import overtime_web as web
        from ambulance_bot.overtime_corrections import observe_duty, operation_rows
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        def observe(no,top,slot,when,owned=()):
            p=dict(number=no,name="甲",top=[top],lower=[""],details={"1":[["休息",slot,"2",""]]})
            observe_duty(db,"116-01",[p],when,str(when),owned=owned)
        observe(23,"休2","08–10",1)
        observe(24,"休2","08–10",2)
        observe(24,"休2","12–14",3)
        observe(24,"休2","14–16",4,{("甲",1)})
        observe(24,"休2","14–16",5)
        rows=operation_rows(db,"116-01",{})
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["actor"],"未知")
        self.assertIn("08–10",rows[0]["before"])
        self.assertIn("12–14",rows[0]["after"])
        self.assertEqual(operation_rows(db,"116-02",{}),[])

    def test_smart_result_scope(self):
        from ambulance_bot.overtime_worker_results import smart_readback
        chosen=[dict(no=2,day=1,name="甲",kind="revision",target="連△"),
                dict(no=3,day=2,name="乙",kind="rest")]
        result=dict(verified=[[3,2],[2,1]],confirmedDays=[["甲",1,[]]],source="GSheet",
                    firstRows=[[2,"甲",["連△"]+[""]*30]],reference=[[2,"甲",["△"]+[""]*30]])
        self.assertTrue(smart_readback(chosen,result,"116-01"))
        self.assertTrue(smart_readback(chosen,dict(verified=[[3,2]]),"116-01"))
        for bad in (dict(verified=[[2,1],[2,1]]),dict(verified=[[2,1],[3,1]]),dict(verified=[[2,True]]),
                    dict(confirmedDays=[]),dict(confirmedDays=[["甲",2,[]]]),dict(confirmedDays=[["乙",1,[]]]),
                    dict(firstRows=[[2,"甲",["○"]+[""]*30]]),dict(firstRows=[[2,"乙",["連△"]+[""]*30]])):
            with self.subTest(fields=list(bad)):
                self.assertFalse(smart_readback(chosen,dict(result,**bad),"116-01"))

    def test_preview_outcome_requires_evidence(self):
        import sqlite3
        from ambulance_bot import overtime_web as web, overtime_worker_results as result, overtime_corrections as log
        month="116-01"
        rows=[[1,"甲",[""]*31]]
        def run(mode,**fields):
            db=sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            db.row_factory=sqlite3.Row
            web._ensure_schema(db)
            db.execute("INSERT INTO team VALUES(1,'j','previewing',?,'幹部',?,NULL,'l',100,'')",(month,mode))
            log.operation(db,month,100,"測試","預覽","勤務系統",job="j",status="處理中")
            if mode=="revision":
                bundle=dict(direct={},blocked=[],book="")
                db.execute("INSERT INTO team_review VALUES(1,'j','','',?)",(json.dumps(bundle),))
            team=db.execute("SELECT * FROM team").fetchone()
            payload=dict(action="team_result",ready=False,text="核對說明",**fields)
            result.record_team_result(db,team,payload,200,"j","l",response=lambda:None)
            status=db.execute("SELECT state FROM team").fetchone()[0]
            entry=log.operation_rows(db,month,{})[0]
            if status=="failed":
                self.assertIn("核對說明",entry["reason"])
            return status,entry["status"],entry["after"]
        for mode in ("initial","sheetInitial","sheet","dutyView","revision"):
            for payload in ({},{"outcome":"failed"},{"outcome":"unknown"}):
                with self.subTest(mode=mode,payload=payload):
                    self.assertEqual(run(mode,**payload)[:2],("failed","失敗"))
        self.assertEqual(run("sheet",outcome="read")[:2],("failed","失敗"))
        self.assertEqual(run("dutyView",outcome="read")[:2],("failed","失敗"))
        self.assertEqual(run("dutyView",firstRows=rows)[:2],("done","已完成"))
        self.assertEqual(run("sheet",outcome="read",reference=rows)[:2],("done","已完成"))
        self.assertEqual(run("initial",outcome="unchanged",checkedPeople=1),("done","已完成","無可登打項目"))
        self.assertEqual(run("initial",outcome="unchanged",checkedPeople=0)[:2],("failed","失敗"))
        self.assertEqual(run("revision",outcome="unchanged",checkedPeople=1,smartDigest="",
                             smartRows={},smartObserved={})[:2],("done","已完成"))
        self.assertEqual(run("revision",outcome="unchanged",checkedPeople=1,smartDigest="wrong",
                             smartRows={},smartObserved={})[:2],("failed","失敗"))

    def test_unassigned_leaders_skip_only_pending_rest_days(self):
        from ambulance_bot.overtime_corrections import correction_items
        person=dict(name="甲",number="17",personId="a"*32,role="隊員",moves=[],warnings=[],
                    top=["休2"]*3,lower=[""]*3,workdays=3,rest_total=6,
                    details={str(i):[["休息","14–16","2",""]] for i in range(1,4)})
        blocked=[]
        items=correction_items([person],[(17,"甲",{1:[12,13]})],"rest",116,
                               expanded=True,blocked=blocked,pending_rest=(2,))
        self.assertEqual([r["day"] for r in items.values()],[1])
        self.assertEqual(len(blocked),1)
        self.assertIn("3 日",blocked[0])

    def test_cross_month_rest_changed_after_saved_query(self):
        from ambulance_bot.overtime_corrections import correction_items
        from ambulance_bot.overtime_worker_results import rest_rechecks, smart_direct_issue
        person=dict(name="甲",number="17",personId="a"*32,role="隊員",moves=[],warnings=[],
                    top=["休2","休2"],lower=["",""],workdays=2,rest_total=4,
                    details={"2":[["休息","14–16","2",""]]},
                    rest_changes=[[2,[13],"return","救護出勤","2026-11-24","2026-12-02"]])
        def live(top,no=17):
            return {"甲":[no,"隊員",["休2",top],["",""],["",""]]}
        def candidates():
            return list(correction_items([person],[(17,"甲",{2:[13,14,15]})],"rest",115,
                                         dict(member=2,extra=0),open_month=True,expanded=True).values())
        self.assertFalse(candidates())
        self.assertFalse(rest_rechecks([person],live("休2")))
        self.assertFalse(rest_rechecks([person],live("休3",18)))
        self.assertEqual(rest_rechecks([person],live("休3")),{("甲",2):17})
        person.update(top=["休2","休3"],rest_total=5,details={"2":[["休息","13–16","3",""]]})
        item,=candidates()
        self.assertEqual(item["hours"],[14,15])
        self.assertFalse(rest_rechecks([person],live("休3")))
        self.assertFalse(smart_direct_issue(dict(item,kind="rest"),live("休3")))
        self.assertTrue(smart_direct_issue(dict(item,kind="rest"),live("休2")))
        self.assertEqual(rest_rechecks([person],live("休2")),{("甲",2):17})
        person["details"]["2"][0][3]="另有事由"
        self.assertFalse(candidates())

    def test_smart_routing_matrix(self):
        from ambulance_bot.overtime_worker_results import smart_direct_issue
        from ambulance_bot.overtime_corrections import correction_items
        def route(top,target,slots,details,*,lower="",notice="",actual=None,manual="",moves=None,changes=None):
            p=dict(name="甲",number="2",personId="a"*32,role="隊員",moves=moves or [],
                   top=[top],lower=[lower],details={"1":details},warnings=[],workdays=1,
                   rest_total=sum(int(row[2]) for row in details if row[0]=="休息"),rest_changes=changes or [])
            if notice:
                p["warnings"]=["Excel輪休基準表與勤務系統整日假別不同：1 日（班表："+notice+"）"]
            view={"甲":[2,"隊員",[actual if actual is not None else top],[lower],[target]]}
            result=[]
            for kind in ("rotation","schedule","rest"):
                items=correction_items([p],[(2,"甲",{1:slots})],kind,116,open_month=True)
                for v in items.values():
                    if not smart_direct_issue(dict(v,kind=kind,lockReason=manual),view):
                        result.append(kind)
            return result
        rest=["休息","08–10","2",""]
        off=["輪休","08–20","8",""]
        stop=["停休","12–13","1",""]
        cases=[
            ("一致",("休2","",[8,9],[rest]),{},[]),
            ("時段",("休2","",[12,13],[rest]),{},["rest"]),
            ("時數",("休2","",[8,9,10,11],[rest]),{},["rest"]),
            ("漏登",("","",[8,9],[]),{},[]),
            ("無原排",("休2","",[],[rest]),{},[]),
            ("輪休多休",("○休2","○",[],[off,rest]),{},["rotation"]),
            ("保留停休",("○休2停1","○",[],[off,rest,stop]),{"lower":"停1"},["rotation"]),
            ("班表已改上班",("○休2","",[8,9],[off,rest]),{},[]),
            ("輪休種類不符",("○休2","⊙",[],[off,rest]),{},[]),
            ("輪休改上班",("○","",[8,9],[off]),{"notice":"上班"},["schedule"]),
            ("上班改輪休",("休2","○",[],[rest]),{"notice":"輪休"},["schedule"]),
            ("上次查核過期",("休2","○",[],[rest]),{"notice":"輪休","actual":"△"},[]),
            ("實際請假",("休2","",[12,13],[rest]),{"lower":"△"},[]),
            ("原排改公假",("休2","公",[12,13],[rest]),{},[]),
            ("人工註記",("休2","",[12,13],[rest]),{"manual":"人工註記"},[]),
            ("已有調動",("休2","",[12,13],[rest]),{"moves":[[1,2,1]]},[]),
            ("未休異動",("休2","",[8,9],[rest]),{"changes":[[1,[8],"missed","出勤","2027-01-01",""]]},["rest"]),
            ("異動重疊",("休2","",[8,9],[rest]),{"changes":[[1,[8],"missed","出勤","",""]]*2},[]),
        ]
        for label,args,kw,expected in cases:
            with self.subTest(label):
                self.assertEqual(route(*args,**kw),expected)

    def test_smart_merge(self):
        from ambulance_bot.overtime_worker_results import merge_smart
        base=dict(name="甲",day=2,no=4,label="04 番 甲　2 日　休2 → ○",top="休2",target="○")
        sheet=dict(base,kind="revision")
        direct=dict(base,kind="schedule")
        choices,blocked=merge_smart({"a":sheet,"b":direct},[])
        self.assertEqual(list(choices),["a"])
        self.assertEqual(choices["a"]["kind"],"revision")
        self.assertEqual(choices["a"]["schedule"],direct)
        self.assertFalse(blocked)
        choices,blocked=merge_smart({"a":dict(sheet,target="△"),"b":direct},[])
        self.assertFalse(choices)
        self.assertEqual(blocked[0]["day"],2)
        choices,blocked=merge_smart({"a":sheet},[dict(name="甲",day=2,reason="差勤待確認")])
        self.assertFalse(choices)
        self.assertEqual(len(blocked),1)
        choices,blocked=merge_smart({"a":sheet,"c":dict(sheet,name="乙")},[])
        self.assertEqual(len(choices),2)

    def test_smart_overlap_checks_old_and_new_hours(self):
        from ambulance_bot.overtime_worker_results import merge_smart
        for top,target,before,hours in (("休2","○",[8,9],[]),("○","",[],[20,21])):
            item=dict(name="甲",day=2,no=4,top=top,target=target,hours=hours,before=before)
            direct=dict(item,kind="schedule",before=before or "none")
            revision=dict(item,kind="revision")
            choices,blocked=merge_smart({"a":direct,"b":revision},[])
            self.assertEqual(list(choices),["b"])
            self.assertFalse(blocked)
            for field in ("hours","before"):
                choices,blocked=merge_smart({"a":direct,"b":dict(revision,**{field:[12,13]})},[])
                self.assertFalse(choices)
                self.assertTrue(blocked)

    def test_approved_whole_leave_overrides_stale_sheet_only_with_two_live_rows(self):
        from ambulance_bot.overtime_worker_results import attendance_matches,smart_readback
        now=datetime(2026,12,31,tzinfo=timezone.utc).timestamp()
        for day,target in ((10,"補"),(24,"消")):
            top=["△"]*31
            lower=[""]*31
            lower[day-1]=target
            observed={"甲":[1,"分隊長",top,lower,top]}
            item=dict(kind="revision",name="甲",no=1,day=day,top="△",target=target,hours=[],attendance=True)
            self.assertTrue(attendance_matches(item,observed,"116-01",now))
            self.assertFalse(attendance_matches(dict(item,target=target+"8"),observed,"116-01",now))
            self.assertFalse(attendance_matches(dict(item,before=[8,9]),observed,"116-01",now))
            lower[day-1]=""
            self.assertFalse(attendance_matches(item,observed,"116-01",now))
            current=top.copy()
            current[day-1]=target
            payload=dict(verified=[[1,day]],confirmedDays=[["甲",day,[]]],firstRows=[[1,"甲",current]],
                         reference=[[1,"甲",top]])
            self.assertTrue(smart_readback([item],payload,"116-01"))
            self.assertFalse(smart_readback([dict(item,attendance=False)],payload,"116-01"))
            current[day-1]="△"
            self.assertFalse(smart_readback([item],payload,"116-01"))

    def test_smart_readback_requires_exact_hours_and_all_selected_identities(self):
        from ambulance_bot.overtime_worker_results import smart_readback
        chosen=[dict(no=2,day=1,name="甲",kind="revision",target="",hours=[8,9])]
        rows=[[2,"甲",["休2"]+[""]*30]]
        result=dict(verified=[[2,1]],confirmedDays=[["甲",1,[8,9]]],firstRows=rows,
                    reference=[[2,"甲",[""]*31]])
        self.assertFalse(smart_readback(chosen,dict(result,confirmedDays=[["甲",1,[9,10]]]),"116-01"))
        self.assertTrue(smart_readback(chosen,dict(result,reference=result["reference"]+[[3,"乙",[""]*31]]),"116-01"))
        self.assertFalse(smart_readback(chosen,dict(result,reference=[[3,"甲",[""]*31]]),"116-01"))

    def test_smart_overlap_updates_both_histories_once(self):
        import sqlite3
        from ambulance_bot import overtime_web as web, overtime_worker_results as result
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        month="116-01"
        item=dict(name="甲",day=2,no=4,top="休2",target="○",before=[8,9],hours=[])
        direct=dict(item,kind="schedule",personId="a"*32)
        selected,blocked=result.merge_smart({"a":direct,"b":dict(item,kind="revision")},[])
        self.assertFalse(blocked)
        db.execute("INSERT INTO preplan_history VALUES('baseline',?,10,'Excel',?)",
                   (month,json.dumps(dict(baseline={"甲":{"2":["","休2",[8,9]]}}))))
        db.execute("INSERT INTO team VALUES(1,'job','writing',?,'幹部','revision',NULL,'lease',100,'')",(month,))
        db.execute("INSERT INTO team_review VALUES(1,'job','','',?)",(json.dumps(dict(book="勤務表",items=selected)),))
        db.execute("""INSERT INTO team_selection VALUES(1,'job','{}','["b"]')""")
        team=db.execute("SELECT * FROM team").fetchone()
        rows=[[4,"甲",["","○"]+[""]*29]]
        data=dict(action="team_result",text="回查成功",ready=False,source="Excel",firstRows=rows,
                  reference=rows,confirmedDays=[["甲",2,[]]],verified=[[4,2]])
        result.record_team_result(db,team,data,200,"job","lease",response=lambda:None)
        self.assertEqual(result.preplan_baseline(db,month),{"甲":{"2":["○","○",[]]}})
        self.assertEqual(db.execute("SELECT count(*) FROM preplan_history WHERE job='job'").fetchone()[0],1)
        self.assertEqual(db.execute("SELECT count(*) FROM rest_corrections WHERE job='job' AND mode='schedule'").fetchone()[0],1)

    def test_activity_links_only_own_batch_and_readback(self):
        import sqlite3
        from ambulance_bot import overtime_web as web, overtime_corrections as log
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        month="115-12"
        db.execute("INSERT INTO team VALUES(1,'job','writing',?,'幹部','revision',NULL,'lease',102,'校正 17 番 2日')",(month,))
        team=db.execute("SELECT * FROM team").fetchone()
        for job,number in (("other",5),("job",17)):
            log.operation(db,month,100,"測試","休息校正","Excel",job=job,name="甲",number=number,day=2,
                          before={"勤務":"休3","休息":"13–16"},target="休息 14–16",status="處理中")
        self.assertIsNone(web.team_activity(db,team,110,False))
        progress=web.team_activity(db,team,110,True)
        self.assertEqual(progress["started"],100)
        self.assertEqual(progress["changed"],102)
        self.assertIsNone(progress["reported"])
        entry,=progress["entries"]
        self.assertEqual((entry["number"],entry["day"],entry["status"]),("17",2,"處理中"))
        self.assertNotIn("name",entry)
        self.assertIn("13–16",entry["prior"])
        db.execute("UPDATE team SET state='done'")
        team=db.execute("SELECT * FROM team").fetchone()
        db.execute("INSERT INTO team_review VALUES(1,'job','','',?)",(json.dumps(dict(readbackJob="follow")),))
        db.execute("INSERT INTO months VALUES(?,'follow','queued','',110,'{}','null',0,'等待')",(month,))
        self.assertEqual(web.team_activity(db,team,112,True)["follow"]["state"],"queued")
        self.assertEqual(web.team_activity(db,team,112,True)["entries"][0]["status"],"未確認")
        db.execute("UPDATE ot_operations SET status='已確認' WHERE job='job'")
        self.assertEqual(web.team_activity(db,team,112,True)["entries"][0]["status"],"等待回查")
        db.execute("UPDATE months SET state='done'")
        log.operation(db,month,113,"系統","勤務明細回查","勤務系統",job="follow",name="甲",number=17,day=2,
                      after={"勤務":"休2","明細":[["休息","14–16","2",""]]},status="已讀取")
        self.assertEqual(web.team_activity(db,team,114,True)["entries"][0]["status"],"已確認")
        db.execute("UPDATE ot_operations SET actual=replace(actual,'14–16','13–15') WHERE job='follow'")
        self.assertEqual(web.team_activity(db,team,115,True)["entries"][0]["status"],"回查不符")
        db.execute("UPDATE months SET job='unrelated'")
        self.assertEqual(web.team_activity(db,team,112,True)["follow"]["state"],"replaced")

    def test_partial_preplan_retains_only_verified_receipts(self):
        import sqlite3
        from ambulance_bot import overtime_web as web, overtime_worker_results as result, overtime_corrections as log
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory=sqlite3.Row
        web._ensure_schema(db)
        month="116-01"
        db.execute("INSERT INTO team VALUES(1,'job','writing',?,'幹部','initial',NULL,'lease',100,'')",(month,))
        for day in (1,2):
            log.operation(db,month,100,"測試","月初預排","Excel",job="job",name="甲",number=1,day=day,
                          target=f"{day}日 ○",status="處理中")
        team=db.execute("SELECT * FROM team").fetchone()
        payload=dict(action="team_result",outcome="partial",ready=False,text="回查未完成",
                     firstRows=[[1,"甲",["○"]+[""]*30]],reference=[[1,"甲",["○","○"]+[""]*29]],
                     confirmedDays=[["甲",1,[]]])
        result.record_team_result(db,team,payload,200,"job","lease",response=lambda:None)
        self.assertEqual(db.execute("SELECT state FROM team").fetchone()[0],"failed")
        self.assertEqual({r["day"]:r["status"] for r in log.operation_rows(db,month,{})},{1:"已確認",2:"未確認"})
        self.assertEqual(result.preplan_baseline(db,month),{"甲":{"1":["○","○",[]]}})
        rows=web.team_activity(db,db.execute("SELECT * FROM team").fetchone(),210,True)["entries"]
        self.assertEqual([r["status"] for r in rows],["已確認","未確認"])
        self.assertIn("○",rows[0]["actual"])

    def test_initial_readback_uses_authorized_cells(self):
        import sqlite3
        from ambulance_bot import overtime_web as web, overtime_worker_results as result, overtime_corrections as log
        for target,slots,actual,reported,ok in [
                ("○",[],"休2",[],False),("○",[],"○",[8,9],False),
                ("", [8,9],"休2",[9,10],False),("",[8,9],"休3",[8,9],False),
                ("",[8,9],"休2",[8,9],True),("連△",[],"連△",[],True)]:
            with self.subTest(target=target,actual=actual,slots=reported):
                db=sqlite3.connect(":memory:")
                self.addCleanup(db.close)
                db.row_factory=sqlite3.Row
                web._ensure_schema(db)
                month="116-01"
                db.execute("INSERT INTO team VALUES(1,'job','previewing',?,'幹部','initial',NULL,'lease',100,'')",(month,))
                def finish(**kw):
                    team=db.execute("SELECT * FROM team").fetchone()
                    result.record_team_result(db,team,dict(action="team_result",text="測試",**kw),200,
                                              "job","lease",response=lambda:None)
                label="1日 "+(target or "08–10")
                from werkzeug.exceptions import BadRequest
                with self.assertRaises(BadRequest):
                    finish(ready=True,auditCells=[[1,"甲",1,"","",label]],auditTargets=[[1,"甲",1,"",[10,11]]])
                finish(ready=True,auditCells=[[1,"甲",1,"","",label]],auditTargets=[[1,"甲",1,target,slots]])
                db.execute("UPDATE team SET state='writing',lease='lease'")
                log.operation(db,month,199,"測試","月初預排","Excel",job="job",status="處理中",name="甲",
                              number=1,day=1,before="空白",target=label)
                finish(ready=False,firstRows=[[1,"甲",[actual]+[""]*30]],
                       reference=[[1,"甲",["△" if target=="連△" else target]+[""]*30],[2,"乙",[""]*31]],
                       confirmedDays=[["甲",1,reported]])
                self.assertEqual(log.operation_rows(db,month,{})[0]["status"],"已確認" if ok else "未確認")
                self.assertEqual(bool(result.preplan_baseline(db,month)),ok)
                self.assertEqual(db.execute("SELECT state FROM team").fetchone()[0],"done" if ok else "failed")

    def test_preplan_baseline_is_not_last_query(self):
        import sqlite3
        from ambulance_bot import overtime_web as web
        from ambulance_bot.overtime_worker_results import capture_preview, preplan_baseline
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        web._ensure_schema(db)
        month="116-01"
        team=dict(mode="sheetInitial",state="writing",month=month,job="a")
        first=[[23,"甲",["○","△"]+[""]*29]]
        data=dict(reference=first,firstRows=first,confirmedDays=[["甲",1,[]]])
        capture_preview(db,team,data,1)
        self.assertEqual(preplan_baseline(db,month),{"甲":{"1":["○","○",[]]}})
        capture_preview(db,dict(team,mode="dutyView"),data,2)
        self.assertEqual(db.execute("SELECT count(*) FROM preplan_history").fetchone()[0],1)
        new=[[24,"甲",["○","○"]+[""]*29]]
        capture_preview(db,dict(team,job="b",mode="initial"),
                        dict(firstRows=new,reference=new,confirmedDays=[["甲",2,[]]],source="Excel"),3)
        self.assertEqual(preplan_baseline(db,month)["甲"],{"1":["○","○",[]],"2":["○","○",[]]})
        capture_preview(db,dict(team,job="c"),dict(data,firstRows=new,confirmedDays=[["甲",2,[]]]),4)
        self.assertEqual(db.execute("SELECT count(*) FROM preplan_history").fetchone()[0],2)

    def test_first_row_office_check(self):
        from ambulance_bot.overtime_worker_results import legacy_rows, preview_report
        text = ("116-01 勤務基準表第一列（唯讀）｜1 人，1 人有內容，0 人全月空白。尚未比對 Excel。\n"
                "23 番 測試甲｜○ 16、17、23、24　△ 15、18、19、20、21、22、25")
        rows = legacy_rows("116-01",text)
        self.assertFalse(legacy_rows("116-02",text))
        self.assertFalse(legacy_rows("116-01",text+"、15"))
        saved = dict(updated=123,firstRows=rows,reference=[[24,"測試甲",rows[0][2]]],source="GSheet")
        p = preview_report("116-01",saved,[16,17,23,24],{})["people"][0]
        self.assertEqual(p["number"],24)
        self.assertEqual(p["warnings"][15],"內勤應登連△")
        self.assertEqual(p["warnings"][16],"內勤應登連○")
        self.assertEqual(len(p["warnings"]),11)
        updated = list(rows[0][2])
        for day in p["warnings"]:
            updated[day-1] = "連○" if day in (16,17,23,24) else "連△"
        saved["firstRows"]=[[23,"測試甲",updated]]
        corrected=preview_report("116-01",saved,[16,17,23,24],{})["people"][0]
        self.assertFalse(corrected["warnings"])
        self.assertFalse(corrected["differences"])
        saved["reference"]=[[23,"測試乙",rows[0][2]]]
        unmatched=preview_report("116-01",saved,None,{})
        self.assertEqual(unmatched["missing"],["測試乙"])
        self.assertFalse(unmatched["people"][0]["matched"])
        self.assertFalse(unmatched["people"][0]["warnings"])

    def test_books_does_not_lock_out_leaders_during_excel_validation(self):
        import sqlite3
        from flask import Flask
        from ambulance_bot import overtime_web as web
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        app=Flask("first-access",static_folder=None)
        web.install_overtime(app,lambda:root,lambda:"test",lambda:False)
        client=app.test_client()
        headers={"X-Sinpo-Overtime":"1"}
        def books():
            return client.post("/admin/overtime/month",headers=headers,json=dict(action="books",month="115-12"))
        self.assertEqual(books().status_code,403)
        client.post("/admin/overtime/access",headers=headers,
                    json=dict(action="setup",username="lead01",password="local-test-password",admin="test"))
        def validate(*args):
            with contextlib.closing(sqlite3.connect(root/"overtime"/"audit.sqlite",timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE officers SET updated=updated")
                db.commit()
            raise web.WorkbookProblem("測試檔案異常")
        with mock.patch.object(web,"book_list",return_value=("a",{"a":1},root)), \
                mock.patch.object(web,"checked_book",side_effect=validate):
            response=books()
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json["bookProblem"],"測試檔案異常")

    def test_missing_readback_once_bound_to_completed_snapshot(self):
        import sqlite3
        from ambulance_bot import overtime_queue as queue
        with tempfile.TemporaryDirectory() as folder, contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE month_close(month PRIMARY KEY,state)")
            db.execute("CREATE TABLE months(month PRIMARY KEY,job,state,lease,updated,command,result,stamp,info)")
            db.execute("INSERT INTO months VALUES('115-12','old','done','',1,'{}','saved',1,'')")
            marker = Path(folder)/"readback.once"
            def claim(**changes):
                data = dict(action="missing",source="old",version="v",expires=120)
                data.update(changes)
                marker.write_text(json.dumps(data),encoding="utf8")
                return queue.claim_readback(db,Path(folder),10,["甲"],"v")
            with mock.patch.object(queue,"safe_result",side_effect=lambda r: r and r["result"]):
                self.assertIsNone(claim(version="other"))
                self.assertIsNone(claim(expires=9))
                self.assertIsNone(claim(source="other"))
                self.assertIsNone(claim(targets=[]))
                db.execute("CREATE TABLE books(month,name)")
                db.execute("INSERT INTO books VALUES('115-12','book.xlsm')")
                db.execute("CREATE TABLE team(state)")
                request=dict(action="excelOnly",stamp=1,book="book.xlsm",digest="a"*64)
                for invalid in (dict(stamp=2),dict(book="other"),dict(digest=""),dict(syncStats=True)):
                    self.assertIsNone(claim(**dict(request,**invalid)))
                db.execute("INSERT INTO team VALUES('ready')")
                self.assertIsNone(claim(**request))
                db.execute("UPDATE team SET state='done'")
                excel=claim(**request)
                self.assertEqual(json.loads(excel["command"]),dict(action="excelOnly",month="115-12",
                                                                    book="book.xlsm",digest="a"*64))
                self.assertEqual(excel["result"],"saved")
                db.execute("UPDATE months SET state='done',job='old'")
                row = claim()
                self.assertEqual(json.loads(row["command"]),dict(action="missing",month="115-12"))
                self.assertEqual(row["result"],"saved")
                self.assertFalse(marker.exists())
                self.assertIsNone(claim())

    def test_overtime_simultaneous_readers_keep_results_and_expire_jobs_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from flask import Flask
        from ambulance_bot import overtime_web as web
        import inspect
        import threading
        import time

        with tempfile.TemporaryDirectory() as folder:
            app = Flask("concurrent-read", static_folder=None)
            web.install_overtime(app, lambda: Path(folder), lambda: None, lambda: False)
            transaction = inspect.getclosurevars(app.view_functions["overtime_month"]).nonlocals["transaction"]
            now = int(time.time())
            with transaction() as db:
                db.execute("INSERT INTO months(month, job, state, updated) VALUES('115-12', 'job', 'running', ?)", (now,))
                db.execute("CREATE TABLE transitions (previous TEXT)")
                db.execute("CREATE TRIGGER record_expiry AFTER UPDATE ON months WHEN NEW.state='failed' "
                           "BEGIN INSERT INTO transitions VALUES(OLD.state); END")

            def reader(at, barrier):
                with transaction(read_at=at) as db:
                    state = db.execute("SELECT state FROM months WHERE month='115-12'").fetchone()[0]
                    if barrier:
                        barrier.wait(timeout=5)
                    return state

            with ThreadPoolExecutor(max_workers=4) as pool:
                overlap = threading.Barrier(4)
                reads = [pool.submit(reader, now, overlap) for _ in range(4)]
                self.assertEqual([future.result() for future in reads], ["running"] * 4)
                expired = [pool.submit(reader, now + 86400, None) for _ in range(4)]
                self.assertEqual([future.result() for future in expired], ["failed"] * 4)
            with transaction() as db:
                self.assertEqual([row[0] for row in db.execute("SELECT previous FROM transitions")], ["running"])
                self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")


    def test_manual_note_route_preserves_month_and_rejects_stale_snapshot(self):
        import sqlite3
        from flask import Flask
        from ambulance_bot import overtime_web as web
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        app=Flask("manual-notes",static_folder=None)
        web.install_overtime(app,lambda:root,lambda:"test",lambda:False)
        client=app.test_client()
        headers={"X-Sinpo-Overtime":"1"}
        person=dict(name="甲",number="23",personId="a"*32)
        member=next(iter(web.manual_note_members(dict(people=[person]))))
        payload=dict(action="manualNote",month="115-12",day=30,job="first",stamp=2,text="補充",member=member)
        def submit(**extra):
            return client.post("/admin/overtime/month",headers=headers,json=dict(payload,**extra)).status_code
        self.assertEqual(submit(),403)
        client.post("/admin/overtime/access",headers=headers,
                    json=dict(action="setup",username="lead01",password="local-test-password",admin="test"))
        path=root/"overtime"/"audit.sqlite"
        with contextlib.closing(sqlite3.connect(path)) as db,db:
            db.execute("INSERT INTO months(month,job,state,stamp,result) VALUES('115-12','first','done',2,'saved')")
        with mock.patch.object(web,"safe_result",return_value=dict(people=[person])), \
                mock.patch.object(web,"_enrich_month_result"):
            self.assertEqual(submit(stamp=1),409)
            self.assertEqual(submit(job="old"),409)
            self.assertEqual(submit(),200)
            self.assertEqual(submit(),409)
            with contextlib.closing(sqlite3.connect(path)) as db,db:
                self.assertEqual(db.execute("SELECT job,state,result FROM months").fetchall(),[("first","done","saved")])
                self.assertEqual(db.execute("SELECT text FROM monthly_annotations").fetchall(),[("補充",)])
                db.execute("UPDATE ot_users SET role='viewer'")
            self.assertEqual(submit(text="不可寫入"),403)
            self.assertEqual(submit(action="manualNoteDelete"),403)
            self.assertEqual(submit(action="manualNoteEdit"),403)

    def test_manual_note_edit_delete_only_the_selected_revision(self):
        from flask import Flask
        from ambulance_bot import overtime_web as web
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        app=Flask("edit-manual-notes",static_folder=None)
        web.install_overtime(app,lambda:root,lambda:"test",lambda:False)
        client=app.test_client()
        headers={"X-Sinpo-Overtime":"1"}
        client.post("/admin/overtime/access",headers=headers,
                    json=dict(action="setup",username="lead01",password="local-test-password",admin="test"))
        month="115-12"
        a=dict(name="甲",number="23",personId="a"*32)
        b=dict(name="乙",number="24",personId="b"*32)
        result=dict(people=[a,b])
        def submit(action,**data):
            payload=dict(month=month,job="first",stamp=2,action=action)
            return client.post("/admin/overtime/month",headers=headers,json={**payload,**data}).status_code
        import sqlite3
        with contextlib.closing(sqlite3.connect(root/"overtime"/"audit.sqlite")) as db,db, \
                mock.patch.object(web,"safe_result",return_value=result), \
                mock.patch.object(web,"_enrich_month_result"):
            db.execute("INSERT INTO months(month,job,state,result,stamp) VALUES(?, 'first','done','saved',2)",(month,))
            db.execute("INSERT INTO monthly_annotations VALUES(?,?,?,?)",(month,"office:1","原有公假",1))
            db.commit()
            web.attach_manual_notes(db,result,month)
            first=dict(member=a["manualMember"],day=30,text="補充")
            self.assertEqual(submit("manualNote",**first),200)
            self.assertEqual(submit("manualNote",**dict(first,text="保留")),200)
            db.execute("UPDATE monthly_annotations SET revision=1 WHERE text='補充'")
            db.commit()
            web.attach_manual_notes(db,result,month)
            def identity(note):
                return {k:note[k] for k in ("ref","revision")}
            old=identity(a["manualNotes"][0])
            edit=dict(old,member=b["manualMember"],day=31,text="修正")
            self.assertEqual(submit("manualNoteEdit",**{**old,**first,"text":"保留"}),409)
            self.assertEqual(submit("manualNoteEdit",**dict(edit,day=32)),400)
            self.assertEqual(submit("manualNoteDelete",**dict(old,stamp=1)),409)
            self.assertEqual(submit("manualNoteDelete",ref="office:1",revision=1),400)
            self.assertEqual(submit("manualNoteEdit",**edit),200)
            self.assertEqual(submit("manualNoteDelete",**old),409)
            web.attach_manual_notes(db,result,month)
            self.assertEqual([n["text"] for n in a["manualNotes"]],["保留"])
            moved=b["manualNotes"][0]
            self.assertEqual((moved["date"],moved["text"]),("12/31","修正"))
            self.assertEqual(submit("manualNoteDelete",**identity(moved)),200)
            self.assertEqual(submit("manualNoteDelete",**identity(moved)),409)
            self.assertEqual(submit("manualNote",**first),200)
            self.assertEqual(submit("manualNoteDelete",**old),409)
            self.assertEqual(db.execute("SELECT text FROM monthly_annotations ORDER BY rowid").fetchall(),
                             [("原有公假",),("保留",),("補充",)])
            self.assertEqual(db.execute("SELECT result FROM months").fetchone()[0],"saved")

    def test_notice_read_locks_and_upload_recheck_after_decode(self):
        import base64
        import io
        import sqlite3
        from flask import Flask
        from PIL import Image
        from ambulance_bot import overtime_web as web

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dbpath = root / "overtime" / "audit.sqlite"
            app = Flask("locks", static_folder=None)
            web.install_overtime(app, lambda: root, lambda: "test", lambda: False)
            client = app.test_client()
            headers = {"X-Sinpo-Overtime":"1"}
            def post(action, **kw):
                return client.post("/admin/overtime/month", headers=headers,
                                   json=dict(month="115-12", action=action, **kw))
            buf = io.BytesIO()
            Image.new("RGB", (30, 40)).save(buf, "PNG")
            image = base64.b64encode(buf.getvalue()).decode()
            with mock.patch.object(Image, "open") as decode:
                self.assertEqual(post("noticeUpload", image=image).status_code, 403)
                decode.assert_not_called()
            client.post("/admin/overtime/access", headers=headers,
                        json=dict(action="setup", username="lead01", password="local-test-password", admin="test"))
            with contextlib.closing(sqlite3.connect(dbpath)) as db, db:
                db.execute("INSERT INTO months(month,job,state) VALUES('115-12','first','done')")
            token = post("noticeUpload", image=image).get_json()["token"]
            statements = []
            connect = sqlite3.connect
            def traced(*args, **kwargs):
                db = connect(*args, **kwargs)
                db.set_trace_callback(statements.append)
                return db
            with mock.patch.object(web.sqlite3, "connect", traced):
                self.assertEqual(post("noticeStatus", token=token).status_code, 200)
            self.assertNotIn("BEGIN IMMEDIATE", statements)
            original = Image.open
            def changed(*args, **kwargs):
                with contextlib.closing(connect(dbpath, timeout=0)) as db, db:
                    db.execute("UPDATE months SET job='second'")
                return original(*args, **kwargs)
            with mock.patch.object(Image, "open", changed):
                self.assertEqual(post("noticeUpload", image=image).status_code, 409)
            with contextlib.closing(connect(dbpath)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM notice_images").fetchone()[0], 1)



class StopReportTests(unittest.TestCase):
    def split_stop_month(self):
        import sqlite3
        db=self.enterContext(contextlib.closing(sqlite3.connect(":memory:")))
        db.execute("CREATE TABLE monthly_annotations(month,ref,text,revision)")
        day=["○"]*31
        for d in (1,3,5,7,9,11,15,17,19,21,25,27):
            day[d-1]="休4" if d==11 else "休2"
        day[1],day[12],day[27],day[22],day[30]="○停1","⊙停3","○停1停2","△","△"
        lower=[""]*31
        lower[1],lower[12],lower[27]="停1","停3","停1停2"
        one,two=["停休","08–09","1","案件甲"],["停休","14–16","2","案件乙"]
        raw=dict(self.p,top=day,lower=lower,basic_hours=176,duty_hours=269,overtime_hours=106,
                 workdays=12,rest_total=26,pending=[28],stats={"2":[[1,0]],"13":[[3,3]],"28":[[1,1]]},
                 details={"2":[one],"13":[["停休","18–21","3","勤務"]],"28":[one,two]})
        return db,raw,one,two

    def test_stop_sources_by_case(self):
        from ambulance_bot.overtime_rules import project_stops,stop_entries
        db,p,one,two=self.split_stop_month()
        def check(stats,approvals=(),**changes):
            raw=dict(p,stats={**p["stats"],"28":stats},approvals={"28":list(approvals)},**changes)
            q=project_stops(db,"115-12",[raw],{})[0]
            rows=list(stop_entries(q,28,None))
            self.assertEqual([r["purposeSource"] for r in rows],[r["source"] for r in q["stopSources"]["28"]])
            return [(r["use"],r["purposeSource"]) for r in rows]
        paid=("超勤加班費","停休統計表")
        self.assertEqual(check([[1,1]]),[paid,("補休","工時推算")])
        self.assertEqual(check([[1,1]],role="分隊長",personId=""),[paid,("補休","工時推算")])
        self.assertEqual(check([[1,1]],overtime_hours=None),[paid,("用途待核","勤務基準表")])
        self.assertEqual(check([[1,1],[2,2]]),[paid,paid])
        self.assertEqual(check([[3,1]]),[("超勤加班費","統計拆分推算"),("補休","統計拆分推算")])
        second=[2,"補休","14–16","出勤"]
        self.assertEqual(check([[1,1]],[second]),[paid,("補休","個人差勤查核")])
        self.assertEqual(check([[1,1],[2,0]],[second])[1],("補休","停休統計表"))
        self.assertEqual(check([[1,1],[2,2]],[second]),[paid,("用途待核","資料不符")])

    def test_formal_statistics_replace_estimates_per_case_and_reconcile_total(self):
        from ambulance_bot.overtime_rules import project_stops
        db,raw,one,two=self.split_stop_month()
        previous=project_stops(db,"115-12",[raw],{})[0]
        for rows,uses,paid in (([[1,1],[2,2]],["超勤加班費","超勤加班費"],6),
                               ([[2,0],[1,1]],["超勤加班費","補休"],4),
                               ([[1,0],[2,2]],["補休","超勤加班費"],5),
                               ([[3,3]],["超勤加班費","超勤加班費"],6)):
            with self.subTest(rows=rows):
                changed=dict(previous,stats={**raw["stats"],"28":rows},pending=[28])
                current=project_stops(db,"115-12",[changed],{})[0]
                self.assertEqual(current["pending"],[])
                self.assertEqual(current["caseUses"]["28"],uses)
                self.assertNotIn("stopEstimate",current)
                self.data.update(queried="2026-12-29T09:30:31",people=[current])
                report=self.report()
                self.assertEqual([report[k] for k in ("count","hours","paid","comp","pending")],[4,7,paid,7-paid,0])
                self.assertEqual([r["use"] for r in report["rows"][-2:]],uses)
                self.assertFalse(any("推算" in r["source"] or r["warning"] for r in report["rows"][-2:]))
        self.assertEqual(previous["caseUses"]["28"],["超勤加班費","補休"])
        self.assertIn("stopEstimate",previous)
        for rows in ([[1,1],[2,None]],[[1,1],[2,1]],[[1,1],[1,1]],[[1,1],[2,2],[2,2]]):
            changed=dict(previous,stats={**raw["stats"],"28":rows})
            unresolved=project_stops(db,"115-12",[changed],{})[0]
            self.assertIn(28,unresolved["pending"])
            self.assertNotIn("28",unresolved.get("caseUses",{}))
            self.assertNotIn("stopEstimate",unresolved)

    def test_partial_stop_statistics_keep_official_and_estimate_only_missing_case(self):
        from ambulance_bot.overtime_rules import project_stops,stop_entries
        db,raw,one,two=self.split_stop_month()
        def read(**updates):
            return project_stops(db,"115-12",[dict(raw,**updates)],{})[0]
        checked=read()
        self.assertEqual(checked["pending"],[])
        self.assertEqual(checked["caseUses"]["28"],["超勤加班費","補休"])
        self.assertEqual(checked["stopEstimate"],dict(comp=3,paid=4,days={},cases={"28":["","補休"]}))
        self.data.update(queried="2026-12-29T09:30:31",people=[checked])
        report=self.report()
        self.assertEqual([report[k] for k in ("count","hours","paid","comp","pending")],[4,7,4,3,0])
        first,last=report["rows"][-2:]
        self.assertEqual((first["span"],first["use"],first["warning"]),("08–09","超勤加班費",""))
        self.assertNotIn("推算",first["source"])
        self.assertEqual((last["span"],last["use"],last["warning"]),("14–16","補休",""))
        self.assertIn("工時推算",last["source"])
        self.assertEqual(raw["stats"]["28"],[[1,1]])
        self.assertEqual(raw["pending"],[28])
        reverse=read(details=dict(raw["details"],**{"28":[two,one]}))
        self.assertEqual(reverse["caseUses"]["28"],["補休","超勤加班費"])
        self.assertEqual(read(overtime_hours=108)["caseUses"]["28"],["超勤加班費","超勤加班費"])
        for hours in (None,105,107):
            unresolved=read(overtime_hours=hours)
            self.assertIn(28,unresolved["pending"])
            self.assertEqual([e["use"] for e in stop_entries(unresolved,28,None)],["超勤加班費","用途待核"])
        for updates in (dict(warnings=["28日停休審核狀態待核"]),
                        dict(details={**raw["details"],"28":[one,["停休","08–10","2","重疊"]]}),
                        dict(details={**raw["details"],"28":[one,["停休","10–11","1","乙"],["停休","11–12","1","丙"]]}),
                        dict(approvals={"28":[[1,"補休","08–09","甲"]]}),
                        dict(stats={**raw["stats"],"28":[[1,None]]}),
                        dict(stats={**raw["stats"],"28":[[1,1],[1,1]]})):
            with self.subTest(updates=updates):
                result=read(**updates)
                self.assertIn(28,result["pending"])
                self.assertNotIn("28",result.get("caseUses",{}))

    def test_hours_estimate_unique_and_split(self):
        from ambulance_bot.overtime_rules import estimate_stops
        p = dict(self.p,top=["休2停2","○","△"]+["○"]*28,lower=["停2"]+[""]*30,
                 stats={},pending=[1],workdays=1,rest_total=2,duty_hours=24,basic_hours=24,overtime_hours=8)
        self.assertEqual(estimate_stops(p,{}),dict(comp=0,paid=2,days={"1":"超勤加班費"}))
        self.assertEqual(estimate_stops(p,{"dailyCredit":10}),dict(comp=2,paid=0,days={"1":"補休"}))
        p.update(top=["休2停1","○停1","△"]+["○"]*28,lower=["停1","停1"]+[""]*29,
                 details={str(d):[["停休","08–09","1","勤務"]] for d in (1,2)},pending=[1,2],overtime_hours=7)
        self.assertEqual(estimate_stops(p,{}),dict(comp=1,paid=1,days={}))
        p["stats"]={"1":[[1,0]]}
        self.assertEqual(estimate_stops(p,{})["days"],{"2":"超勤加班費"})
        p["approvals"]={"1":[[1,"超勤加班費","08:00–09:00","勤務"]]}
        self.assertIsNone(estimate_stops(p,{}))
        p["stats"]={}
        self.assertEqual(estimate_stops(p,{})["days"],{"2":"補休"})

    def test_estimated_stop_projected_not_saved(self):
        import sqlite3
        from ambulance_bot.overtime_rules import project_stops
        self.p.update(top=["休2停2"]+["○"]*30,lower=["停2"]+[""]*30,
                      pending=[1],stats={},workdays=1,rest_total=2,duty_hours=24,basic_hours=16,overtime_hours=6)
        raw = self.p
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE monthly_annotations(month,ref,text,revision)")
            def read():
                return project_stops(db,"115-12",[raw],{})[0]
            self.p = self.data["people"][0] = read()
            self.assertEqual(self.p["pending"],[])
            self.assertEqual(self.p["stopEstimate"]["days"],{"1":"補休"})
            self.assertEqual(self.report()["comp"],2)
            self.assertIn("工時推算",self.report()["rows"][0]["source"])
            self.assertEqual((raw["pending"],raw["stats"],raw["approvals"]),([1],{},{}))
            self.assertNotIn("stopEstimate",raw)
            self.assertNotIn("stopChoices",raw)
            ref = self.p["stopChoices"]["1"]["ref"]
            db.execute("INSERT INTO monthly_annotations VALUES('115-12',?,'超勤加班費',1)",(ref,))
            self.assertNotIn("stopEstimate",read())
            self.assertEqual(read()["stopChoices"]["1"]["use"],"超勤加班費")
            self.assertEqual(read()["stopSources"]["1"][0]["source"],"手動指定")
            raw["stats"]={"1":[[2,0]]}
            updated=read()
            self.assertFalse(updated["pending"])
            self.assertEqual(updated["stopSources"]["1"][0]["use"],"補休")
            self.assertNotIn("stopChoices",updated)

    def test_hours_estimate_rejects_unverified_month(self):
        from ambulance_bot.overtime_rules import estimate_stops
        p = dict(self.p,top=["休2停2","補","連△","公","休2△2●2"]+["○"]*26,
                 lower=["停2"]+[""]*30,stats={},pending=[1],workdays=2,rest_total=4,
                 duty_hours=50,basic_hours=64,overtime_hours=10)
        self.assertEqual(estimate_stops(p,{})["days"],{"1":"超勤加班費"})
        for change in (dict(basic_hours=None),dict(workdays=1),dict(rest_total=5),dict(duty_hours=49),
                       dict(overtime_hours=11),dict(overtime_hours=7),dict(overtime_hours=9.5),
                       dict(top=p["top"][:-1]+["未明"]),dict(lower=["停1"]+[""]*30),
                       dict(details={"1":[["停休","08–09","1","勤務"]]}),
                       dict(details={"1":[["停休","09–10","1","事由"]]*2}),dict(stats={"1":[[2,None]]}),
                       dict(warnings=["1日停休審核狀態待核"])):
            with self.subTest(change=change):
                self.assertIsNone(estimate_stops(dict(p,**change),{}))
        self.assertEqual(estimate_stops(dict(p,overtime_hours=9),{}),dict(comp=1,paid=1,days={}))
        self.assertEqual(estimate_stops(p,{"compCredit":13,"officeCredit":9})["days"],{"1":"補休"})

    def test_archived_daily_totals_infer_use_without_inventing_detail(self):
        from ambulance_bot.overtime_rules import estimate_stops,stop_entries
        p = dict(self.p,top=["○停2","休2"]+["○"]*28,lower=["停2"]+[""]*29,
                 stats={},details={},pending=[],workdays=1,rest_total=2,duty_hours=24,
                 basic_hours=16,overtime_hours=6)
        for role in ("隊員","分隊長"):
            estimate = estimate_stops(dict(p,role=role),{})
            self.assertEqual(estimate,dict(comp=2,paid=0,days={"1":"補休"}))
            item, = stop_entries(dict(p,stopEstimate=estimate),1,None)
            self.assertEqual((item["use"],item["slots"],item["reason"]),("補休",[],""))
            self.assertIn("缺勤務明細",item["warning"])
            self.assertEqual(item["source"],"基準表日計（用途依工時推算）")
        self.assertIsNone(estimate_stops(dict(p,lower=["停1"]+[""]*29),{}))
        self.assertIsNone(estimate_stops(dict(p,details={"2":[["休息","08–10","2",""]]}),{}))

    def test_archived_statistics_need_matching_month_before_clearing_pending_use(self):
        import sqlite3
        from ambulance_bot.overtime_rules import project_stops,stop_entries
        p = dict(self.p,top=["○停2","休2"]+["○"]*28,lower=["停2"]+[""]*29,
                 details={},pending=[1],workdays=1,rest_total=2,duty_hours=24,basic_hours=16,overtime_hours=6)
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE monthly_annotations(month,ref,text,revision)")
            def read(**updates):
                return project_stops(db,"115-11",[dict(p,**updates)],{})[0]
            checked = read()
            self.assertEqual(checked["pending"],[])
            self.assertNotIn("stopEstimate",checked)
            item, = stop_entries(checked,1,None)
            self.assertEqual((item["use"],item["source"]),("補休","基準表日計"))
            self.assertIn("時段待核",item["warning"])
            self.assertIn("事由待補",item["warning"])
            self.assertEqual(p["pending"],[1])
            for change in (dict(overtime_hours=8),dict(stats={"1":[[2,1]]},overtime_hours=7),
                           dict(details={"2":[["休息","08–10","2",""]]}),dict(lower=["停1"]+[""]*29),
                           dict(lower=["停2停 1"]+[""]*29),dict(lower=["停2停0"]+[""]*29),
                           dict(stats={"1":[[2,0]],"31":[[1,1]]}),dict(approvals={"31":[[2,"補休"]]}),
                           dict(warnings=["停休審核狀態待核"])):
                with self.subTest(change=change):
                    self.assertEqual(read(**change)["pending"],[1])

    def test_zero_rest_is_still_a_workday(self):
        from ambulance_bot.overtime_rules import estimate_stops
        p = dict(self.p,top=["○停2","休0"]+["○"]*29,lower=["停2"]+[""]*30,
                 stats={},pending=[1],workdays=1,rest_total=0,duty_hours=26,basic_hours=24,overtime_hours=2)
        self.assertEqual(estimate_stops(p,{}),dict(comp=0,paid=2,days={"1":"超勤加班費"}))
        p["top"][1]="休0停0"
        self.assertIsNone(estimate_stops(p,{}))

    def test_sync_progress_and_failure_keep_previous_result(self):
        import sqlite3
        from ambulance_bot.overtime_worker_results import record_month_progress
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE months(job,updated,state,info,result)")
            db.execute("INSERT INTO months(job,result) VALUES('job','saved')")
            db.execute("CREATE TABLE query_progress(job,code,count,total,number,changed)")
            db.execute("INSERT INTO query_progress(job,code) VALUES('job','base')")
            for code,phase in (("syncBase","progress"),("base_sync","failed")):
                record_month_progress(db,{},dict(code=code),1,"job",phase)
            state,info,result = db.execute("SELECT state,info,result FROM months").fetchone()
            self.assertEqual((state,result),("failed","saved"))
            self.assertIn("差勤同步未確認",info)
            record_month_progress(db,{},dict(code="base_permission"),2,"job","failed")
            state,info,result = db.execute("SELECT state,info,result FROM months").fetchone()
            self.assertEqual((state,result),("failed","saved"))
            self.assertIn("幹部",info)

    def setUp(self):
        self.p = dict(name="測試甲", number="1", personId="a", role="隊員",
                      top=["○停2","休2","⊙停1"], lower=["停2","","停1"],
                      details={"1":[["停休","23–01","2","支援火警"]]},
                      stats={"1":[[2,0]]}, approvals={}, pending=[])
        self.data = dict(month="115-12", queried="2026-12-02T20:00:00", people=[self.p])
        self.roster = [(1,"測試甲","A班"),(2,"測試乙","B班")]

    def report(self, overrides=None):
        from ambulance_bot.overtime_rules import stop_report
        return stop_report([(self.data,self.roster,{1}, {})],overrides or {})

    def test_cutoff_zero_shift_and_heat(self):
        self.data["people"].append(dict(self.p, number="2", name="測試乙", personId="b",
                                       top=["○","休2","○"], lower=["","",""], details={}, stats={}))
        r = self.report()
        self.assertEqual((r["hours"],r["count"],r["active"],r["comp"]),(2,1,1,2))
        self.assertEqual([p["hours"] for p in r["people"]],[2,0])
        self.assertEqual(r["teams"]["B班"]["days"],1)
        self.assertEqual(r["teams"]["A班"]["hours"],2)
        self.assertEqual(r["heat"][23],1)
        self.assertEqual(r["heat"][0],1)
        self.assertEqual(r["daily"][0]["holiday"],True)
        self.assertEqual(r["reasons"],{"火警":2})
        self.assertEqual(self.report({r["rows"][0]["key"]:"勤務支援"})["reasons"],{"勤務支援":2})

    def test_sources_do_not_add_or_replace_reason(self):
        self.p["approvals"]={"1":[[2,"補休","23:00–01:00","救護"]]}
        self.assertEqual(self.report()["reasons"],{"火警":2})
        self.p["stats"]={"1":[[2,2]]}
        self.assertEqual(self.report()["pending"],2)
        self.p["details"]["1"]*=2
        r=self.report()
        self.assertEqual(r["hours"],2)
        self.assertIn("疑似重複",r["rows"][0]["warning"])
        self.p["details"]={}
        self.p["approvals"]={}
        r=self.report()
        self.assertEqual(r["reasons"],{"事由待補":2})
        self.assertEqual(r["unplaced"],2)

    def test_missing_and_conflicting(self):
        self.p["stats"]={"1":[[2,None]]}
        unresolved=self.report()
        self.assertEqual(unresolved["pending"],2)
        self.assertIn("統計時數不符",unresolved["rows"][0]["warning"])
        self.p["lower"][0]="停1"
        self.p["stats"]={}
        self.p["details"]["1"][0][2]="1"
        r=self.report()
        self.assertEqual(r["hours"],0)
        self.assertIn("時數",r["rows"][0]["warning"])
        self.p["details"]={}
        self.p["lower"][0]="停2"
        self.p["stopChoices"]={"1":dict(fallback=True,use="補休")}
        self.assertEqual(self.report()["comp"],2)


    def test_report_route_and_workbook(self):
        import base64
        import io
        import openpyxl
        import sqlite3
        from flask import Flask
        from ambulance_bot import overtime_web as web
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = Flask("stop-report",static_folder=None)
        web.install_overtime(app,lambda:root,lambda:"test",lambda:False)
        client = app.test_client()
        headers = {"X-Sinpo-Overtime":"1"}
        def post(**options):
            return client.post("/admin/overtime/month",headers=headers,
                               json=dict(month="115-12",action="stopReport",**options))
        self.assertEqual(post().status_code,403)
        client.post("/admin/overtime/access",headers=headers,
                    json=dict(action="setup",username="lead01",password="local-test-password",admin="test"))
        dbpath = root/"overtime"/"audit.sqlite"
        with contextlib.closing(sqlite3.connect(dbpath)) as db, db:
            db.execute("INSERT INTO months(month,job,state,result) VALUES('115-12','saved','done','{}')")
        self.p["details"]["1"][0][3]="=1+2"
        with mock.patch.object(web,"safe_result",return_value=self.data), \
                mock.patch.object(web,"BOOK_ROOT",root),mock.patch.object(web,"book_bytes",side_effect=OSError):
            self.assertEqual(post(categories={"bad":"任意"}).status_code,400)
            result = post(annual=True)
            self.assertEqual(result.status_code,200)
            self.assertEqual(len(result.json["report"]["missing"]),11)
            self.assertIn("待核",result.json["report"]["teams"])
            raw = base64.b64decode(post(export=True).json["workbook"])
            book = openpyxl.load_workbook(io.BytesIO(raw))
            self.assertEqual(book.sheetnames,["全隊統計","個人統計","原因分析","原始停休明細"])
            cell = book.worksheets[3]["J2"]
            self.assertEqual((cell.value,cell.data_type),("=1+2","s"))
            self.assertEqual(book.active["B2"].value,2)
            book.close()
        with contextlib.closing(sqlite3.connect(dbpath)) as db:
            self.assertEqual(db.execute("SELECT state,job,result FROM months").fetchone(),("done","saved","{}"))

    def test_exclude_only_trainees_by_role(self):
        from ambulance_bot.overtime_rules import stop_report
        for role in ("替代役","實習生","替代役實習生"):
            roster=[(1,"測試甲","A班"),(29,"測試丙",role)]
            extra=dict(self.p,name="測試丙",number="29",personId="c")
            data=dict(self.data,people=[self.p,extra])
            r=stop_report([(data,roster,None,{})],{})
            self.assertEqual((r["hours"],r["active"],r["days"]),(2,1,1))
            self.assertEqual(len(r["people"]),1)
            self.assertEqual(len(r["rows"]),1)
            self.assertEqual(r["months"][0]["missingNumbers"],[])
        roster[1]=(29,"測試丙","B班")
        self.assertEqual(stop_report([(data,roster,None,{})],{})["hours"],4)
        extra["role"]="實習生"
        self.assertEqual(stop_report([(data,[],None,{})],{})["hours"],2)

    def test_annual_identity_and_incomplete_roster(self):
        import copy
        from ambulance_bot.overtime_rules import stop_report
        old=copy.deepcopy(self.data)
        old.update(month="115-11",queried="2026-11-02T02:00:00")
        old["people"][0].pop("personId")
        roster=[(1,"測試甲","A班"),(29,"測試丙","B班")]
        r=stop_report([(old,roster,None,{}),(self.data,roster,None,{})],{})
        self.assertEqual(len(r["people"]),1)
        self.assertEqual(r["active"],1)
        self.assertEqual(r["people"][0]["hours"],4)
        self.assertEqual(r["months"][1]["missingNumbers"],[29])
        self.assertEqual(r["months"][1]["roster"],2)
        other=copy.deepcopy(self.data)
        other["people"][0]["personId"]="second"
        r=stop_report([(old,roster,None,{}),(self.data,roster,None,{}),(other,roster,None,{})],{})
        self.assertEqual(len(r["people"]),3)

    def test_team_change_overlap_and_split(self):
        from ambulance_bot.overtime_rules import stop_report
        import copy
        self.p["details"]["1"]=[["停休","08-09","1","火警"],["停休","09-10","1","救護"]]
        self.p["approvals"]={"1":[[1,"補休","08-09",""],[1,"超勤加班費","09-10",""]]}
        self.p["stats"]={"1":[[2,1]]}
        prior=copy.deepcopy(self.data)
        prior["month"]="115-11"
        prior["queried"]="2026-11-02T20:00:00"
        r=stop_report([(prior,[(1,"測試甲","B班")],None,{}),(self.data,self.roster,{1},{})],{})
        self.assertEqual((r["active"],r["comp"],r["paid"]),(1,2,2))
        self.assertEqual(r["people"][0]["teams"],["B班","A班"])
        self.assertEqual(r["teams"]["B班"]["hours"],2)
        self.p["details"]["1"][1][1]="08-09"
        self.assertEqual(self.report()["hours"],0)
        self.p["details"]["1"]=[["停休","08-10","2","火警"]]
        self.p["top"][0]="休2停2"
        r=stop_report([(self.data,self.roster,{1},{("1","測試甲"):{1:[8,11]}})],{})
        self.assertIn("原排休息時段不符",r["rows"][0]["warning"])
        self.assertEqual(r["pending"],2)


class OvertimeQueryTests(unittest.TestCase):
    def setUp(self):
        from flask import Flask
        from ambulance_bot import overtime_web as web
        import inspect
        import sqlite3
        from contextlib import nullcontext

        self.web = web
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        app = Flask("overtime-test", static_folder=None)
        self.gui_allowed = False
        web.install_overtime(app, lambda: Path(self.folder), lambda: None, lambda: self.gui_allowed)
        self.client = app.test_client()
        self.enterContext(mock.patch.object(web, "closing", nullcontext))
        self.enterContext(mock.patch.object(web, "sqlite3", wraps=sqlite3))
        web.sqlite3.Row = sqlite3.Row
        web.sqlite3.connect.return_value = self.db
        self.enterContext(app.test_request_context("/admin/overtime/month", method="POST"))
        actions = inspect.getclosurevars(app.view_functions["overtime_month"]).nonlocals
        self.transaction = actions["transaction"]
        self.read_month = actions["read_month"]
        with self.transaction():
            pass
        self.statements = []
        self.db.set_trace_callback(self.statements.append)

    def test_submitted_december_is_frozen_once_without_an_export(self):
        import hashlib
        from ambulance_bot.overtime_queue import claim_close
        month="115-12"
        digest=hashlib.sha256(b"{}").hexdigest()
        read=mock.Mock(return_value=dict(closeTag="tag",result=dict(people=[{}]*27)))
        with self.transaction() as db:
            db.execute("INSERT INTO months VALUES(?,?,'done','',?,'{}','{}',?,'')",(month,'a'*32,10,10))
            self.web.freeze_submitted_december(db,read,"10 "+"a"*64,11)
            self.assertIsNone(self.web.close_status(db,month))
            read.assert_not_called()
            self.web.freeze_submitted_december(db,read,"10 "+digest,11)
            saved=self.web.close_status(db,month)
            self.assertEqual(saved["state"],"closed")
            self.assertIn("未重新匯出",saved["info"])
            self.assertEqual(len(json.loads(saved["snapshot"])["result"]["people"]),27)
            self.assertIsNone(claim_close(db,12,["甲"]))
            db.execute("UPDATE month_close SET state='open' WHERE month=?",(month,))
            self.web.freeze_submitted_december(db,read,"10 "+digest,13)
            self.assertEqual(self.web.close_status(db,month)["state"],"open")
            read.assert_called_once()

    def test_month_export_needs_receipt_and_locks_until_reopened(self):
        import time
        from ambulance_bot.overtime_queue import claim_close
        self.gui_allowed=True
        now=int(time.time())
        headers={"X-Sinpo-Overtime":"1"}
        month="115-12"
        def post(action,**fields):
            return self.client.post("/admin/overtime/month",headers=headers,json=dict(month=month,action=action,**fields))
        def reply(**data):
            return self.client.post("/api/sinposmart/overtime",json=dict(action="closeResult",**data))
        self.assertEqual(post("closeMonth").status_code,403)
        self.db.execute("INSERT INTO access VALUES(1,'test','test',0,0)")
        self.db.execute("INSERT INTO ot_users VALUES('lead','owner',NULL,1,0,0,0)")
        self.db.execute("INSERT INTO months VALUES(?,?,'done','',?,'{}','{}',?,'')",(month,'a'*32,now,now))
        self.db.execute("INSERT INTO officers VALUES(1,?,?)",('["甲"]',now))
        self.db.commit()
        import inspect
        auth=inspect.getclosurevars(self.client.application.view_functions["overtime_month"]).nonlocals
        sign=inspect.getclosurevars(auth["session_info"]).nonlocals["session_signer"]
        import hashlib
        nonce="a"*64
        self.db.execute("INSERT INTO ot_sessions VALUES(?,?,?)",(hashlib.sha256(nonce.encode()).hexdigest(),"lead",now+60))
        self.db.commit()
        self.client.set_cookie("ot_session",sign("test").dumps(nonce))
        person=dict(name="甲",role="小隊長",top=["休2"]*31,workdays=12,rest_total=24,duty_hours=250,overtime_hours=80)
        args=dict(leader="甲",stamp=now,job="a"*32,notes=[[["","無"]]])
        with mock.patch.object(self.web,"safe_result",return_value=dict(people=[person])), \
                mock.patch.object(self.web,"_enrich_month_result",return_value={}), \
                mock.patch.object(self.web,"review_metadata"), mock.patch.object(self.web,"day_reasons",return_value={}):
            self.assertEqual(post("closeMonth",closeTag="stale",**args).status_code,409)
            tag=post("read").get_json()["closeTag"]
            self.assertEqual(post("closeMonth",closeTag=tag,**args).status_code,200)
            self.assertEqual(post("query").status_code,423)
            with self.transaction():
                self.assertIsNone(claim_close(self.db,now,["乙"]))
                ticket=claim_close(self.db,now,["甲"])
                self.assertIsNone(claim_close(self.db,now,["甲"]))
            keys=dict(job=ticket["job"],lease=ticket["lease"])
            self.assertEqual(reply(**keys,success=True).status_code,400)
            self.assertEqual(reply(**keys,success=True,hashes=["a"*64]*3,sequence=2).status_code,200)
            self.assertEqual(reply(**keys,success=False).status_code,409)
            self.assertEqual(post("books").status_code,423)
            frozen=post("read").get_json()["closure"]
            self.assertEqual(frozen["state"],"closed")
            self.assertIn("第 2 版",frozen["info"])
            self.assertEqual(post("reopenMonth",closeJob="old").status_code,409)
            self.assertEqual(post("reopenMonth",closeJob=keys["job"]).status_code,200)
            self.assertNotIn("closure",post("read").get_json())

    def test_closed_month_excludes_daily_run_and_reopen_restores_it(self):
        from ambulance_bot.overtime_queue import schedule_query
        with self.transaction() as db, mock.patch("ambulance_bot.overtime_queue.due_months",
                                                  return_value=[("2027-01-02","115-12")]):
            db.execute("INSERT INTO daily VALUES(1,'甲')")
            db.execute("INSERT INTO month_close(month,state) VALUES('115-12','closed')")
            self.assertIsNone(schedule_query(db,1,["甲"]))
            self.assertFalse(db.execute("SELECT * FROM runs").fetchall())
            db.execute("UPDATE month_close SET state='open'")
            self.assertEqual(schedule_query(db,1,["甲"])["month"],"115-12")

    def test_manual_note_identity_date_and_snapshot(self):
        from werkzeug.exceptions import BadRequest, Conflict
        from ambulance_bot.overtime_web import save_manual_note, attach_manual_notes
        month="116-02"
        p=dict(name="甲",personId="a"*32,number="23",top=[""]*28,lower=[""]*28)
        result=dict(people=[p])
        attach_manual_notes(self.db,result,month)
        item=dict(member=p["manualMember"],day=28,text="  補充說明  ")
        save_manual_note(self.db,month,10,"test",result,item)
        for extra in ({},{"member":"b"*32}):
            with self.assertRaises(Conflict):
                save_manual_note(self.db,month,11,"test",result,dict(item,**extra))
        for extra in (dict(day=0),dict(day=True),dict(day=29),dict(text=" "),dict(text="a\nb"),dict(text="長"*161)):
            with self.assertRaises(BadRequest):
                save_manual_note(self.db,month,12,"test",result,dict(item,**extra))
        save_manual_note(self.db,month,13,"test",result,dict(item,text="另一件"))
        other=dict(p,personId="b"*32)
        attach_manual_notes(self.db,dict(people=[other]),month)
        self.assertFalse(other.get("manualNotes"))
        p["number"]="24"
        attach_manual_notes(self.db,result,month)
        self.assertEqual(sorted(n["text"] for n in p["manualNotes"]),["另一件","補充說明"])
        self.assertEqual(p["manualNotes"][0]["date"],"02/28")
        attach_manual_notes(self.db,result,"116-03")
        self.assertFalse(p.get("manualNotes"))
        with self.assertRaises(Conflict):
            save_manual_note(self.db,month,15,"test",dict(people=[p,dict(p)]),item)

    def test_personal_review_does_not_claim_or_signal_worker(self):
        import time
        payload = dict(action="personalOfficeRule", name="甲", month="116-01")
        def request():
            return self.client.post("/api/sinposmart/overtime", json=payload)
        self.assertEqual(request().status_code,403)
        self.gui_allowed = True
        folder = Path(self.folder)/"overtime"/"maintenance"
        folder.mkdir(parents=True, exist_ok=True)
        marker = folder/"deploy.hold"
        marker.write_text("a"*32+" "+str(int(time.time())+120), encoding="ascii")
        self.assertEqual(request().status_code,409)
        self.assertFalse(list(folder.glob("*.ready")))
        marker.write_text("a"*32+" 1", encoding="ascii")
        with self.db:
            self.db.execute("INSERT INTO team (id,state,month) VALUES (1,'writing','116-01')")
        self.assertEqual(request().status_code,409)
        with self.db:
            self.db.execute("UPDATE team SET state='queued'")
        self.statements.clear()
        self.assertEqual(request().status_code,200)
        self.assertEqual(self.db.execute("SELECT state FROM team").fetchone()[0], "queued")
        self.assertFalse(any(q.strip().upper().startswith(("UPDATE ", "INSERT ", "DELETE "))
                             for q in self.statements))

    def test_personal_office_rule(self):
        from ambulance_bot.overtime_worker_dispatch import office_rule
        folder = Path(self.folder)/"overtime"
        folder.mkdir(exist_ok=True)
        (folder/"office_calendar.json").write_text('{"116-01":[2,4]}', encoding="utf8")
        adjacent = {"甲":{"previous":["補"]*31}, "乙":{"following":["公"]*28}}
        with mock.patch("ambulance_bot.overtime_worker_results.adjacent_rows", return_value=adjacent):
            self.assertEqual(office_rule(self.db,"116-01",folder)["adjacent"], adjacent)
            one = self.web.personal_office_rule(self.db, dict(month="116-01", name="甲"), folder)
            self.assertEqual(one["rule"], dict(month="116-01", red=[2,4], minimum=7,
                                               previous=adjacent["甲"]["previous"], following=None))
            self.assertNotIn("乙",str(one))

    def test_personal_rest_review(self):
        import hashlib
        from werkzeug.exceptions import Conflict
        web=self.web
        data=dict(month="116-01",name="甲",no=8,digest=hashlib.sha256(b"fixture").hexdigest())
        person=dict(name="甲",number="8",role="隊員",personId="a"*32,top=["休2","休2"],lower=["","公2"],
                    workdays=2,rest_total=4,moves=[],warnings=[],details={
                        str(d):[["休息","08–10","2",""]] for d in (1,2)})
        result=dict(people=[person],rule=dict(member=2,extra=0))
        self.db.execute("INSERT INTO months VALUES('116-01','job','done','',1,'{}','{}',7,'')")
        folder=Path(self.folder)/"overtime"
        folder.mkdir(exist_ok=True)
        (folder/"rest_sheet.txt").write_text("a"*25,encoding="utf8")
        with mock.patch.multiple(web,safe_result=mock.Mock(return_value=result),
                book_list=mock.Mock(return_value=("book",["book"],folder)),
                checked_book=mock.Mock(return_value=(b"fixture",())),
                book_roster=mock.Mock(return_value=[(8,"甲",{1:[12,13],2:[10,11]})]),
                rest_edges=mock.Mock(return_value={"2027-02-01":{"甲":[8,9],"乙":[12,13]}})):
            def review(**extra):
                return web.personal_rest_review(self.db,{**data,**extra},1,folder)
            out=review()
            self.assertEqual([i["day"] for i in out["review"]],[1])
            self.assertEqual(out["review"][0]["hours"],[12,13])
            self.assertNotIn("personId",out["review"][0])
            self.assertNotIn("乙",str(out))
            for kw in (dict(no=9),dict(name="乙"),dict(digest="0"*64)):
                with self.assertRaises(Conflict):
                    review(**kw)
            person["warnings"]=["休息異動表未核實"]
            with self.assertRaises(Conflict):
                review()

    def test_excel_only(self):
        from ambulance_bot.overtime_worker_results import finish_month_job
        from ambulance_bot.overtime_rules import valid_result
        from copy import deepcopy
        from werkzeug.exceptions import Conflict
        db=self.db
        p=dict.fromkeys("stats approvals moves warnings workdays rest_total pending summary gaps capacity notes".split(), [])
        p.update(name="甲",role="隊員",number="4",personId="a"*32,top=["休2"]*28,
                 lower=[""]*28,reports=[""]*3,details={},plan={},historyCodes={"1":"○"})
        result=dict(month="115-02",people=[p],queried="old",rule={})
        self.assertTrue(valid_result(result,"115-02"))
        db.execute("INSERT INTO months VALUES('115-02','job','running','lease',1,?,?,7,'')",
                   (json.dumps(dict(action="excelOnly")),json.dumps(result)))
        row=db.execute("SELECT * FROM months").fetchone()
        def finish(fresh):
            finish_month_job(db,row,dict(result=fresh),10,"job",response=dict)
        bad=deepcopy(result)
        bad["people"][0]["top"][0]="○"
        with self.assertRaises(Conflict):
            finish(bad)
        fresh=deepcopy(result)
        fresh["people"][0]["plan"]={"1":2}
        finish(fresh)
        saved=db.execute("SELECT * FROM months").fetchone()
        self.assertEqual(json.loads(saved["result"]),fresh)
        self.assertIn("Excel",saved["info"])
        self.assertIn("部分",saved["info"])

    def test_missing_claim_uses_month_balance_without_changing_raw_data(self):
        from ambulance_bot.overtime_worker_dispatch import claim_worker_job
        from ambulance_bot.overtime_worker_results import finish_month_job
        from ambulance_bot.overtime_queue import enqueue
        db = self.db
        person = dict(name="甲",number="28",role="隊員",personId="a"*32,workdays=1,rest_total=2,
                      top=["休2停2","補"]+["○"]*29,lower=["停2"]+[""]*30,duty_hours=24,
                      basic_hours=24,overtime_hours=8,stats={},approvals={},warnings=[],pending=[1],
                      details={"1":[["停休","08–10","2","勤務"]]},reports=[""]*3,summary="",plan={},
                      moves=[],gaps={},capacity={},notes={})
        result = dict(month="115-12",people=[person],queried="2026-12-25T08:00:00",rule={})
        db.execute("INSERT INTO hour_limits VALUES('115',?)",(json.dumps(dict(compCredit=10)),))
        db.execute("INSERT INTO months VALUES('115-12','old','done','',1,'{}',?,7,'')",(json.dumps(result),))
        enqueue(db,dict(action="missing",month="115-12"),1,"job")
        data=dict(channel="independent",books=True,pid=42,version="2026.12.21.2201",leaders=["甲"])
        db.execute("INSERT INTO query_worker VALUES(1,42,?,'idle',10,'')",(data["version"],))
        task = claim_worker_job(db,data,10,None,book_root=Path(self.folder),storage=lambda:Path(self.folder),
                                response=dict,rest_edges=lambda *_:{},book_block_reason=lambda *_:"")["task"]
        self.assertEqual(task["previous"]["people"][0].pop("stopBalance"),dict(comp=2,hours={"1":2}))
        self.assertEqual(task["previous"],result)
        row = db.execute("SELECT * FROM months").fetchone()
        finish_month_job(db,row,dict(result=result),11,"job",response=dict)
        row = db.execute("SELECT * FROM months").fetchone()
        self.assertEqual(json.loads(row["result"]),result)
        self.assertNotIn("停休待查",row["info"])
        view = self.read_month(db,"115-12",row,12).json["result"]["people"][0]
        self.assertEqual(view["pending"],[])
        self.assertEqual(view["stopEstimate"]["days"],{"1":"補休"})
        self.assertEqual(self.web.stop_history(db,"115-12",False)[0][0]["people"][0]["stopEstimate"],view["stopEstimate"])
        db.execute("INSERT INTO monthly_annotations(month,ref,text,revision) VALUES('115-12',?,'補休',1)",
                   (view["stopChoices"]["1"]["ref"],))
        person.update(stats={"1":[[2,2]]},pending=[])
        finish_month_job(db,row,dict(result=result),12,"job",response=dict)
        saved = db.execute("SELECT * FROM months").fetchone()
        self.assertNotIn("仍有停休待查",saved["info"])
        self.assertEqual(json.loads(saved["result"])["people"][0]["pending"],[])

    def test_smart_claim_deadline_and_lost_response(self):
        from ambulance_bot import overtime_worker_dispatch as dispatch, overtime_corrections as log
        db=self.db
        month="115-12"
        db.execute("INSERT INTO team VALUES(1,'smart','confirmed',?,'幹部','revision',NULL,'',99,'等待')",(month,))
        items={}
        for no,day in [(23,28),(24,28),(23,30),(24,30)]:
            name="甲" if no==23 else "乙"
            items[str(len(items))]=dict(kind="rest",no=no,day=day,name=name,partner=30 if day==28 else 28)
            log.operation(db,month,99,"測試","休息校正","Excel",job="smart",name=name,number=no,
                          day=day,target="休息",status="處理中")
        bundle=dict(book="12.xlsm",items=items)
        db.execute("INSERT INTO team_review VALUES(1,'smart','','',?)",(json.dumps(bundle),))
        db.execute("INSERT INTO team_selection VALUES(1,'smart','{}',?)",(json.dumps(list(items)),))
        data=dict(channel="independent",books=True,pid=42,version="2026.12.28.1942",leaders=["幹部"],team=True,
                  teamWriter=True,directReview=True,cleanup=True,revisionSupport=True,smartSupport=True,
                  staffSupport=True,scheduleReview=True)
        def team():
            return db.execute("SELECT * FROM team").fetchone()
        def claim(now,elapsed=0,state="idle",heartbeat=None):
            db.execute("INSERT OR REPLACE INTO query_worker VALUES(1,42,?,?,?,'')",
                       (data["version"],state,heartbeat or now))
            with mock.patch.object(dispatch,"monotonic",side_effect=[0,elapsed]):
                return dispatch.claim_worker_job(db,data,now,team(),book_root=Path(self.folder),
                    storage=lambda:Path(self.folder),rest_edges=lambda *_:{},response=dict,
                    revision_book=lambda *_:bundle["book"],book_block_reason=lambda *_:"")["task"]
        self.assertIsNone(claim(100,10.5))
        self.assertEqual((team()["state"],team()["lease"],team()["updated"]),("confirmed","",99))
        task=claim(115)
        self.assertEqual(len(task["batches"]["rest"]),4)
        self.assertEqual(team()["state"],"writing")
        self.assertEqual(team()["info"],dispatch.TEAM_WAITING_ACK)
        self.assertIsNone(claim(204))
        self.assertIsNone(claim(205,state="busy"))
        self.assertIsNone(claim(205,heartbeat=115))
        self.assertEqual(team()["state"],"writing")
        self.assertIsNone(claim(206))
        self.assertEqual((team()["state"],team()["lease"]),("failed",""))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM ot_operations WHERE status='未確認'").fetchone()[0],4)
        self.assertIsNone(claim(230))
        from werkzeug.exceptions import Conflict
        with self.assertRaises(Conflict):
            self.web.read_worker_book(db,{"offset":0},team(),"smart",task["lease"],response=dict)
        self.assertIsNone(db.execute("SELECT 1 FROM months WHERE state='queued'").fetchone())

    def test_smart_first_book_ack_requires_matching_lease(self):
        from ambulance_bot import overtime_worker_dispatch as dispatch
        from werkzeug.exceptions import Conflict
        db=self.db
        db.execute("INSERT INTO team VALUES(1,'smart','writing','115-12','幹部','revision',NULL,'lease',100,?)",
                   (dispatch.TEAM_WAITING_ACK,))
        def team():
            return db.execute("SELECT * FROM team").fetchone()
        def read(lease,offset):
            return self.web.read_worker_book(db,{"offset":offset},team(),"smart",lease,response=dict)
        with mock.patch.object(self.web,"book_list",return_value=("book",{"book":1},None)), \
             mock.patch.object(self.web,"book_bytes",return_value=b"test"), \
             mock.patch.object(self.web,"book_roster"):
            with self.assertRaises(Conflict):
                read("other",0)
            self.assertEqual(team()["info"],dispatch.TEAM_WAITING_ACK)
            read("lease",0)
            self.assertIn("已接收",team()["info"])
            db.execute("UPDATE team SET info='核對中',updated=120")
            read("lease",0)
            self.assertEqual((team()["info"],team()["updated"]),("核對中",120))

    def test_readback_retry_only_reclaims_the_same_read_only_scope(self):
        from ambulance_bot.overtime_worker_dispatch import claim_worker_job
        from ambulance_bot.overtime_queue import enqueue
        db=self.db
        days=[[i,"甲"+chr(0x4e00+i),d] for d in (1,2) for i in range(1,25) if d==1 or i<=17]
        data=dict(channel="independent",books=True,pid=42,version="2026.12.31.2142",leaders=["甲"],
                  teamRefresh=True,readOnlyTeam=True)
        def claim(now,state="idle"):
            db.execute("INSERT OR REPLACE INTO query_worker VALUES(1,42,?,?,?,'')",(data["version"],state,now))
            return claim_worker_job(db,data,now,None,book_root=Path(self.folder),storage=lambda:Path(self.folder),
                                    response=dict,rest_edges=lambda *_:{},book_block_reason=lambda *_:"")["task"]
        enqueue(db,dict(action="query",month="116-01",leader="甲",teamDays=days),1,"probe")
        first=claim(10)
        self.assertIsNone(claim(99))
        self.assertIsNone(claim(100,"busy"))
        second=claim(101)
        self.assertIsNotNone(second)
        self.assertEqual((second["job"],second["action"],second["teamDays"]),("probe","query",days))
        self.assertNotEqual(first["lease"],second["lease"])
        self.assertIsNone(claim(192))
        self.assertEqual(db.execute("SELECT state FROM months").fetchone()[0],"failed")

    def test_claim_guard(self):
        from ambulance_bot.overtime_worker_dispatch import claim_worker_job
        from ambulance_bot.overtime_queue import enqueue
        from unittest.mock import patch
        db=self.db
        data=dict(channel="independent",books=True,pid=42,version="2026.12.21.2201",leaders=["甲"])
        def claim(now,state="idle"):
            db.execute("INSERT OR REPLACE INTO query_worker VALUES(1,42,?,?,?,'')",(data["version"],state,now))
            return claim_worker_job(db,data,now,None,book_root=Path(self.folder),storage=lambda:Path(self.folder),
                                    response=dict,rest_edges=lambda *_:{},book_block_reason=lambda *_:"")["task"]
        def start(**extra):
            enqueue(db,dict(action="query",month="115-12",leader="甲",**extra),1,"job")
        def status():
            return db.execute("SELECT state FROM months").fetchone()[0]
        start()
        with patch("ambulance_bot.overtime_worker_dispatch.monotonic",side_effect=[0,6]):
            self.assertIsNone(claim(2))
        self.assertEqual(status(),"queued")
        first=claim(10)
        self.assertIsNone(claim(54))
        self.assertIsNone(claim(55,"busy"))
        second=claim(56)
        self.assertNotEqual(first["lease"],second["lease"])
        self.assertEqual(first["job"],second["job"])
        self.assertNotIn("_reclaimed",second)
        self.assertIsNone(claim(102))
        self.assertEqual(status(),"failed")
        data["excelOnly"]=True
        for args in ({},{"book":"book.xlsm","digest":"f"*64}):
            enqueue(db,dict(action="restSheet",month="115-12",**args),1,"sheet")
            with patch("ambulance_bot.overtime_worker_dispatch.monotonic",side_effect=[0,6]):
                self.assertIsNone(claim(2))
            self.assertEqual(status(),"queued")
            first=claim(10)
            self.assertIsNone(claim(55,"busy"))
            second=claim(56)
            self.assertNotEqual(first["lease"],second["lease"])
            self.assertNotIn("_reclaimed",second)
            self.assertIsNone(claim(102))
            self.assertEqual(status(),"failed")
        for extra in (dict(syncStats=True),dict(teamDays=[["1","甲",[1]]]),dict(scheduled=True)):
            start(**extra)
            data["teamRefresh"]=True
            self.assertTrue(claim(10))
            self.assertIsNone(claim(60))
        start()
        self.assertTrue(claim(10))
        db.execute("UPDATE query_progress SET code='fetch'")
        self.assertIsNone(claim(60))
        self.assertEqual(status(),"running")

    def test_rest_inspection_is_scoped_to_one_completed_snapshot(self):
        from ambulance_bot.overtime_worker_dispatch import claim_worker_job
        version = "2026.12.20.0045"
        db = self.db
        person = dict.fromkeys("plan stats approvals moves warnings workdays rest_total pending summary gaps capacity notes".split(), [])
        person.update(name="甲",role="隊員",number="28",personId="a"*32,top=["休2"]*28,
                      lower=[""]*28,reports=[""]*3,details={})
        db.execute("INSERT INTO months VALUES('115-02','old','done','',1,'{}','',7,'')")
        folder = Path(self.folder)/"overtime"/"maintenance"
        folder.mkdir(parents=True,exist_ok=True)
        marker = folder/"readback.once"
        def claim(*, state="done", people=None, worker=version, channel="independent", **changes):
            result = dict(month="115-02",people=people or [person],queried="test",rule={})
            db.execute("UPDATE months SET state=?,result=?", (state,json.dumps(result)))
            db.execute("INSERT OR REPLACE INTO query_worker VALUES(1,42,?,'waiting',10,'')",(worker,))
            request = dict(action="restInspect",source="old",version=worker,expires=120,number="28",days=[20,22])
            request.update(changes)
            marker.write_text(json.dumps(request),encoding="utf8")
            data = dict(channel=channel,pid=42,version=worker,personDuty=True,books=True)
            before = dict(db.execute("SELECT * FROM months").fetchone())
            task = claim_worker_job(db,data,10,None,book_root=folder,storage=lambda:Path(self.folder),
                                    rest_edges=None,response=dict)["task"]
            if task is None:
                self.assertEqual(dict(db.execute("SELECT * FROM months").fetchone()),before)
                self.assertTrue(marker.exists())
            return task
        for changes in (dict(channel="query"),dict(worker="2026.12.20.0044"),dict(worker="z"),dict(state="failed"),
                        dict(version="wrong"),dict(source="stale"),dict(expires=10),dict(number=28),
                        dict(number="29"),dict(extra="x"),dict(people=[dict(person,personId="")]),
                        dict(people=[dict(person,role="分隊長")]),
                        dict(people=[person,dict(person,name="乙",personId="b"*32)])):
            self.assertIsNone(claim(**changes),changes)
        for days in ([],[0],[29],[1,1],[1,2,3],[True],["1"],[2.5],["20",22]):
            self.assertIsNone(claim(days=days),days)
        task = claim()
        self.assertIsNotNone(task)
        self.assertFalse(marker.exists())
        row = db.execute("SELECT * FROM months").fetchone()
        self.assertEqual(json.loads(row["command"]),dict(action="restInspect",month="115-02",index=0,days=[20,22]))
        self.assertEqual(row["state"],"running")

        from ambulance_bot.overtime_worker_results import finish_month_job
        from werkzeug.exceptions import BadRequest, Conflict
        def finish(result):
            return finish_month_job(db,row,dict(action="done",result=result),20,row["job"],response=dict)
        entry = dict(day=20,code="midnight24",fields=[20,20,22,20,24,2])
        other = dict(day=22,code="match")
        expected = [entry,other]
        for result in (None,task["previous"],dict(inspection=expected,statsSync={}),
                       dict(inspection=[other,entry]),dict(inspection=[entry]),dict(inspection=[entry,other,other])):
            with self.assertRaises(BadRequest):
                finish(result)
        for change in (dict(day=20.0),dict(code="private"),dict(code=[]),dict(reason="private"),
                       dict(fields=None),dict(fields=["text"]*6),dict(fields=[1]*5),dict(fields=[True]*6),
                       dict(fields=[-2]*6),dict(fields=[32]*6)):
            with self.assertRaises(BadRequest):
                finish(dict(inspection=[dict(entry,**change),other]))
        self.assertEqual(dict(db.execute("SELECT * FROM months").fetchone()),dict(row))
        finish(dict(inspection=expected))
        after = db.execute("SELECT * FROM months").fetchone()
        self.assertEqual((after["state"],after["lease"],after["updated"]),("done","",20))
        self.assertEqual((after["result"],after["stamp"]),(row["result"],7))
        for text in ("唯讀診斷","28","20","midnight24","22","match"):
            self.assertIn(text,after["info"])
        self.assertNotIn("甲",after["info"])
        self.assertIn("[20,20,22,20,24,2]",after["info"])
        with self.assertRaises(Conflict):
            finish(dict(inspection=expected))
        self.assertEqual(dict(db.execute("SELECT * FROM months").fetchone()),dict(after))
        self.assertFalse(any("rest_corrections" in sql.lower() for sql in self.statements))

    def test_notice_status_skips_image_and_chunks_preserve_bytes_and_lease(self):
        import sqlite3
        from werkzeug.exceptions import BadRequest, Conflict
        from ambulance_bot import overtime_notices as notices

        raw = bytes(range(256)) * 4096 + b"end"
        with self.transaction() as db:
            db.execute("INSERT INTO notice_images VALUES(?,?,?,?,?,?,?,0,?,'{}')",
                       ("sample", "115-12", b"owner", 1000, "image/png", raw, "running", "held"))
            reads = []
            def inspect_column(op, table, field, *args):
                if op == sqlite3.SQLITE_READ and table == "notice_images":
                    reads.append(field)
                return sqlite3.SQLITE_OK
            db.set_authorizer(inspect_column)
            args = dict(action="noticeStatus", month="115-12", token="sample")
            self.assertEqual(notices.manual_notice_api(db, {}, args, b"owner", 1000),
                             dict(state="running", fields={}))
            self.assertNotIn("raw", reads)
            with self.assertRaises(Conflict):
                notices.manual_notice_api(db, {}, args, b"other", 1000)
            db.set_authorizer(None)
            fallback = mock.Mock(spec=["execute"], execute=db.execute)
            for source in (db, fallback):
                for offset in [0, 1, 524288, 1048576, len(raw)-1]:
                    size, part = notices.read_ocr_chunk(source, "sample", "held", offset, 1180)
                    self.assertEqual((size, part), (len(raw), raw[offset:offset + 524288]))
                for bad in [-1, True, len(raw), 2**80, "0"]:
                    with self.assertRaises(BadRequest):
                        notices.read_ocr_chunk(source, "sample", "held", bad, 1000)
                for lease, now in [("wrong", 1000), ("held", 1181)]:
                    with self.assertRaises(Conflict):
                        notices.read_ocr_chunk(source, "sample", lease, 0, now)
            db.execute("UPDATE notice_images SET saved=1")
            with self.assertRaises(Conflict):
                notices.read_ocr_chunk(db, "sample", "held", 0, 1000)

    def test_notice_indexes_upgrade_existing_database_without_editing_attachments(self):
        import sqlite3
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE notice_images(token TEXT PRIMARY KEY,month TEXT,owner BLOB,"
                       "created INTEGER,mime TEXT,raw BLOB,state TEXT,saved INTEGER,lease TEXT,fields TEXT)")
            db.executemany("INSERT INTO notice_images(token,created,state,saved,raw) VALUES(?,?,?,?,?)",
                           [(str(i), i, "saved", 1, b"original") for i in range(100)] +
                           [("late", 104, "queued", 0, b"b"), ("early", 103, "queued", 0, b"a")])
            db.commit()
            before = db.execute("SELECT rowid,* FROM notice_images ORDER BY rowid").fetchall()
            self.web._ensure_schema(db)
            self.assertEqual(db.execute("SELECT rowid,* FROM notice_images ORDER BY rowid").fetchall(), before)
            for sql, index, expected in [
                ("SELECT token FROM notice_images WHERE state='queued' AND created>=? ORDER BY created LIMIT 1",
                 "ot_notice_queue", "early"),
                ("SELECT count(*) FROM notice_images WHERE saved=0 AND created>?", "ot_notice_unsaved", 2),
            ]:
                plan = " ".join(row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + sql, (101,)))
                self.assertIn(index, plan)
                self.assertEqual(db.execute(sql, (101,)).fetchone()[0], expected)
            version = db.execute("PRAGMA schema_version").fetchone()
            self.web._ensure_schema(db)
            self.assertEqual(version, db.execute("PRAGMA schema_version").fetchone())
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_overtime_schema_warm_read_and_overdue_jobs(self):
        with self.transaction(read_at=2000) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM months").fetchone()[0], 0)
        self.assertNotIn("BEGIN IMMEDIATE", self.statements)
        self.assertFalse(any(s.startswith("CREATE TABLE") for s in self.statements))
        with self.transaction() as db:
            db.execute("INSERT INTO months(month,state,updated,lease) VALUES('115-12','running',700,'busy')")
        self.statements.clear()
        with self.transaction(read_at=2000) as db:
            row = db.execute("SELECT state,lease FROM months").fetchone()
            self.assertEqual(tuple(row), ("failed", ""))
        self.assertIn("BEGIN IMMEDIATE", self.statements)

    def test_overtime_schema_handles_a_different_partial_database(self):
        import sqlite3

        with contextlib.closing(sqlite3.connect(":memory:")) as other:
            other.execute("CREATE TABLE local_note (title TEXT)")
            self.web._ensure_schema(other)
            self.assertEqual(other.execute(self.web._SCHEMA_CHECK).fetchone()[0], 38)
            self.assertEqual(other.execute("SELECT COUNT(*) FROM training_periods").fetchone()[0],0)
            self.assertEqual(other.execute("SELECT COUNT(*) FROM local_note").fetchone()[0], 0)

    def test_overtime_batch_travel_preserves_individual_reviews(self):
        people = [dict(name="甲", personId=str(i), top=["休14","公4"], lower=["公14","公"],
                       details={}, public_leave={}, notices={"1":[]}) for i in range(30)]
        with mock.patch("ambulance_bot.overtime_attendance.travel_status", return_value="manual"):
            self.web.travel_review(self.db, "115-12", {"people":people}, {"index":7,"day":1,"confirm":True})
            self.statements.clear()
            self.web.travel_review(self.db, "115-12", {"people":people})
            self.assertEqual(sum("FROM travel_review" in stmt for stmt in self.statements), 1)
            self.assertEqual([p["personId"] for p in people if p["travel"]["1"] == "confirmed"], ["7"])
            people[7]["top"][0] = "休2"
            self.web.travel_review(self.db, "115-12", {"people":people})
            self.assertEqual(people[7]["travel"]["1"], "manual")

    def test_overtime_progress_reuses_only_unchanged_inputs(self):
        person = dict.fromkeys("plan stats approvals moves warnings workdays rest_total pending summary gaps capacity notes".split(), [])
        person.update(name="甲", role="隊員", number="2", personId="a"*32, top=["○"]*31,
                      lower=[""]*31, reports=[""]*3, details={})
        result = dict(month="115-12", people=[person], queried="test", rule={})
        row = dict(month="115-12", state="running", job="task", stamp=2, updated=3, info="", result=json.dumps(result))

        def poll(tag="", now=1797480000):
            return self.read_month(self.db, "115-12", row, now, known=tag).get_json()

        with mock.patch.object(self.web, "_enrich_month_result", wraps=self.web._enrich_month_result) as build:
            first = poll()
            tag = first["reportTag"]
            self.db.execute("INSERT INTO query_progress VALUES ('115-12','task',1,2,'reading',3,10,'2')")
            self.assertEqual(poll(tag)["progress"]["count"], 3)
            self.assertTrue(poll(tag)["progressOnly"])
            self.assertEqual(build.call_count, 1)
            self.db.execute("INSERT INTO hour_limits VALUES ('115', '{\"publicMin\":9}')")
            changed = poll(tag)
            self.assertEqual(changed["limits"]["publicMin"], 9)
            tag = changed["reportTag"]
            for query in (
                "INSERT INTO travel_review VALUES('115-12','2','甲',1,'sample')",
                "INSERT INTO public_reasons VALUES('115-11','甲','2',1,'note')",
                "INSERT INTO rest_reasons VALUES('115-12','甲','2',1,'note')",
                "INSERT INTO months(month,result) VALUES('116-01','{}')",
                "INSERT INTO rest_corrections(month,person,name,day,job,mode,confirmed,original,target) "
                "VALUES('115-12','else','乙',1,'a','x',1,'{}','{}')",
            ):
                count = build.call_count
                self.db.execute(query)
                tag = poll(tag)["reportTag"]
                self.assertEqual(build.call_count, count+1)
            for name in ("signed_hours.json", "office_calendar.json"):
                count = build.call_count
                (Path(self.folder)/"overtime"/name).write_text("{}", encoding="utf-8")
                tag = poll(tag)["reportTag"]
                self.assertEqual(build.call_count, count+1)
            count = build.call_count
            poll(tag, now=1801000000)
            self.assertEqual(build.call_count, count+1)
            row["state"] = "done"
            self.assertIn("result", poll(tag))

    def test_overtime_only_reports_progress_for_unchanged_active_month(self):
        row = dict(month="115-12", state="running", job="task", stamp=2, updated=3, info="同一次查詢", result="")
        def read(tag=None):
            return self.read_month(self.db, "115-12", row, 5, known=tag).get_json()
        self.assertNotIn("reportTag", read())
        first = read("")
        self.assertIn("result", first)
        small = read(first["reportTag"])
        self.assertTrue(small["progressOnly"])
        self.assertNotIn("result", small)
        row["info"] = "進度以外的內容已變更"
        self.assertIn("result", read(first["reportTag"]))
        row["info"] = "invalid-escape-\ud800"
        self.assertIn("result", read(first["reportTag"]))
        row["job"] = "new-job"
        self.assertIn("result", read(first["reportTag"]))
        row["state"] = "failed"
        self.assertIn("result", read(first["reportTag"]))


class OvertimeRuleTests(unittest.TestCase):
    def test_notice_leave_crosses_fire_day(self):
        from ambulance_bot.overtime_web import manual_notice_state
        p=dict(public_leave={"16":["翌日 07-翌日 08"],"17":["08-18"]},top=["○"]*16+["連公"])
        proof=dict(leave="07-18",hours=["09-12","13-18"])
        self.assertEqual(manual_notice_state(p,17,proof),"符合")
        p["public_leave"].pop("16")
        self.assertNotEqual(manual_notice_state(p,17,proof),"符合")
        p["public_leave"]["16"]=["翌日 06-翌日 08"]
        self.assertEqual(manual_notice_state(p,17,proof),"差勤時段不符")

    def test_overtime_month_bad_evidence_keeps_identity_history_and_office_review(self):
        from unittest.mock import Mock, patch
        from ambulance_bot import overtime_web as web
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)
            (folder/"signed_hours.json").write_text("malformed",encoding="utf8")
            result={"people":[dict(name="甲",personId=key) for key in ("a","b")]}
            logger=Mock()
            with patch.object(web,"fire_month",return_value="115-12"), patch.object(web,"settle_rest") as settle, \
                    patch.object(web,"correction_histories",return_value={("甲","b"):{"16":[1]}}), \
                    patch.object(web,"identity_warnings",return_value=["review"]), patch.object(web,"travel_review"), \
                    patch.object(web,"hour_limits",return_value={}), patch.object(web,"attach_manual_notices"), \
                    patch.object(web,"project_stops",side_effect=lambda db,m,people,limits:people), \
                    patch.object(web,"attach_office",return_value={"ok":1}):
                for month in ("115-11","115-12"):
                    self.assertEqual(web._enrich_month_result(None,month,0,result,folder,logger),{"ok":1})
                self.assertEqual(logger.warning.call_count,2)
                self.assertEqual(settle.call_count,2)
                self.assertNotIn("corrections",result["people"][0])
                self.assertEqual(result["people"][1]["corrections"],{"16":[1]})
                self.assertEqual(result["people"][0]["warnings"],["review"])

    def test_overtime_plan_cache(self):
        from unittest.mock import patch
        from ambulance_bot import overtime_web as web
        read = web.make_plan_reader()
        with patch.object(web,"book_roster",side_effect=lambda *a,**k: [(3,"甲",{16:[30,31]})]) as parse:
            read(b"a","115-12")[0][2][16].clear()
            self.assertEqual(read(b"a","115-12")[0][2][16],[30,31])
            self.assertEqual(parse.call_count,1)
            read(b"b","115-12")
            read(b"b","116-12")
            read(b"a","115-12")
            self.assertEqual(parse.call_count,4)
            parse.side_effect=ValueError
            for _ in range(2):
                with self.assertRaises(ValueError):
                    read(b"invalid","115-12")
            self.assertEqual(parse.call_count,6)

    def test_confirmed_cross_month_travel_requires_leave_overlap(self):
        from ambulance_bot.overtime_attendance import adjacent_travel
        ref=dict(source="a",state="符合",hours=["09-12","13-17"],leave="07-18")
        p=dict(top=["休2"],lower=["公1"],details={"1":[["休息","06–08","2",""]]},
               public_leave={"1":["翌日 07-翌日 08"]})
        adjacent_travel(p,None,None)
        self.assertNotIn("travel",p)
        adjacent_travel(p,None,dict(notices={"1":[ref]}))
        self.assertEqual(p["travel"],{"1":"auto"})
        r=dict(top=["○"],lower=["公2"],details={},public_leave={"1":["08-10"]})
        adjacent_travel(r,dict(top=["公"],notices={"1":[dict(ref,excerpt="返程公假次日8時至10時")]}),None)
        self.assertEqual(r["travel"],{"1":"auto"})

    def test_travel_with_separate_rest(self):
        from ambulance_bot.overtime_web import travel_duty_matches
        ordinary=["休息","08–10","2",""]
        travel=["休息","07–08","1",""]
        self.assertTrue(travel_duty_matches("休2休1",[ordinary,travel],7,1))
        covered=[["休息","06–08","2",""]]
        self.assertTrue(travel_duty_matches("休2",covered,7,1))
        self.assertFalse(travel_duty_matches("休2",covered,5,3))
        self.assertFalse(travel_duty_matches("休2",[["休息","05–07","2",""]],6,2))
        self.assertTrue(travel_duty_matches("休1休2",[travel,ordinary],7,1))
        self.assertFalse(travel_duty_matches("休2休1",[ordinary,["休息","06–07","1",""]],7,1))
        self.assertFalse(travel_duty_matches("休2休1",[["休息","06–08","2",""],travel],7,1))
        self.assertFalse(travel_duty_matches("休2休1",[travel],7,1))
        self.assertFalse(travel_duty_matches("○休1",[travel],7,1))

    def test_manual_notice_split_travel(self):
        import sqlite3,json
        from contextlib import closing
        from ambulance_bot.overtime_web import attach_manual_notices
        p=dict(name="甲",personId="a"*32,number="3",top=["○","公3休1公3"],lower=["公1","公10"],
               public_leave={"1":["翌日 07-翌日 08"],"2":["08-18"]},
               details={"2":[["公假","09-12","3",""],["公假","13-16","3",""]]})
        result=dict(month="115-12",people=[p])
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory=sqlite3.Row
            db.execute("CREATE TABLE notice_links(month,day,person,name,token,info)")
            db.execute("INSERT INTO notice_links VALUES('115-12',2,?,'甲','demo',?)",
                       (p["personId"],json.dumps(dict(title="共識營",leave="07-18",hours=["09-12","13-16"]))))
            attach_manual_notices(db,result)
            self.assertEqual(p["notices"]["1"][0]["hours"],[])
            self.assertEqual(p["notices"]["1"][0]["linkedDay"],2)
            self.assertEqual(p["travel"]["1"],"auto")
            self.assertEqual(p["notices"]["2"][0]["state"],"符合")
            p["notices"]={}
            p["public_leave"]["1"]=["翌日 06-翌日 08"]
            attach_manual_notices(db,result)
            self.assertNotIn("1",p["notices"])
            self.assertEqual(p["notices"]["2"][0]["state"],"差勤時段不符")

            p.update(public_leave={},notices={},travel={},top=["休2休1","休1公3休1公3休2"])
            p["details"]["1"]=[["休息","08–10","2",""],["休息","07–08","1",""]]
            attach_manual_notices(db,result)
            self.assertEqual(p["notices"]["2"][0]["state"],"差勤待核")
            self.assertEqual(p["notices"]["1"][0]["state"],"差勤待核")
            self.assertEqual(p["notices"]["1"][0]["linkedDay"],2)
            self.assertFalse(p["public_leave"])
            p.update(notices={},travel={},public_leave={"1":["翌日 07-08"]},top=["休2",p["top"][1]])
            p["details"]["1"]=[["休息","06–08","2",""]]
            attach_manual_notices(db,result)
            self.assertEqual(p["travel"]["1"],"auto")
            self.assertEqual(p["notices"]["2"][0]["state"],"差勤待核")
            p.update(notices={},travel={},public_leave={"1":["翌日 07-翌日 08"],"2":["08-18"]})
            attach_manual_notices(db,result)
            self.assertEqual([p["notices"][k][0]["state"] for k in ("1","2")],["符合","符合"])
            p.update(notices={},travel={},public_leave={"1":["翌日 06-翌日 08"]})
            attach_manual_notices(db,result)
            self.assertNotIn("1",p["notices"])
            self.assertNotEqual(p["notices"]["2"][0]["state"],"差勤待核")
            p.update(notices={},public_leave={})
            p["details"]["2"][0][1]="08-11"
            attach_manual_notices(db,result)
            self.assertEqual(p["notices"]["2"][0]["state"],"工時不符")
            self.assertNotIn("1",p["notices"])

            # The previous fire day's trip is confirmed even if the next day's
            # public leave has not been read back alongside a subsequent comp leave.
            db.execute("UPDATE notice_links SET day=17")
            top="休1公3休1公3休2補2休12"
            detail=[["休息","08–09","1",""],["公假","09–12","3",""],["休息","12–13","1",""],
                    ["公假","13–16","3",""],["休息","16–18","2",""],["補休","18–20","2",""],
                    ["休息","20–08","12",""]]
            def mixed(upper=top,lower="公10\n補2",entries=detail,prior=None,hourly=None):
                p.update(top=[""]*15+["休2",upper],lower=[""]*15+["公1",lower],
                         details={"16":[["休息","06–08","2",""]],"17":entries},
                         public_leave={"16":["翌日 07-08"]},hourly_leave=hourly or {},
                         notices={"16":[prior or {"state":"查無通報"}],"17":[{"state":"查無通報"}]},travel={})
                attach_manual_notices(db,result)
                return p["notices"]["17"][0]["state"]
            self.assertEqual(mixed(),"差勤待核")
            self.assertEqual(p["travel"],{"16":"auto"})
            self.assertEqual(p["notices"]["16"][0]["linkedDay"],17)
            self.assertEqual(p["notices"]["16"][0]["hours"],[])
            self.assertEqual(p["public_leave"],{"16":["翌日 07-08"]})
            midnight = dict(upper=top.replace("補2休12","補6休8"),lower="公10\n補6",
                            entries=detail[:5]+[["補休","18–00","6",""],["休息","00–08","8",""]])
            self.assertEqual(mixed(**midnight,hourly={"17":["18-翌日 00"]}),"差勤待核")
            self.assertEqual(p["travel"],{"16":"auto"})
            self.assertNotEqual(mixed(**midnight,hourly={"17":["18-翌日 01"]}),"差勤待核")
            self.assertNotIn("16",p["travel"])
            for change in (dict(lower="公9\n補2"),dict(lower="公10\n補3"),dict(lower="公10\n補2\n公1"),
                           dict(upper=top.replace("補2","補1")),dict(entries=detail[:5]+detail[6:]),
                           dict(entries=detail[:5]+[["補休","17–19","2",""]]+detail[6:]),
                           dict(entries=detail[:5]+[["補休","18–20","1",""]]+detail[6:]),
                           dict(hourly={"17":["17-19"]})):
                with self.subTest(change=change):
                    self.assertNotEqual(mixed(**change),"差勤待核")
                    self.assertNotIn("16",p["travel"])
            mixed(prior={"state":"通報衝突","hours":["09-12"]})
            self.assertNotIn("16",p["travel"])

    def test_last_duty_rest_matches_excel_without_pending_correction(self):
        from ambulance_bot.overtime_corrections import correction_items
        person=dict(name="甲",number="26",role="隊員",top=["○"]*29+["休2","○"],lower=[""]*31,
                    workdays=1,rest_total=2,details={"30":[["休息","20–22","2",""]]},moves=[],
                    rest_changes=[[30,[20],"missed","救護出勤","2026-12-30",""]],
                    rest_sheet=[[30,1,"救護出勤",0]],warnings=[])
        def blocked(extra=None):
            denied=[]
            items=correction_items([person],[(26,"甲",{30:[20,21],**(extra or {})})],"rest",115,blocked=denied)
            return [s for s in denied if "30 日" in s]+[v["day"] for v in items.values() if v["day"]==30]
        self.assertEqual(blocked(),[])
        self.assertTrue(blocked({31:[14,15]}))
        person["top"][30]="○\n停2"
        person["lower"][30]="停2"
        person["details"]["31"]=[["輪休","08–20","8",""],["停休","08–10","2","救護出勤"]]
        self.assertEqual(blocked(),[])
        self.assertTrue(blocked({31:[14,15]}))
        person["lower"][30]="停1"
        self.assertTrue(blocked())
        person["top"][30]="⊙\n停1\n停2"
        person["lower"][30]="停1\n停2"
        self.assertTrue(blocked())
        person["details"]["31"]=[["月輪休","08–20","8",""],["停休","08–09","1","救護出勤"],["停休","14–16","2","火警出勤"]]
        self.assertEqual(blocked(),[])
        person["details"]["31"].append(["休息","18–19","1",""])
        self.assertTrue(blocked())
        person["lower"][30]=""
        person["details"].pop("31")
        person["top"][30]="休2"
        self.assertTrue(blocked())
        person["top"][30]="○"
        person["details"]["30"][0][1]="19–21"
        self.assertTrue(blocked())

    def test_paired_rest_preview(self):
        from ambulance_bot.overtime_corrections import correction_items
        missed=[22,[10],"missed","救護","2026-12-22","2026-12-28"]
        paid=[28,[18],"paid",*missed[3:]]
        p=dict(name="甲",number="23",role="隊員",top=["○"]*31,lower=[""]*31,workdays=2,rest_total=4,
               details={"22":[["休息","10–12","2"]],"28":[["休息","16–18","2"]]},
               moves=[],rest_changes=[missed,paid],rest_sheet=[[22,1,"救護",28]],warnings=[])
        p["top"][21]=p["top"][27]="休2"
        def preview():
            return list(correction_items([p],[(23,"甲",{22:[10,11],28:[16,17,18]})],"rest",115).values())
        self.assertEqual([(v["day"],v["hours"],v["partner"]) for v in preview()],[(22,[11],28),(28,[16,17,18],22)])
        p["details"]["28"][0][1]="15–17"
        self.assertFalse(preview())

    def test_mixed_repayment_and_new_missed_hour(self):
        from ambulance_bot.overtime_corrections import correction_items
        pair=["勤務","2026-12-22","2026-12-28"]
        p=dict(name="甲",number="23",role="隊員",top=["○"]*31,lower=[""]*31,workdays=2,rest_total=4,
               details={"22":[["休息","11–12","1"]],"28":[["休息","16–19","3"]]},
               moves=[],rest_changes=[[22,[10],"missed",*pair],[28,[18],"paid",*pair],
               [28,[16],"missed","救護",pair[2],""]],rest_sheet=[[22,1,"勤務",28],[28,1,"救護",0]],warnings=[])
        p["top"][21],p["top"][27]="休1","休3"
        blocked=[]
        plan={22:[10,11],28:[16,17,18]}
        def preview():
            blocked.clear()
            return list(correction_items([p],[(23,"甲",plan)],"rest",115,open_month=True,blocked=blocked).values())
        self.assertFalse(preview())
        self.assertFalse(blocked)
        p["rest_changes"][-1][1]=[18]
        self.assertFalse(preview())
        self.assertTrue(blocked)
        p["rest_changes"][-1][1]=[16]
        p["rest_changes"][-1][5]="2026-12-30"
        p["rest_sheet"][-1][-1]=30
        p["rest_changes"].append([30,[12],"paid","救護",pair[2],"2026-12-30"])
        p["top"][29]="休3"
        p["details"]["30"]=[["休息","10–13","3"]]
        p.update(workdays=3,rest_total=7)
        plan[30]=[10,11,12]
        self.assertEqual([(v["day"],v["hours"]) for v in preview()],[(28,[17,18])])

        plan[28]=[17,18]
        edits=preview()
        self.assertEqual([(v["day"],v["original"],v["hours"]) for v in edits],[(28,[17,18],[17,18])])
        self.assertEqual(edits[0]["linkedChanges"],p["rest_changes"])
        self.assertEqual(edits[0]["linkedHours"],[[22,[11]],[30,[10,11,12]]])
        p["details"]["28"]=[["休息","17–19","2"]]
        p["top"][27]="休2"
        p["rest_total"]=6
        self.assertFalse(preview())
        self.assertFalse(blocked)
        p["details"]["30"]=[["休息","10–12","2"]]
        p["top"][29]="休2"
        p["rest_total"]=5
        self.assertEqual([v["day"] for v in preview()],[30])
        p["rest_changes"][-2][1]=[18]
        self.assertFalse(preview())

    def test_rest_preview_settled_and_name(self):
        from ambulance_bot.overtime_corrections import correction_items
        missed=[1,[30,31],"missed","火警","2026-12-02","2026-12-09"]
        paid=[9,[26,27],"paid","火警",*missed[4:]]
        p=dict(name="甲",number="4",role="小隊長",personId="a"*32,top=["○"]*31,lower=[""]*31,
               details={"1":[["休息","06–06","0"]],"9":[["休息","00–04","4"]],"23":[["休息","08–10","2"]]},
               moves=[],rest_changes=[missed,paid],rest_sheet=[[1,2,"火警",9]],warnings=[])
        p["top"][0],p["top"][8],p["top"][22]="休0","休4","休2"
        plan={1:[30,31],9:[24,25,26,27],23:[11,12,13,14]}
        def review(person,slots,mode="rest"):
            reasons=[]
            items=correction_items([person],[(int(person["number"]),person["name"],slots)],mode,115,blocked=reasons)
            return list(items.values()),reasons
        items,reasons=review(p,plan)
        self.assertEqual([i["day"] for i in items],[23])
        self.assertEqual(items[0]["settled"][0]["paid"],paid)
        for changed in (dict(rest_changes=[missed]),dict(rest_sheet=[]),dict(lower=["補"]*31),
                        dict(details={**p["details"],"9":[["休息","01–05","4"]]})):
            items,reasons=review(dict(p,**changed),plan)
            self.assertFalse(items)
            self.assertTrue(reasons)
        member=dict(p,number="20",role="隊員",personId="",top=["○"]*24+["休2","休2"]+["○"]*5,
                    rest_changes=[],rest_sheet=[],details={d:[["休息","08–10","2"]] for d in ("25","26")},
                    historyCodes={str(d):"" for d in range(1,32)})
        slots={25:[8,9,10,11],26:[30,31]}
        items,reasons=review(member,slots)
        self.assertEqual([i["day"] for i in items],[25,26])
        self.assertTrue(all(i["byName"] and not i.get("personId") for i in items))
        self.assertFalse(review(member,slots,"rotation")[0])
        self.assertFalse(review(dict(member,historyCodes={}),slots)[0])
        self.assertTrue(review(dict(member,historyCodes={}),slots)[1])
        duplicate=correction_items([member,dict(member,number="21")],[(20,"甲",slots)],"rest",115)
        self.assertFalse(duplicate)
        public=dict(member,number="22",top=["公4休1公4休2公13"]+["○"]*30,details={})
        items,reasons=review(public,{1:"公假"})
        self.assertFalse(items)
        self.assertIn("公假","".join(reasons))

    def test_one_hour_missed_rest(self):
        from ambulance_bot.overtime_web import missed_rest
        p=dict(top=["休1","休10","休1","休1","休1"],details={
            "1":[["休息","23–00","1",""]],"3":[["休息","08–09","1",""],["休息","14–15","1",""]],
            "4":[["休息","08–10","1",""]]})
        self.assertEqual([missed_rest(p,d) for d in range(1,6)],[True,False,False,False,True])

    def test_excel_leave_overrides_only_the_matching_roster_day(self):
        import openpyxl
        from ambulance_bot.overtime_web import rest_plans, correction_items
        book=openpyxl.Workbook()
        sheet=book.active
        sheet.title="1號"
        sheet["G5"]="休息"
        sheet["B10"]="08-09"
        sheet["G10"]="6.17"
        sheet["AP13"],sheet["AQ13"],sheet["AR13"]=6,"甲","公假"
        sheet["AP24"],sheet["AQ24"],sheet["AR24"]=17,"乙","上班"
        plans=rest_plans(book,[(6,"甲","隊員"),(17,"乙","隊員")],1)
        self.assertEqual(plans,[(6,"甲",{1:"公假"}),(17,"乙",{1:[8]})])
        person=dict(number="6",name="甲",role="隊員",moves=[],top=["休2"],lower=[""],
                    details={"1":[["休息","08–10","2",""]]})
        self.assertEqual(correction_items([person],plans,"rest",115),{})

    def test_overtime_neighbor_excel_dates(self):
        from ambulance_bot import overtime_web as web
        from unittest.mock import patch
        with patch.object(web,"book_list",return_value=("book",{"book":0},None)), \
                patch.object(web,"book_bytes",return_value=b"test"), \
                patch.object(web,"book_roster",return_value=[(1,"甲",{30:[30,31],1:[28,29],5:[13,14,15]})]):
            edges=web.rest_edges(None,"115-12")
            self.assertEqual(edges["2026-11-30"]["甲"],[30,31])
            self.assertEqual(edges["2027-01-01"]["甲"],[28,29])
            self.assertEqual(edges["2027-01-05"]["甲"],[13,14,15])

    def test_overtime_reduce_four(self):
        from ambulance_bot import overtime_web as web
        p=dict(name="甲",number="8",role="隊員",moves=[],top=["休4","休4","休2"],
               lower=["","",""],workdays=3,rest_total=10,
               details={"1":[["休息","04–08","4",""]],"2":[["休息","08–12","4",""]]})
        def candidates():
            return list(web.correction_items([p],[(8,"甲",{1:[30,31],2:[30,31]})],"rest",115).values())
        items=candidates()
        self.assertEqual([i["day"] for i in items],[1,2])
        self.assertEqual(web.over_budget(items),8)
        stamp=datetime(2026,12,31,23,59,tzinfo=timezone(timedelta(hours=8))).timestamp()
        self.assertIsNone(web.over_budget(items,"115-12",stamp))
        self.assertIsNone(web.over_budget(items,"115-12",stamp+8*3600))
        self.assertEqual(web.over_budget(items,"115-12",stamp+8*3600+60),8)
        self.assertIsNone(web.over_budget(items[:1]))
        p["moves"]=[[1,2,2,"勤務"]]
        self.assertEqual(candidates(),[])
        p.update(moves=[],rest_sheet=[[1,2,"勤務",2]])
        self.assertEqual(candidates(),[])
        p.update(rest_sheet=[],workdays=4)
        self.assertEqual(candidates(),[])
        self.assertEqual(web.correction_items([p],[(8,"甲",{1:[30,31]})],"rest",115,open_month=True),{})
        current=dict(p,workdays=3,top=["休4","休2","休2"],rest_total=8)
        self.assertTrue(web.correction_items([current],[(8,"甲",{1:[30,31]})],"rest",115,open_month=True))
        self.assertFalse(web.correction_items([current],[(8,"甲",{1:[30,31]})],"rest",115))
        p.update(workdays=3,lower=["公2","補8",""])
        self.assertEqual(candidates(),[])

    def test_schedule_preview(self):
        from ambulance_bot.overtime_corrections import correction_items
        warning = "Excel輪休基準表與勤務系統整日假別不同：26、27 日（班表：上班、輪休）"
        person = dict(name="甲",number="28",personId="a"*32,role="隊員",moves=[],warnings=[warning],
                      top=[""]*25+["○","休2"]+[""]*4,lower=[""]*31,
                      details={"26":[["輪休","08–20","8",""]],"27":[["休息","08–10","2",""]]})
        def preview(plan=None,**changes):
            plans = [(28,"甲",{26:[12,13]} if plan is None else plan)]
            return list(correction_items([dict(person,**changes)],plans,"schedule",115).values())
        items = preview()
        self.assertEqual([(i["day"],i["target"],i["hours"]) for i in items],[(26,"",[12,13]),(27,"○",[])])
        self.assertIn("輪休 → 上班",items[0]["label"])
        self.assertIn("12–14",items[0]["label"])
        self.assertIn("08–10",items[1]["label"])
        self.assertEqual(preview(warnings=[warning.split("（")[0]]),[])
        self.assertEqual(preview(warnings=[warning,warning]),[])
        self.assertEqual(preview(warnings=[warning.replace("Excel輪休基準表","歷史紀錄區")]),[])
        self.assertEqual(len(preview(warnings=[warning,"歷史紀錄區未能核對，仍以 Excel 為準"])),2)
        self.assertEqual(preview(personId=""),[])
        self.assertEqual(preview(moves=[[26,27,2]]),[])
        self.assertEqual(preview({27:[8,9]}),[])
        self.assertEqual(preview(details={"26":[["輪休","08–20","8","註記"]],
                                          "27":[["休息","08–10","2",""],["停休","10–12","2",""]]}),[])
        self.assertEqual([i["day"] for i in preview(rest_changes=[[26,[12],"missed"]])],[27])

    def test_overtime_direct_preview(self):
        from ambulance_bot.overtime_web import correction_items
        person=dict(name="甲",number="2",role="隊員",moves=[[4,5,2]],top=["休2","○休0停2","休0","休2","休2"],
                    lower=["","","","",""],details={str(i):[["休息","08–10","2",""]] for i in [1,4,5]})
        person["details"]["2"]=[["休息","08–08","0",""],["停休","08–10","2",""]]
        plans=[(2,"甲",{1:[12,13],3:[8,9],4:[10,11],5:[10,11]})]
        for mode,day in [("rest",1),("rotation",2)]:
            items=correction_items([person],plans,mode,115)
            self.assertEqual([v["day"] for v in items.values()],[day])

    def test_overtime_sync_receipt(self):
        from ambulance_bot.overtime_web import stats_sync_info
        report=dict(state="submitted",start="1151201",end="1151214")
        self.assertIn("已送出，未見完成訊息",stats_sync_info(report,"115-12"))
        report["state"]="reread"
        self.assertEqual(stats_sync_info(report,"115-12"),"停休同步 1151201～1151214 · 已送出，統計表已重新讀取")
        report["state"]="confirmed"
        self.assertIn("1151201～1151214 · 系統已確認完成",stats_sync_info(report,"115-12"))
        self.assertIn("日期待核對",stats_sync_info(report,"115-11"))
