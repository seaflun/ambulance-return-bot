"""Standalone, outbound-only Synology sender. Python 3.8+, standard library."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

HOME = Path(__file__).resolve().parent
TAIPEI = timezone(timedelta(hours=8))
WINDOW = 14 * 86400000
SITES = {
    "duty_work_log": "勤務紀錄", "vehicle_mileage": "車輛里程", "fuel_record": "加油紀錄",
    "consumables": "耗材", "disinfection": "消毒", "volunteer_assist": "民力",
}
LABELS = {
    **SITES, "worker_error": "救護工作程序", "login": "值班登入", "tool": "值班工具",
    "notice": "通報收取", "action": "值班登打", "desktop_error": "值班台",
}
ISSUES = {"login": "登入異常", "timeout": "等待逾時", "verify": "回查異常",
          "network": "連線異常", "selector": "找不到頁面欄位", "unknown": "原因待查"}
RULES = [
    ("network", r"ERR_(NAME_NOT_RESOLVED|CONNECTION|INTERNET)|network|connection refused|網路|連線失敗"),
    ("selector", r"NoSuchElement|selector|找不到元素|定位元素失敗"),
    ("timeout", r"timeout|timed out|逾時|超時"),
    ("verify", r"回查|核對失敗|verify|verification failed"),
    ("login", r"登入|帳密|login|sign in"),
]


def now_ms():
    return time.time_ns() // 1000000


def epoch(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TAIPEI)
    return int(moment.timestamp() * 1000)


def classify(*values):
    text = " ".join(v[:2048] for v in values if isinstance(v, str))
    return next((k for k, pattern in RULES if re.search(pattern, text, re.I)), "unknown")


def incident(key, at, kind, issue, count=1):
    raw = json.dumps(key, ensure_ascii=False, separators=(",", ":")).encode()
    return dict(id=hashlib.sha256(raw).hexdigest()[:24], area=key[0], kind=kind, issue=issue,
                count=min(count, 999999) if type(count) is int and count > 0 else 1, at=at)


def day_errors(data):
    for row in data["events"]:
        if not isinstance(row, dict) or not row.get("event_id"):
            continue
        record = row.get("record_type")
        if record not in ("error", "login_failed") and not re.search("fail|error|失敗", str(row.get("status")), re.I):
            continue
        try:
            at = epoch(row.get("last_occurred_at") or row.get("occurred_at"))
        except (AttributeError, TypeError, ValueError):
            continue
        kind = {"notice_collection": "notice", "tool_action_finished": "tool",
                "action_result": "action"}.get(record, "desktop_error")
        if record == "login_failed" or row.get("trigger_type") == "login":
            kind = "login"
        snapshot = row.get("snapshot")
        stage = snapshot.get("failure_stage") if isinstance(snapshot, dict) else ""
        issue = "login" if kind == "login" else classify(row.get("status"), row.get("error"), stage)
        yield incident(["desktop", row["event_id"]], at, kind, issue, row.get("repeat_count"))


# Only copy this bounded, numeric part of the diagnostic into the private-channel outbox.
MILEAGE_WARNING = re.compile(r"PPE (?:里程倒退|單趟行駛|後一筆預計行駛|里程未銜接|行駛距離不符，相差) [0-9]{1,12} 公里（紀錄 [0-9]{1,12}）。")


def mileage_warnings(task, site):
    results = site.get("vehicle_results")
    if not isinstance(results, dict) or not results:
        entries = task.get("vehicle_entries")
        if task.get("two_vehicle") or (isinstance(entries, list) and len(entries) > 1):
            return []
        results = {str(task.get("vehicle") or ""): site}
    warnings = []
    for vehicle, result in results.items():
        if not isinstance(result, dict) or result.get("status") != "vehicle_mileage_failed":
            continue
        match = MILEAGE_WARNING.search(str(result.get("detail") or "")[:2048])
        if not match:
            match = MILEAGE_WARNING.search(str(result.get("failure_reason") or "")[:512])
        if match:
            label = vehicle if re.fullmatch(r"新坡[0-9]{1,3}", vehicle) else "請核對車號"
            warnings.append(f"{label}｜{match.group()}")
    return warnings[:12]


def task_errors(data):
    key = data["task"]["task_id"]
    if not key:
        return
    has_failure = False
    for kind in SITES:
        site = data.get("site_statuses", {}).get(kind) or {}
        status = site.get("status") or ""
        if not re.search("failed|error", status, re.I) or re.search("_saved$|waiting_confirmation", status):
            continue
        has_failure = True
        # A later edit elsewhere in the task must not re-date this failure.
        if not site.get("updated_at"):
            continue
        at = epoch(site["updated_at"])
        stage, reason = site.get("failure_stage"), site.get("failure_reason")
        detail = site.get("detail")
        if isinstance(detail, str):
            detail = re.sub(r"登入帳號[：:][^。\n]*(?:。|$)", "", detail[:2048])
        issue = classify(status, stage, reason, detail, site.get("exception_type"))
        warnings = mileage_warnings(data["task"], site) if kind == "vehicle_mileage" else []
        if kind == "vehicle_mileage" and (warnings or site.get("exception_type") == "mileage_sequence"
                                          or "前後正式里程不連續" in str(reason)
                                          or (stage == "核對前後里程" and issue == "unknown")):
            issue = "verify"
        event = incident(["worker", key, kind, status, at], at, kind, issue)
        if warnings:
            event["mileage_warnings"] = warnings
        yield event
    if not has_failure and data.get("overall_status") in ("failed", "worker_failed"):
        ended = (data.get("worker_queue") or {}).get("completed_at")
        at = epoch(ended or data["updated_at"])
        yield incident(["worker", key, ended or "worker_failed"], at, "worker_error", "unknown")


def render(row, test=False, *, allow_embed=True):
    area = "值班台" if row["area"] == "desktop" else "Worker"
    moment = datetime.fromtimestamp(row["at"] / 1000, TAIPEI).strftime("%Y-%m-%d %H:%M:%S")
    content = ("【測試】合成事件，無正式案件\n" if test else "") + (
        f"🔴 **SinpoSmart · {area}｜{LABELS[row['kind']]}**\n"
        f"{moment}（臺北）｜{ISSUES[row['issue']]}｜{row['count']} 次\n通報編號 {row['id'][:12]}")
    button = ("test1:" if test else "nas1:") + "{id}:{area}:{kind}:{issue}:{count}:{at}".format(**row)
    body = {"content": content, "allowed_mentions": {"parse": []}, "nonce": row["id"], "enforce_nonce": True,
            "components": [{"type": 1, "components": [{"type": 2, "style": 1, "custom_id": button,
                                                       "label": "交給 Codex 唯讀分析（需 MSI 在線）"}]}]}
    warnings = row.get("mileage_warnings")
    if row["kind"] == "vehicle_mileage" and isinstance(warnings, list) and warnings:
        description = "\n".join(warnings) + "\n請核對 PPE 車號、時間與儀表里程，確認後只重試該車里程。"
        # The listener replaces content when a button is used. Keep the readings in a separate field.
        if allow_embed:
            body["embeds"] = [{"title": "車輛里程待核對", "description": description, "color": 0xB4382E}]
        else:
            body["content"] += "\n" + description
    return body


def initialize(db, start):
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value INTEGER)")
        db.execute("INSERT OR IGNORE INTO state VALUES ('start', ?)", (start,))
        db.execute("CREATE TABLE IF NOT EXISTS alerts (id TEXT PRIMARY KEY, at INTEGER, body TEXT, message TEXT)")
    return db.execute("SELECT value FROM state WHERE key='start'").fetchone()[0]


def ingest(db, events, start, now):
    since = max(start, now - WINDOW)
    with db:
        db.execute("DELETE FROM alerts WHERE at < ? AND message IS NOT NULL", (since,))
        for event in events:
            if since <= event["at"] <= now + 300000:
                db.execute("INSERT OR IGNORE INTO alerts VALUES (?,?,?,NULL)",
                           (event["id"], event["at"], json.dumps(event)))


def pending(db):
    return db.execute("SELECT count(*) FROM alerts WHERE message IS NULL").fetchone()[0]


def deliver(db, publish):
    for key, body in db.execute("SELECT id, body FROM alerts WHERE message IS NULL ORDER BY at LIMIT 5").fetchall():
        message = publish(json.loads(body))
        if not re.fullmatch(r"[1-9]\d{16,19}", message):
            raise ValueError("unconfirmed")
        with db:
            db.execute("UPDATE alerts SET message=? WHERE id=?", (message, key))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Discord:
    def __init__(self, config):
        self.cfg = config
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        ids = [config[k] for k in ("guild", "channel", "app", "owner")]
        if len(set(ids)) != 4 or not all(re.fullmatch(r"[1-9]\d{16,19}", value) for value in ids):
            raise ValueError("identity")
        self.channel = "/channels/" + config["channel"]

    def api(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = Request("https://discord.com/api/v10" + path, data=data, headers={
            "Authorization": "Bot " + self.cfg["token"], "Content-Type": "application/json",
            "User-Agent": "DiscordBot (https://discord.com/application-directory/" + self.cfg["app"] + ", 1.0.0)",
        })
        with self.opener.open(req, timeout=12) as response:
            return json.load(response)

    def check(self):
        cfg = self.cfg
        user = self.api("/users/@me")
        if user["id"] != cfg["app"] or not user.get("bot") or "sinposmart" not in user["username"].lower():
            raise ValueError("identity")
        channel = self.api(self.channel)
        if channel["type"] != 0 or channel["guild_id"] != cfg["guild"] or channel["id"] != cfg["channel"]:
            raise ValueError("channel")
        if cfg.get("daily") and channel["name"] != "消防日報":
            raise ValueError("daily_channel")
        rules = channel["permission_overwrites"]
        actual = {(rule["id"], rule["type"], int(rule["allow"]), int(rule["deny"])) for rule in rules}
        expected = {(cfg["guild"], 0, 0, 1024), (cfg["app"], 1, 3072, 0), (cfg["owner"], 1, 3072, 0)}
        if len(rules) != 3 or actual != expected:
            raise ValueError("permissions")
        server = "/guilds/" + cfg["guild"]
        member = self.api(server + "/members/" + cfg["app"])
        roles = {r["id"]: r for r in self.api(server + "/roles")}
        if int(roles[cfg["guild"]]["permissions"]) & 8:
            raise ValueError("administrator")
        for key in member["roles"]:
            role = roles[key]
            if role.get("tags", {}).get("bot_id") != cfg["app"] or int(role["permissions"]):
                raise ValueError("role")

        # The verified channel only overrides view/send, and the bot has no extra role grants.
        return bool(int(roles[cfg["guild"]]["permissions"]) & 0x4000)

    def daily_channel(self):
        channels = self.api("/guilds/" + self.cfg["guild"] + "/channels")
        matches = [v["id"] for v in channels if v.get("type") == 0 and v.get("name") == "消防日報"]
        if len(matches) != 1 or matches[0] == self.cfg["channel"] or matches[0] != self.cfg.get("daily_channel", matches[0]):
            raise ValueError("daily_channel")
        return Discord(dict(self.cfg, channel=matches[0], daily=True))

    def publish(self, row, test=False):
        allow_embed = self.check()
        response = self.api(self.channel + "/messages", render(row, test, allow_embed=allow_embed))
        if response["author"]["id"] != self.cfg["app"] or response["channel_id"] != self.cfg["channel"]:
            raise ValueError("delivery")
        return response["id"]


def scan(root, cache):
    counts = {"days": 0, "tasks": 0, "errors": 0}
    events, fresh = [], {}
    if root.resolve() != root:
        raise ValueError("root")
    sources = [("sinposmart", "days", r"\d{4}-\d{2}-\d{2}\.json", day_errors),
               ("tasks", "tasks", r"[\w-][\w.-]{0,127}\.json", task_errors)]
    for subdir, tag, pattern, parse in sources:
        directory = root / subdir
        try:
            if directory.is_symlink():
                raise ValueError("link")
            with os.scandir(directory) as listing:
                for item in listing:
                    if not re.fullmatch(pattern, item.name):
                        continue
                    try:
                        info = item.stat(follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024 * 1024:
                            raise ValueError("source")
                        sig = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                        known = cache.get(item.path)
                        if not known or known[0] != sig:
                            with os.fdopen(os.open(item.path, os.O_RDONLY | os.O_NOFOLLOW), encoding="utf-8-sig") as f:
                                if not os.path.samestat(info, os.fstat(f.fileno())):
                                    raise ValueError("changed")
                                known = (sig, list(parse(json.load(f))))
                        fresh[item.path] = known
                        counts[tag] += 1
                        events.extend(known[1])
                    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
                        counts["errors"] += 1
        except (OSError, ValueError):
            counts["errors"] += 1
    cache.clear()
    cache.update(fresh)
    return events, counts


# 消防日報只使用固定標籤、統計數字與經核對的值勤人員姓名。
def local_time(value):
    try:
        return datetime.fromtimestamp(epoch(value) / 1000, TAIPEI)
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return None


def outcome(value):
    if value == "completed_by_user":
        return "人工"
    if value in ("submitted", "completed", "success", "ok", "resolved") or value.endswith("_saved"):
        return "成功"
    if value == "paused_external":
        return "暫停"
    if re.search("failed|error|失敗", value, re.I):
        return "失敗"
    if value in ("not_applicable", "skipped", "manual"):
        return "略過"
    return "待處理"


def case_notes(item, stations):
    """Keep exceptions attached to the task whose stations reported them."""
    task = item["task"]
    statuses = item.get("site_statuses") or {}
    fuel = task.get("fuel_record")
    fuel_enabled = fuel.get("enabled") if isinstance(fuel, dict) else bool(fuel)
    notes = []
    reported = False
    for site, title in SITES.items():
        if site not in statuses:
            continue
        raw = statuses[site].get("status") or ""
        if raw == "not_started" and ((site == "volunteer_assist" and not task.get(site))
                                     or (site == "fuel_record" and not fuel_enabled)):
            continue
        state = outcome(raw)
        if state == "略過":
            continue
        reported = True
        stations[site].add(state)
        if state != "成功":
            notes.append(title + ("人工完成" if state == "人工" else state))
        elif any(outcome(a.get("status", "")) in ("失敗", "暫停")
                 for a in (item.get("site_attempts") or {}).get(site, [])):
            notes.append(title + "已恢復")
    if not reported:
        notes.append("尚無登打回報")
    folder = [v.get("status", "") for v in item.get("events", [])
              if re.match(r"(ems|disaster)_record_folders?_", v.get("status", ""))]
    if folder and not folder[-1].endswith("_ready"):
        notes.append("案件資料夾" + outcome(folder[-1]))
    elif any(outcome(value) == "失敗" for value in folder[:-1]):
        notes.append("案件資料夾已恢復")
    return notes


def operations(end, data, tasks, unreadable):
    start = end - timedelta(days=1)
    tools = {"daily_vehicle": "車輛保養清點", "duty_sheet": "勤務表登打",
             "monthly_base": "勤務基準表", "rest_time": "休息時間", "rescue_video": "行車紀錄器"}
    actions, notices, scans = {}, {}, []
    pool = data.get("notice_record_pool", [])
    def within(value):
        when = local_time(value)
        return when and start <= when < end
    for i, event in enumerate(data.get("events", [])):
        stamp = event.get("occurred_at")
        if not within(stamp):
            continue
        kind = event.get("record_type")
        snap = event.get("snapshot") or {}
        state = outcome(event.get("status") or "")
        if kind == "notice_collection":
            report = snap.get("notice_collection") or {}
            scans.append((epoch(stamp), state))
            for ref in report.get("records", []):
                row = pool[ref] if type(ref) is int and 0 <= ref < len(pool) else ref
                if isinstance(row, dict) and row.get("key") and within(row.get("received_at")):
                    key = row["key"]
                    notices[key] = notices.get(key, False) or row.get("signing_state") == "confirmed"
            continue
        if kind == "tool_action_finished":
            label = tools.get(snap.get("tool_name"), "其他工具")
            key = (label, snap.get("target_date") or snap.get("run_id") or i)
            vehicle = snap.get("daily_vehicle_report")
            if isinstance(vehicle, dict) and vehicle.get("verified") is False:
                state = "待處理"
        elif kind == "action_result":
            label = event.get("item_kind")
            label = label if label in ("工作", "出入") else "其他登打"
            key = (label, snap.get("completion_key") or snap.get("completion_key_sha256") or i)
        elif kind in ("error", "login_failed"):
            key = ("登入" if kind == "login_failed" else "值班錯誤", i)
            state = "失敗"
        else:
            continue
        actions.setdefault(key, []).append((epoch(stamp), state, event.get("trigger_type")))
    totals, recovered, pending_items = defaultdict(Counter), Counter(), Counter()

    def count(label, states, manual=False):
        last = states[-1]
        totals[label][last] += 1
        if last in ("失敗", "待處理", "暫停"):
            pending_items[label + " " + last] += 1
        elif last in ("成功", "人工") and any(s in ("失敗", "暫停") for s in states[:-1]):
            manual = manual or last == "人工"
            recovered[label + ("（手動）" if manual else "")] += 1

    for (label, _), series in actions.items():
        series.sort(key=lambda row: row[0])
        count(label, [item[1] for item in series], series[-1][2] == "manual")

    def summary(label):
        return label + " " + str(sum(totals[label].values())) + " 筆｜" + "、".join(
            f"{k} {v}" for k, v in sorted(totals[label].items()))

    desktop = [summary(k) for k in sorted(totals)]
    if not data.get("events"):
        desktop.append("值班紀錄未取得")
    for label in ("勤務表登打", "車輛保養清點"):
        if label not in totals:
            desktop.append(label + "｜無完成回報")
    if scans:
        missing = len(notices) - sum(notices.values())
        desktop.append(f"通報 {len(notices)} 則，簽收待確認 {missing} 則")
        if missing:
            pending_items["通報簽收待確認"] = missing
        if max(scans)[1] == "失敗":
            pending_items["通報收取失敗"] += 1
    else:
        desktop.append("未取得通報收取紀錄")
    sections = [("值班台", desktop)]
    latest = {}
    for item in tasks:
        t = item.get("task") or {}
        service = t.get("service_type")
        if service not in ("ems", "disaster"):
            continue
        day = re.sub(r"\D", "", str(t.get("case_date", "")))
        clock = str(t.get("case_time", "")).replace(":", "").zfill(4)
        if len(day) == 7:
            day = str(int(day[:3]) + 1911) + day[3:]
        try:
            if not t.get("case_time") or len(day) != 8 or len(clock) != 4:
                raise ValueError("dispatch")
            when = datetime.strptime(day + clock, "%Y%m%d%H%M").replace(tzinfo=TAIPEI)
        except ValueError:
            if within(item.get("created_at")):
                unreadable += 1
            continue
        if not start <= when < end:
            continue
        case = t.get("case_id") or t.get("task_id")
        if not case:
            unreadable += 1
            continue
        key = (service, str(case), str(t.get("task_id") or case))
        if key not in latest or item.get("updated_at", "") > latest[key][1].get("updated_at", ""):
            latest[key] = (when, item)

    for service, category in (("ems", "救護"), ("disaster", "救災")):
        cases = defaultdict(list)
        for (group, case, task_id), (when, item) in latest.items():
            if group == service:
                cases[case].append((when, task_id, item))
        lines = []
        ongoing = 0
        for case in sorted(cases, key=lambda k: (min(row[0] for row in cases[k]), k)):
            tasks_for_case = sorted(cases[case])
            dispatch = tasks_for_case[0][0]
            clock = dispatch.strftime("%H:%M" if dispatch.date() == start.date() else "翌日 %H:%M")
            vehicles, details = [], []
            stations = defaultdict(set)
            away = False
            for _, _, item in tasks_for_case:
                task = item["task"]
                entries = task.get("vehicle_entries") or [task]
                names = []
                for entry in entries:
                    name = str(entry.get("vehicle") or task.get("vehicle") or "")
                    if not re.fullmatch(r"新坡[0-9]{1,3}(?:車)?", name):
                        name = "車號待核"
                    names.append(name)
                    raw = str(entry.get("return_time", task.get("return_time")) or "").strip()
                    if not raw:
                        away = True
                        back = "未返隊"
                    else:
                        digits = raw.replace(":", "").zfill(4)
                        if re.fullmatch(r"(?:[01]\d|2[0-3])[0-5]\d", digits):
                            prefix = "翌日 " if digits < dispatch.strftime("%H%M") else ""
                            back = prefix + digits[:2] + ":" + digits[2:] + " 返隊"
                        else:
                            back = "返隊時間待核"
                    vehicles.append(name + " " + back)
                notes = case_notes(item, stations)
                if notes:
                    prefix = "、".join(names) + " " if len(tasks_for_case) > 1 else ""
                    details.append(prefix + "、".join(notes))
            ongoing += int(away)
            # One station counts once per case, only if all applicable vehicles succeeded.
            if stations:
                successful = sum(states == {"成功"} for states in stations.values())
                details.insert(0, f"成功 {successful}／{len(stations)} 站")
            status = "；".join(details)
            if away or any(word in status for word in ("失敗", "暫停", "待處理", "尚無登打回報")):
                pending_items[f"{category} 第 {len(lines)+1:02} 案 {clock}"] += 1
            lines.append(f"{len(lines)+1:02}｜{clock} 出勤｜" + "、".join(dict.fromkeys(vehicles)) + "｜" + status)
        sections.append((f"{category} {len(cases)} 件｜未返隊 {ongoing} 件", lines or ["無案件"]))
    if unreadable:
        pending_items["案件來源無法核對"] += unreadable
    for title, group in (("值班台失敗或暫停後恢復", recovered), ("待處理事項", pending_items)):
        sections.append((title, [f"{k} {n} 筆" for k, n in sorted(group.items())] or ["無紀錄"]))
    return sections




def number(value):
    return str(value) if re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{1,2})?", str(value)) else "?"


def review_alerts(issues, through, confirmed=None):
    # auditRow can include free-form notes. Only transmit known messages and numeric fields.
    errors = {"校正後再次異動", "路程假與登打不符", "內勤連休不可夾月輪休", "內勤連休應登8小時",
              "連休不在連續請假區間", "遞補無效", "基準表空白", "輪休誤登休息", "統計與核准單不符", "休息總時數不符"}
    checks = {"公假時段不符", "公假時數不符", "手動與本人時段不符", "小時假核准時段不符",
              "小時假假別待核", "小時假差勤時數不符", "小時假與登打明細待核", "小時假與 Excel 服勤時段待核",
              "小時假與休息時數待核", "休息時數", "待勤務日確認", "公假差勤待核", "通報工時不符", "公假通報待確認", "公假核准時段待確認", "基本工時待查",
              "工時待核", "跨月待補", "小時假核准時段待核", "排休待核", "休息異動待核", "一般休息與班表待核對",
              "無登打時段可比對", "休息時段不同", "上班日待核", "名冊待核", "缺 Excel 原排", "停休明細待核",
              "停休用途待查", "公假待補", "遞補事由待補", "來源待核", "校正後明細待核", "內勤差勤假別待查",
              "非紅字連休，請核對訓練指定輪休", "連休跨月資料待查", "內勤連休小時假待查", "內勤紅字日待查",
              "分段公假接連補，建議改為連公", "休息時段待比對", "固定身分待核"}
    alerts = {}
    for raw in issues:
        match = re.fullmatch(r"([0-9]{1,2}(?:、[0-9]{1,2})*) 日(.+)", raw)
        days, message = (match[1].split("、"), match[2]) if match else ([""], raw)
        if message == "公假待補" and "公假通報待確認" in issues:
            continue
        repayment = re.fullmatch(
            r"(待幹部補登|待補回日|補回登打差異|補回未完成)｜應補回 [0-9]{1,2} 小時、已補回 [0-9]{1,2} 小時、尚欠 [0-9]{1,2} 小時", message)
        if repayment and match:
            group = {"待幹部補登": "待幹部補登", "待補回日": "未來預警"}.get(repayment[1], "確定異常")
            for day in days:
                alerts[f"{day}/休息補回"] = group + "|" + message
            continue
        if message not in checks | errors and not re.fullmatch(
                r"已排補回 [0-9.]{1,5}h|(?:服勤|超勤)超出上限 [0-9.]{1,7} 小時|(?:服勤|超勤)[多少][0-9.]{1,7}小時，試算-?[0-9.]{1,7}|(?:月)?休息缺[0-9.]{1,5}h|月輪休[0-9]{1,2}/[0-9]{1,2}", message):
            message = "其他項目請見超勤網頁"
        for day in days:
            error = message in errors if confirmed is None else raw in confirmed
            group = "確定異常" if error else "待確認"
            if confirmed is None and day and int(day) > through:
                group = "未來預警"
            alerts[f"{day}/{message}"] = group + "|" + message
    return alerts


RULE_FILES = tuple(sorted(["static/overtime_sheet.js","ambulance_bot/__init__.py"]+
    ["ambulance_bot/overtime_"+part+".py" for part in (
        "attendance","corrections","month_commands","notices","queue","rules",
        "web","worker_dispatch","worker_results")]))


def rules_key(folder):
    return hashlib.sha256(b"".join(hashlib.sha256((folder/name).read_bytes()).digest()
                                   for name in RULE_FILES)).hexdigest()


def review_rules(site, private):
    key = rules_key(site)
    rules = private/key
    if not rules.is_dir():
        rules = private/"rules"  # legacy private bundle, still requires exact parity
    if rules.is_symlink() or not rules.is_dir() or rules_key(rules)!=key:
        raise ValueError("rules_changed")
    return rules


def web_review(root, month, digest):
    # Never import code from the shared website directory.
    import logging
    import sys
    import quickjs
    rules = review_rules(root.parent, HOME / "audit-v1")
    sheet = rules / "static" / "overtime_sheet.js"
    sys.path.insert(0, str(rules))
    from ambulance_bot import overtime_web as web
    web.BOOK_ROOT = Path("/volume1/nas/公務同仁用資料夾/☆★勤務表家★☆")
    folder = root / "overtime"
    db = sqlite3.connect((folder / "audit.sqlite").as_uri()+"?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        row = db.execute("SELECT month,result FROM months WHERE month=? AND state='done'", (month,)).fetchone()
        if not row or hashlib.sha256(row["result"].encode()).hexdigest() != digest:
            raise ValueError("snapshot_changed")
        result = web.safe_result(row)
        name, files, book_dir = web.book_list(db, month)
        if name not in files:
            raise ValueError("book")
        public = web._enrich_month_result(db, month, time.time(), result, folder, logging.getLogger())
        rest = web.day_reasons(db, month, result)
        limits = web.hour_limits(db, month)
    finally:
        db.close()
    plans = web.make_plan_reader()(web.book_bytes(book_dir, name), month)
    if not plans:
        raise ValueError("plans")
    context = quickjs.Context()
    context.set_memory_limit(64*1024*1024)
    context.set_time_limit(10)
    context.eval(sheet.read_text("utf8"))
    evaluate = context.eval("""input => {
        const {data, plans, publicReasons, rest, limits} = JSON.parse(input);
        const {through,audits}=monthlyAudit(data,plans,publicReasons,rest,limits);
        return JSON.stringify({through, rows:audits.map(r=>({
            issues:r.issues,errors:r.errors,later:r.later
        }))});
    }""")
    payload = dict(data=result, plans=plans, publicReasons=public, rest=rest, limits=limits)
    report = json.loads(evaluate(json.dumps(payload, ensure_ascii=False)))
    if rules_key(root.parent)!=rules_key(rules):
        raise ValueError("rules_changed")
    return {person_key(p): report_alerts(items, report["through"])
            for p,items in zip(result["people"],report["rows"],strict=True)}


def report_alerts(row, through):
    # Keep website severity while allowing only sanitized labels into Discord.
    alerts = review_alerts(row["issues"], through, confirmed=row["errors"])
    for key,value in review_alerts(row["later"], through).items():
        alerts.setdefault(key,"未來預警|"+value.split("|",1)[1])
    return alerts


def person_key(p):
    key = p.get("personId") or str(p.get("number", "")).zfill(2) + str(p.get("name", ""))
    return hashlib.sha256(str(key).encode()).hexdigest()


def apply_review(root, month, raw, sample):
    import subprocess
    runtime = HOME / "audit-v1" / "python" / "bin" / "python3"
    args = [str(runtime), "-I", "-B", str(Path(__file__).resolve()), "audit", str(root),
            month, hashlib.sha256(raw.encode()).hexdigest()]
    try:
        result = subprocess.run(args, capture_output=True, timeout=75, check=True)
        reviewed = json.loads(result.stdout)
        for person in sample["people"]:
            person["audit"] = reviewed[person_key(person)]
        return True
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError):
        return False


def project_person(p, limit, month_days):
    # Never copy free-form comments, leave reasons, or identifiers into the report.
    name = str(p.get("name", ""))
    label = str(p.get("number", "")).zfill(2)
    if not re.fullmatch(r"[0-9]{2,3}", label) or not re.fullmatch(r"[\u3400-\u9fff·．]{2,12}", name):
        raise ValueError("roster")
    identity = person_key(p)
    alerts, days = p["audit"], {}
    # Keep today's scheduled leave for tomorrow, without treating today's accrual as a correction.
    for i in range(1, min(limit + 1, month_days) + 1):
        d = str(i)
        def rows(field):
            return p.get(field, {}).get(d, [])
        def code(value):
            s = "/".join(str(value).split())
            return s if re.fullmatch(r"[0-9.消❤○⊙□◎△◇休停公假輪補月請特喪病婚產事例連調勤訓/()\-]{0,48}", s) else "其他"
        def slot(value):
            return str(value) if re.fullmatch(r"[翌日0-9: –\-~]{1,18}", str(value)) else "?"
        details = []
        for a in rows("details"):
            kind = str(a[0])
            if not re.fullmatch(r"(連休\()?(輪休公假|月輪休|輪休|休息|公假|停休|補休|請休|消防節|身心調適假|小時假|病假|婚假|喪假|事假|產假|特休)\)?", kind):
                kind = "其他假別"
            details.append(kind + slot(a[1]) + " " + number(a[2]) + "h")
        values = {
            "假表": code(p["top"][i-1]) + ("+" + code(p["lower"][i-1]) if p["lower"][i-1] else ""),
            "假別": "、".join(sorted(details)),
            "小時假": "、".join(sorted(map(slot, rows("hourly_leave")))),
            "公假": "、".join(sorted(map(slot, rows("public_leave")))),
            "原排休息": number(rows("plan")) if rows("plan") != [] else "",
            "超勤時數": "、".join(sorted(number(a[0]) + "h（支領 " + number(a[1]) + "h）" for a in rows("stats"))),
            "核定": "、".join(sorted((a[1] if a[1] in ("補休", "超勤加班費") else "其他")
                                  + number(a[0]) + "h " + slot(a[2]) for a in rows("approvals"))),
            "移補": "、".join(sorted(number(a[0]) + "日→" + number(a[1]) + "日 " + number(a[2]) + "h"
                                 for a in p.get("moves", []) if str(a[0]) == d)),
        }
        if i > limit:
            days[d] = {k: values[k] for k in ("假表", "假別", "小時假", "公假", "原排休息")}
            continue
        days[d] = values
    return identity, dict(label=label + " " + name, days=days, alerts=alerts)


def overtime(end, month, sample, base):
    import calendar
    year, m = map(int, month.split("-"))
    start = end.replace(year=year+1911, month=m, day=1, hour=0)
    month_days = calendar.monthrange(start.year, m)[1]
    limit = min(month_days, (end.date()-start.date()).days)
    if base and (base["month"] != month or base.get("format") != 2):
        base = None
    previous = base["people"] if base else {}
    queried = local_time((sample or {}).get("queried"))
    current = {}
    if queried and end.replace(hour=2) <= queried < end and sample.get("people"):
        try:
            for person in sample["people"]:
                key, projection = project_person(person, limit, month_days)
                if key in current:
                    raise ValueError("duplicate")
                current[key] = projection
        except (ValueError, TypeError, IndexError, KeyError, AttributeError):
            current.clear()
    changes, closed = [], []
    title = month + "｜"
    if current:
        title += queried.strftime("%m/%d %H:%M") + f" 查詢 {len(current)} 人"
        if not base:
            title += "（首次建立基準）"
    else:
        return [title + "查核失敗，未取得有效查詢"], base
    today = end.date().isoformat()
    for key, row in current.items():
        old = previous.get(key)
        label = row["label"]
        row["date"] = today
        row["since"] = {}
        if not old and base:
            changes.append(label + " 新建基準")
        if old:
            incomplete = any(message.endswith(("來源待核", "固定身分待核", "休息時段待比對"))
                             for message in row["alerts"].values())
            for d, fields in old["days"].items():
                if int(d) > limit:
                    continue
                for field, before in fields.items():
                    after = row["days"][d][field]
                    if incomplete and before and not after:
                        row["days"][d][field] = before
                        continue
                    if before != after:
                        changes.append(f"{m}/{d} {label} {field} {before or '無'} → {after or '無'}")
            for issue, message in old["alerts"].items():
                if issue not in row["alerts"]:
                    day = issue.split("/")[0]
                    date = f"{m}/{day} " if day else ""
                    closed.append(label + " " + date + message.split("|", 1)[1])
        for issue in row["alerts"]:
            row["since"][issue] = old["since"].get(issue, today) if old else today
    missing = previous.keys() - current.keys()
    if current and missing:
        title += f"｜{len(missing)} 人未取得，僅列本次查核結果"
    groups = defaultdict(list)
    for key, row in current.items():
        grouped = defaultdict(list)
        for issue, value in row["alerts"].items():
            group, message = value.split("|", 1)
            age = (end.date()-datetime.fromisoformat(row["since"][issue]).date()).days + 1
            prefix = "新增" if age == 1 and base else "持續"
            grouped[(group, prefix, age, message)].append(issue.split("/")[0])
        person = defaultdict(list)
        for (group, prefix, age, message), days in grouped.items():
            dates = f"{m}/" + "、".join(days) + " " if days[0] else ""
            person[group, prefix, age].append(dates + message)
        for (group, prefix, age), messages in person.items():
            suffix = f"（持續 {age} 天）" if age > 1 else "（新增）" if base else ""
            groups[group].append(row["label"] + suffix + "｜" + "、".join(messages))
    change_title = f"歷日變更 {len(changes)} 項" if current and base else "歷日變更暫無法比對"
    lines = [title, change_title, *sorted(changes)]
    for group in ("確定異常", "待確認", "待幹部補登", "未來預警", "已解除"):
        if group == "待幹部補登" and not groups[group]:
            continue
        items = closed if group == "已解除" else groups[group]
        empty = "｜無" if current and not missing else "｜資料不完整"
        if group == "已解除" and not base:
            empty = "｜首次核對，尚無比較基準"
        lines.extend([group + ("" if items else empty), *sorted(items)])
    return lines, dict(format=2, month=month, date=today, people={**previous, **current})



def read_artifact(root, path):
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 64*1024*1024:
        return {}
    path.relative_to(root)
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), encoding="utf-8-sig") as f:
        value = json.load(f)
    return value if isinstance(value, dict) else {}


def health(label, stamp, version, now):
    when = local_time(stamp)
    state = "在線" if when and 0 <= (now-when).total_seconds() <= 90 else "未取得近期心跳"
    version = version if re.fullmatch(r"[0-9.]{1,24}", str(version)) else "版本未確認"
    return f"{label} {state}｜{version}"


def build_daily(root, end, bases):
    now = datetime.now(TAIPEI)
    day = (end-timedelta(days=1)).date().isoformat()
    try:
        data = read_artifact(root, root / "sinposmart" / (day + ".json"))
    except (OSError, ValueError):
        data = {}
    failed = [0]
    def tasks():
        folder = root / "tasks"
        if folder.resolve() != folder or not folder.is_dir():
            failed[0] += 1
            return
        for path in folder.glob("*.json"):
            try:
                item = read_artifact(root, path)
                if isinstance(item.get("task"), dict):
                    yield item
                else:
                    failed[0] += 1
            except (OSError, ValueError):
                failed[0] += 1
    sections = operations(end, data, tasks(), 0)
    if failed[0]:
        sections[-1] = ("待處理事項", [v for v in sections[-1][1] if v != "無紀錄"]
                        + [f"案件來源無法核對 {failed[0]} 項，件數可能不完整"])
    systems = [now.strftime("產報時 %m/%d %H:%M｜NAS 日報程序運作中")]
    for filename, field, label in [("sinposmart", "workstations", "值班台"), ("worker", "workers", "救護 Worker")]:
        try:
            devices = read_artifact(root, root / "public_pc" / (filename + "_heartbeat.json")).get(field, {})
            records = [v.get("gui", {}) if field == "workstations" else v for v in devices.values()]
            latest = max(records, key=lambda r: epoch(r["received_at"]), default={})
            systems.append(health(label, latest.get("received_at"), latest.get("app_version") or latest.get("package_version"), now))
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            systems.append(label + " 心跳未確認")
    months = [end]
    if end.day <= 5:
        months.append(end.replace(day=1)-timedelta(days=1))
    samples, unavailable = {}, set()
    path = root / "overtime" / "audit.sqlite"
    try:
        if not path.is_file() or path.resolve() != path:
            raise OSError()
        audit = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=2)
        try:
            for dt in months:
                month = f"{dt.year-1911}-{dt.month:02d}"
                result = audit.execute("SELECT result FROM months WHERE month=? AND state='done'", (month,)).fetchone()
                if result and result[0]:
                    sample = json.loads(result[0])
                    if isinstance(sample, dict) and sample.get("month") == month:
                        if apply_review(root, month, result[0], sample):
                            samples[month] = sample
                        else:
                            unavailable.add(month)
            version, stamp = audit.execute("SELECT version,updated FROM query_worker WHERE id=1").fetchone()
            systems.append(health("超勤 Worker", datetime.fromtimestamp(stamp, TAIPEI).isoformat(), version, now))
        finally:
            audit.close()
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        systems.append("超勤 Worker 心跳未確認")
    updated = {}
    for dt in months:
        month = f"{dt.year-1911}-{dt.month:02d}"
        rows, base = overtime(end, month, samples.get(month), bases.get(month))
        if month in unavailable:
            rows = [month + "｜查核失敗，網頁規則或勤務表無法核對"]
        sections.append(("超勤 " + month, rows))
        if base:
            updated[month] = base
    sections.append(("系統狀態", systems))
    return sections, updated


def pages(end, sections):
    title = (end-timedelta(days=1)).strftime("消防日報｜%Y/%m/%d 08:00") + end.strftime(" 至 %m/%d 08:00")
    result, text = [], ""
    for label, lines in sections:
        header = "【" + label + "】"
        if len(text) + len(header) + min(len(lines[0]), 1500) > 1700:
            result.append(text)
            text = ""
        text += ("\n\n" if text else "") + header
        for line in lines:
            for pos in range(0, len(line), 1500):
                chunk = line[pos:pos+1500]
                if len(text)+len(chunk) > 1700:
                    result.append(text)
                    text = header + "（續）"
                text += "\n" + chunk
    result.append(text)
    return [(title + f" · {i}/{len(result)}", part) for i, part in enumerate(result, 1)]


def daily_tick(db, client, root, now, build=build_daily):
    # One durable cursor. Freeze content and destination before posting the first page.
    db.execute("""CREATE TABLE IF NOT EXISTS daily_report (
        id INTEGER PRIMARY KEY, due TEXT, bases TEXT, pages TEXT,
        channel TEXT, page INTEGER DEFAULT 0, attempted INTEGER)""")
    today = now.replace(hour=8, minute=0, second=0, microsecond=0)
    with db:
        db.execute("INSERT OR IGNORE INTO daily_report(id,due,bases) VALUES(1,?,'{}')", (today.isoformat(),))
    due, bases, frozen, channel, index, attempted = db.execute(
        "SELECT due,bases,pages,channel,page,attempted FROM daily_report WHERE id=1").fetchone()
    end = local_time(due)
    if now < end:
        return "waiting"
    if not frozen:
        sections, updated = build(root, end, json.loads(bases))
        frozen = json.dumps(pages(end, sections), ensure_ascii=False)
        with db:
            db.execute("UPDATE daily_report SET pages=?,bases=?", (frozen, json.dumps(updated)))
    if attempted and not 0 <= now.timestamp()-attempted < 120:
        return "delivery_unconfirmed"
    target = client.daily_channel()
    embed = target.check()
    if channel and channel != target.cfg["channel"]:
        raise ValueError("destination")
    parts = json.loads(frozen)
    for i in range(index, len(parts)):
        title, content = parts[i]
        body = dict(allowed_mentions={"parse": []}, nonce=f"fire{end:%Y%m%d}-{i}", enforce_nonce=True)
        if embed:
            body["embeds"] = [dict(title=title, description=content, color=0x147D83)]
        else:
            body["content"] = title + "\n" + content
        with db:
            db.execute("UPDATE daily_report SET channel=?, attempted=COALESCE(attempted,?)",
                       (target.cfg["channel"], int(now.timestamp())))
        try:
            response = target.api(target.channel + "/messages", body)
        except HTTPError as exc:
            if 400 <= exc.code < 500 and not attempted:
                with db:
                    db.execute("UPDATE daily_report SET attempted=NULL")
            raise
        if (response["author"]["id"] != target.cfg["app"] or response["channel_id"] != target.cfg["channel"]
                or not response.get("id")):
            raise ValueError("delivery")
        with db:
            db.execute("UPDATE daily_report SET page=?,attempted=NULL", (i+1,))
        attempted = None
    with db:
        db.execute("UPDATE daily_report SET due=?,pages=NULL,channel=NULL,page=0", ((end+timedelta(days=1)).isoformat(),))
    return "sent"


def status(**values):
    path = HOME / "status.tmp"
    path.write_text(json.dumps(dict(values, pid=os.getpid(), updated=now_ms())), encoding="utf-8")
    path.replace(HOME / "status.json")


def cycle(db, start, client, root, cache):
    events, counts = scan(root, cache)
    ingest(db, events, start, now_ms())
    delay, state = 60, "watching"
    try:
        deliver(db, client.publish)
    except HTTPError as error:
        state = "discord_http_" + str(error.code)
        delay = max(60, int(float(error.headers.get("Retry-After", 0))) + 1) if error.code == 429 else 180
    except (OSError, ValueError, KeyError, TypeError):
        state = "delivery_unconfirmed"
    sent = db.execute("SELECT COUNT(*) FROM alerts WHERE message IS NOT NULL").fetchone()[0]
    now = datetime.now(TAIPEI)
    try:
        daily = daily_tick(db, client, root, now)
    except HTTPError as error:
        daily = "discord_http_" + str(error.code)
        if error.code == 429:
            delay = max(delay, int(float(error.headers.get("Retry-After", 0))) + 1)
    except Exception as error:
        # Reporting must not suspend the existing real-time alert loop.
        daily = "daily_" + type(error).__name__
    if daily == "waiting" and state == "watching" and now.hour < 8:
        delay = min(delay, max(1, (now.replace(hour=8, minute=0, second=0, microsecond=0)-now).total_seconds()))
    status(state=state, started=start, pending=pending(db), sent=sent, daily=daily, **counts)
    return delay


def main():
    import sys
    if len(sys.argv) == 5 and sys.argv[1] == "audit":
        print(json.dumps(web_review(Path(sys.argv[2]), sys.argv[3], sys.argv[4])))
        return
    import fcntl
    os.umask(0o077)
    args = argparse.ArgumentParser()
    args.add_argument("mode", choices=["check", "test", "serve"])
    mode = args.parse_args().mode
    path = HOME / "sender.json"
    for current in (HOME, path):
        if current.is_symlink() or current.stat().st_uid != os.getuid() or current.stat().st_mode & 0o077:
            raise ValueError("unsafe")
    config = json.loads(path.read_text(encoding="utf-8"))
    root = Path(config["root"])
    client = Discord(config)
    if mode == "check":
        client.check()
        _, counts = scan(root, {})
        print(json.dumps(dict(counts, discord="verified")))
        return
    if mode == "test":
        sample = incident(["worker", secrets.token_hex(12)], now_ms(), "vehicle_mileage", "verify", 2)
        print("test_message=" + client.publish(sample, test=True))
        return
    with (HOME / "sender.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("already_running")
            return
        db = sqlite3.connect(str(HOME / "notices.sqlite"))
        start = initialize(db, now_ms())
        cache = {}
        while True:
            try:
                delay = cycle(db, start, client, root, cache)
            except Exception:
                status(state="scan_failed", started=start)
                delay = 60
            time.sleep(delay)


if __name__ == "__main__":
    try:
        main()
    except Exception as problem:
        print("sender_error=" + type(problem).__name__ + " code=" + str(getattr(problem, "code", "")))
        raise SystemExit(1) from None
