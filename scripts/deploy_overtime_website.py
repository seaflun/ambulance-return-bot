"""Deploy the overtime website only, after checking the NAS queue and backing up changed files."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import time
import urllib.request

NAS = Path(r"\\100.114.126.58\docker\ambulance_return_bot")
FILES = (
    "ambulance_bot/overtime_attendance.py",
    "ambulance_bot/overtime_corrections.py",
    "ambulance_bot/overtime_month_commands.py",
    "ambulance_bot/overtime_notices.py",
    "ambulance_bot/overtime_queue.py",
    "ambulance_bot/overtime_rules.py",
    "ambulance_bot/overtime_worker_dispatch.py",
    "ambulance_bot/overtime_worker_results.py",
    "ambulance_bot/overtime_web.py",
    "static/overtime.css",
    "static/overtime_sheet.js",
    "static/overtime.js",
    "templates/overtime.html",
    "templates/system_updates.html",
    "VERSION.txt",
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).digest()


def idle(root):
    # Never open the live SQLite database on SMB. Inspect a private in-memory snapshot.
    db = sqlite3.connect(":memory:")
    try:
        db.deserialize((root / "audit.sqlite").read_bytes())
        now = int(time.time())
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            return False
        return not any((
            db.execute("SELECT 1 FROM team WHERE state IN ('writing','previewing','confirmed','queued')").fetchone(),
            db.execute("SELECT 1 FROM months WHERE state IN ('running','queued')").fetchone(),
            db.execute("SELECT 1 FROM notice_images WHERE state IN ('running','queued') AND created>=?",(now-180,)).fetchone(),
            db.execute("SELECT 1 FROM notice_search WHERE state IN ('running','queued') AND created>=?",(now-180,)).fetchone(),
            not db.execute("SELECT 1 FROM query_worker WHERE id=1 AND state IN ('idle','waiting') "
                           "AND updated BETWEEN ? AND ?", (now-90, now+15)).fetchone(),
        ))
    finally:
        db.close()


def checked_copy(src,dest):
    shutil.copyfile(src,dest)
    if digest(src)!=digest(dest):
        raise RuntimeError("Copy verification failed: "+dest.name)


def install_checked(package, installed, backup, changed, safe_to_restart):
    # Include a partially written destination if the copy itself fails.
    attempted = []
    try:
        for relative in changed:
            if digest(installed/relative) != digest(backup/relative):
                raise RuntimeError("Installed file changed during rollout: " + relative)
            attempted.append(relative)
            checked_copy(package/relative, installed/relative)
        if not safe_to_restart():
            raise RuntimeError("No safe restart window")
    except Exception as failure:
        errors = []
        for relative in reversed(attempted):
            try:
                checked_copy(backup/relative, installed/relative)
            except Exception:
                errors.append(relative)
        if errors:
            raise RuntimeError("Recovery incomplete; check backup for " + ", ".join(errors)) from failure
        raise


RULE_FILES = tuple(sorted(["static/overtime_sheet.js","ambulance_bot/__init__.py"]+
    ["ambulance_bot/overtime_"+part+".py" for part in (
        "attendance","corrections","month_commands","notices","queue","rules",
        "web","worker_dispatch","worker_results")]))


def review_bundle(package, source, installed=None):
    installed = installed or package
    # Only accept the trusted checkout, allowing for packaging line endings.
    files = {}
    digest_list = []
    for name in RULE_FILES:
        # __init__ belongs to the installed package, outside the website allowlist.
        data = (package/name if name in FILES else installed/name).read_bytes()
        if data.replace(b"\r\n",b"\n")!=(source/name).read_bytes().replace(b"\r\n",b"\n"):
            raise ValueError("Rule drift: "+name)
        files[name] = base64.b64encode(data).decode("ascii")
        digest_list.append(hashlib.sha256(data).digest())
    key = hashlib.sha256(b"".join(digest_list)).hexdigest()
    return key,json.dumps([key,files]).encode("ascii")


# Sent over SSH with the verified release bytes on stdin. Older sets stay intact
# so a failed deployment or rollback continues using its own matching rules.
INSTALL_REVIEW = """
import base64,hashlib,json,os,sys,tempfile
from pathlib import Path
os.umask(0o077)
key,files=json.load(sys.stdin)
names="""+repr(RULE_FILES)+"""
if sorted(files)!=list(names):
    raise ValueError("Unexpected rule set")
