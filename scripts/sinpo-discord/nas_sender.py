"""Standalone, outbound-only Synology sender. Python 3.8+, standard library."""
import argparse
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
ISSUES = {"credentials": "帳密遭拒，請確認帳號密碼。未送交 Codex。", "login": "登入異常", "timeout": "等待逾時", "verify": "回查異常",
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


# Keep this policy aligned with the standalone sender and the local scanner.
def credentials_rejected(*records):
    codes = ("invalid_credentials", "comparison_invalid_credentials", "oa_credentials_rejected",
             "account_sso_rejected", "DutyCredentialsRejectedError", "VehicleAccountRejectedError")
    for row in records:
        if not isinstance(row, dict):
            continue
        if any(row.get(k) in codes for k in ("error_code", "reason_code", "exception_type", "failure_code")):
            return True
        for field in ("error", "failure_reason", "detail"):
            value = row.get(field)
            if isinstance(value, str) and len(value) <= 256 and re.fullmatch(
                r"(?:(?:消防勤務)?(?:自動)?登入失敗[：:] *)?"
                r"(?:(?:帳密|帳號(?:或|與|及|/|、)?密碼|密碼)(?:有誤|錯誤|不正確)|invalid credentials|(?:invalid|incorrect) password)"
                r"(?:[，,。 ]*(?:已停止登入|已自動登出|請重新登入|請確認後再重新登入))*[。.!！]?", value.strip(), re.I
            ):
                return True
    return False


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
        if issue != "verify" and credentials_rejected(
            row, snapshot, snapshot.get("login_diagnostic") if isinstance(snapshot, dict) else None,
            snapshot.get("daily_vehicle_report") if isinstance(snapshot, dict) else None,
        ):
            issue = "credentials"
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
        if issue != "verify" and credentials_rejected(dict(site, detail=detail)):
            issue = "credentials"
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
    if row["issue"] == "credentials":
        body["components"] = []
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
    status(state=state, started=start, pending=pending(db), sent=sent, **counts)
    return delay


def main():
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