data={n:base64.b64decode(files[n],validate=True) for n in names}
if hashlib.sha256(b"".join(hashlib.sha256(data[n]).digest() for n in names)).hexdigest()!=key:
    raise ValueError("Invalid digest")
target=Path(key)
if not target.exists():
    stage=Path(tempfile.mkdtemp(dir="."))
    for name in names:
        (stage/name).parent.mkdir(exist_ok=True)
        (stage/name).write_bytes(data[name])
    stage.rename(target)
if target.is_symlink() or any((target/n).read_bytes()!=data[n] for n in names):
    raise ValueError("Private review copy mismatch")
"""


def stage_review_rules(package):
    _,payload=review_bundle(package,Path(__file__).resolve().parents[1]/"WinPython_公務電腦使用包",NAS)
    subprocess.run(["ssh","-i",str(Path.home()/".ssh/id_ed25519_ambulance_nas"),
                    "-o","IdentitiesOnly=yes","-o","BatchMode=yes","-o","ConnectTimeout=8",
                    "codex_restart@100.114.126.58",
                    "cd ~/.sinposmart-discord/audit-v1 && python/bin/python3 -I -B -c "+shlex.quote(INSTALL_REVIEW)],
                   input=payload,check=True,timeout=60)


def deploy(package,previous):
    version=(package/"VERSION.txt").read_text("utf-8-sig").strip()
    if not re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}",version) or version<=previous:
        raise ValueError("Expected a newer website build")
    if (NAS/"VERSION.txt").read_text("utf-8-sig").strip()!=previous:
        raise RuntimeError("NAS version changed")
    stage_review_rules(package)
    root=NAS/"artifacts/overtime"
    folder=root/"maintenance"
    token=secrets.token_hex(16)
    marker=folder/"deploy.hold"
    ready=folder/(token+".ready")
    backup=NAS/"_deployment_backups"/("ot-"+version+"-"+token[:8])
    changed=[f for f in FILES if digest(package/f)!=digest(NAS/f)]
    for f in changed:
        (backup/f).parent.mkdir(parents=True,exist_ok=True)
        checked_copy(NAS/f,backup/f)
    print("Backup verified",backup,flush=True)
    while not idle(root):
        print("等待超勤作業結束，尚未換檔",flush=True)
        time.sleep(10)
    expires=int(time.time())+240
    if marker.is_file() and int(marker.read_text("ascii").split()[1])<time.time()-10:
        marker.rename(folder/(token+".expired"))
    with marker.open("x",encoding="ascii") as out:
        out.write(f"{token} {expires}")
    try:
        if previous=="2026.12.15.2046":
            # One-time upgrade from the last version without the hold protocol.
            time.sleep(12)
        else:
            while not ready.is_file() or ready.read_text("ascii")!=token:
                if time.time()>expires-120:
                    raise TimeoutError("No idle acknowledgement; no restart")
                time.sleep(2)
        if not idle(root) or any(digest(NAS/f)!=digest(backup/f) for f in changed):
            raise RuntimeError("Queue or installed files changed; no restart")
        def safe_to_restart():
            return idle(root) and time.time() <= expires-90 and marker.read_text("ascii").split()[0] == token

        install_checked(package, NAS, backup, changed, safe_to_restart)
        subprocess.run(["ssh","-i",str(Path.home()/".ssh/id_ed25519_ambulance_nas"),
                        "-o","IdentitiesOnly=yes","-o","BatchMode=yes","-o","ConnectTimeout=8",
                        "codex_restart@100.114.126.58","sudo -n /usr/local/bin/docker restart ambulance-app-1"],
                       check=True,timeout=60)
        while time.time()<expires-5:
            try:
                with urllib.request.urlopen("http://100.114.126.58:8080/status",timeout=5) as response:
                    if version.encode() in response.read():
                        print("Website online",version,flush=True)
                        return
            except OSError:
                pass
            time.sleep(3)
        raise TimeoutError("Check website health")
    finally:
        if marker.exists() and marker.read_text("ascii").split()[0]==token:
            marker.rename(folder/(token+".released"))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package",type=Path)
    parser.add_argument("--previous",required=True)
    args=parser.parse_args()
    deploy(args.package,args.previous)
