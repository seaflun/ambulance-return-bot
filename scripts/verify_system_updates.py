"""Reject releases whose user-facing update page is missing or stale."""
import argparse
import ast
import hashlib
import subprocess
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import zipfile


class UpdateCards(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards = []
        self.current = None
        self.in_item = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "article" and "data-release-version" in attrs:
            self.current = {"version": attrs["data-release-version"], "text": "", "items": []}
        elif self.current is not None and tag == "li":
            self.in_item = True
            self.current["items"].append("")

    def handle_data(self, data):
        if self.current is not None:
            self.current["text"] += data
            if self.in_item:
                self.current["items"][-1] += data

    def handle_endtag(self, tag):
        if tag == "li":
            self.in_item = False
        elif tag == "article" and self.current is not None:
            self.cards.append(self.current)
            self.current = None


def verify_notes(text, version):
    parser = UpdateCards()
    parser.feed(text)
    if not parser.cards or parser.cards[0]["version"] != version:
        raise ValueError("Add the current release as the first versioned update card.")
    versions = [card["version"] for card in parser.cards]
    if len(versions) != len(set(versions)):
        raise ValueError("Duplicate update versions.")
    for card in parser.cards:
        if (not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d{4}", card["version"])
                or card["version"] not in card["text"]
                or not card["items"] or not all(item.strip() for item in card["items"])):
            raise ValueError("Each update needs a visible version and nonempty description items.")


def verify_duty_history(text):
    history = json.loads(text)
    if not isinstance(history, dict):
        raise ValueError("Invalid duty history.")
    releases, milestones = history.get("releases"), history.get("major_history", [])
    if not isinstance(releases, list) or not releases or not isinstance(milestones, list):
        raise ValueError("Missing duty update entries.")
    for entry in releases + milestones:
        if (not isinstance(entry, dict) or not isinstance(entry.get("title"), str)
                or not entry["title"].strip() or not isinstance(entry.get("period"), str)
                or not entry["period"].strip() or not isinstance(entry.get("items"), list)
                or not entry["items"] or not all(isinstance(item, str) and item.strip() for item in entry["items"])):
            raise ValueError("Each duty update needs a date, title and description.")
    versions = [entry.get("version", "") for entry in releases]
    if not all(isinstance(version, str) and re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d{4}", version) for version in versions):
        raise ValueError("Invalid duty update version.")
    if len(versions) != len(set(versions)) or versions != sorted(versions, reverse=True):
        raise ValueError("Duty update versions must be unique and newest first.")
    return versions[0]


def check_python_member(name, raw):
    """Reject syntax failures and accidental shadowing of undecorated definitions."""
    tree = compile(raw, name, "exec", flags=ast.PyCF_ONLY_AST)
    compile(tree, name, "exec")
    scopes = [tree] + [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    for scope in scopes:
        seen = {}
        for node in scope.body:
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.decorator_list:
                continue
            if node.name in seen:
                raise ValueError(f"{name}: duplicate {node.name} at {seen[node.name]} and {node.lineno}")
            seen[node.name] = node.lineno


def verify_release_inventory(names):
    """Keep test output and paths ambiguous on Windows out of every package."""
    seen = set()
    excluded = {"__pycache__", ".pytest_cache", "tmp", "logs", "outputs", ".scratch"}
    for name in names:
        parts = name.casefold().split("/")
        if (not name.startswith("WinPython_公務電腦使用包/") or "\\" in name or ":" in name
                or any(not part or part.endswith((" ", ".")) for part in parts)):
            raise ValueError(f"Invalid package path: {name}")
        if name.casefold() in seen:
            raise ValueError(f"Duplicate ZIP entry: {name}")
        seen.add(name.casefold())
        filename = parts[-1]
        if (excluded.intersection(parts[:-1]) or filename.endswith((".pyc", ".pyo", ".bak", ".tmp", ".log"))
                or (filename.startswith(("readback-", "portal-audit-")) and filename.endswith(".html"))):
            raise ValueError(f"Unexpected test or temporary file: {name}")


def verify_git_package(root, archive, ref):
    """Compare ZIP members to a fixed Git object without checking out its files."""
    prefix = "WinPython_公務電腦使用包/"
    if not re.fullmatch("[0-9a-fA-F]{40}", ref):
        raise ValueError("Expected a full Git object ID")
    listing = subprocess.check_output(
        ["git", "-C", str(root), "ls-tree", "-rz", ref, "--", prefix]
    ).decode("utf-8")
    blobs = {}
    for line in listing.rstrip("\0").split("\0"):
        meta, name = line.split("\t", 1)
        mode, kind, digest = meta.split()
        if mode not in ("100644", "100755") or kind != "blob":
            raise ValueError("Unexpected Git file type")
        blobs[name] = digest
    names = archive.namelist()
    verify_release_inventory(names)
    manifest = prefix + "UPDATE_MANIFEST.json"
    if manifest not in names:
        raise ValueError("Missing update manifest")
    index = json.loads(archive.read(manifest).decode("utf-8-sig"))
    # Write-UpdateManifest manages itself, not the local launcher.
    managed = [n[len(prefix):] for n in names if n != prefix + "UPDATE_PACKAGE.bat"]
    if index.get("schema_version") != 1 or sorted(index["files"]) != sorted(managed):
        raise ValueError("Update manifest differs from Git")
    names.remove(manifest)
    if set(names) != set(blobs):
        raise ValueError("ZIP inventory differs from Git")
    mismatches = []
    for name, digest in blobs.items():
        raw = archive.read(name)
        if name.endswith((".py", ".pyw")):
            check_python_member(name, raw)
        if Path(name).suffix.lower() in (".py", ".pyw", ".qml", ".js", ".css", ".html", ".bat", ".vbs", ".ps1", ".json", ".md", ".txt", ".example", ".cer"):
            raw = raw.replace(b"\r\n", b"\n")
        variants = [raw]
        # The Windows and PowerShell Core builders emit different UTF-8 markers.
        if name[len(prefix):] in {"VERSION.txt", "README_公務電腦.txt", "check_environment.py",
                                  "RUN_WORKER_GUI_WINPYTHON.bat", "SETUP_WINPYTHON.bat",
                                  "find_winpython.ps1", "install_startup_shortcut.ps1"}:
            bom = b"\xef\xbb\xbf"
            variants.append(raw[len(bom):] if raw.startswith(bom) else bom + raw)
        if not any(hashlib.sha1(b"blob %d\0" % len(v) + v).hexdigest() == digest for v in variants):
            mismatches.append(name)
    if mismatches:
        raise ValueError("ZIP differs from Git: " + ", ".join(mismatches[:12]))


WORKER_KEYS = ("WORKER", "DUTY_WORK_LOG", "FUEL_RECORD", "CONSUMABLES", "DISINFECTION", "VOLUNTEER_ASSIST")
CLIENT = "ambulance_bot/site-observation.json"
SITES = "ambulance_bot/shadow-sites.json"
PINS = "ambulance_bot/shadow-pins.json"


def sampler_revision(read, config):
    hashes = {}
    points = []
    for name in config["files"]:
        if not re.fullmatch(r"(?:ambulance_bot/)?[a-zA-Z0-9_]+\.py", name):
            raise ValueError("Invalid sampler source")
        raw = read(name).replace(b"\r\n", b"\n")
        hashes[name] = hashlib.sha256(raw).hexdigest()
        for call in ast.walk(ast.parse(raw, filename=name)):
            if isinstance(call, ast.Call) and ast.unparse(call.func) == "_site.probe":
                points.append(ast.literal_eval(call.args[1]))
    if (not {"worker.py", "ambulance_bot/selenium_local.py"} <= hashes.keys()
            or len(hashes) != len(config["files"]) or sorted(points) != sorted(config["points"])):
        raise ValueError("Sampler points changed. Review the observation inventory before building.")
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def refresh_sampling(stage):
    """Only change staged Worker metadata. Retain the last distinct approved receiver."""
    def read(name):
        return (stage / name).read_bytes()

    version = read("VERSION.txt").decode("utf-8-sig").strip()
    config, sites, pins = (json.loads(read(name)) for name in (CLIENT, SITES, PINS))
    current = sites["worker"]
    if not re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}", version) or version < config["version"]:
        raise ValueError("Invalid or older build version")
    if any(current.get(k) != value for k, value in config.items()) or config["realm"] != "field":
        raise ValueError("Worker and NAS disagree before refresh")
    revision = sampler_revision(read, config)
    pin = version + ":" + hashlib.sha256(read("ambulance_bot/selenium_local.py")).hexdigest()
    if version != config["version"]:
        previous = {k: v for k, v in current.items() if k not in ("previous", "older", "oldest")}
        saved = pins.get("previous", {})
        if "older" in current:
            current["oldest"] = current["older"]
            pins["oldest"] = pins["older"]
        if "previous" in current:
            current["older"] = current["previous"]
            pins["older"] = {k: saved[k] for k in WORKER_KEYS}
        current["previous"] = previous
        pins["previous"] = {**saved, **{k: pins[k] for k in WORKER_KEYS}}
    elif revision != config["revision"] or pins["WORKER"] != pin:
        raise ValueError("Changed observation sources require a new version")
    config.update(version=version, revision=revision, generation="observation-" + version.replace(".", ""))
    current.update(config)
    pins.update(dict.fromkeys(WORKER_KEYS, pin))
    changed = {name: (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
               for name, data in ((CLIENT, config), (SITES, sites), (PINS, pins))}
    verify_sampling(lambda name: changed[name] if name in changed else read(name), version)
    for name, data in changed.items():
        (stage / name).write_bytes(data)


def verify_sampling(read, version):
    """Match the client startup check and NAS admission before releasing a Worker."""
    config = json.loads(read("ambulance_bot/site-observation.json"))
    receiver = json.loads(read("ambulance_bot/shadow-sites.json"))["worker"]
    pins = json.loads(read("ambulance_bot/shadow-pins.json"))
    if (config["version"] != version or config["realm"] != "field" or not config["generation"]
            or any(receiver.get(k) != value for k, value in config.items())):
        raise ValueError("Worker sampler and NAS observation versions must match the release")
    if config["generation"] != "observation-" + version.replace(".", ""):
        raise ValueError("Invalid Worker sampling generation")
    upper = version
    for slot in ("previous", "older", "oldest"):
        if slot not in receiver:
            continue
        previous = receiver[slot]
        if (("previous" not in receiver and slot == "older")
                or (slot == "oldest" and "older" not in receiver)
                or any(k in previous for k in ("previous", "older", "oldest"))
                or previous["realm"] != "field" or previous["version"] >= upper
                or previous["generation"] != "observation-" + previous["version"].replace(".", "")
                or not re.fullmatch(r"[a-f0-9]{64}", previous["revision"])
                or set(previous["approved"]) != set(previous["flows"])
                or set().union(*map(set, previous["approved"].values())) != set(previous["points"])
                or any(not re.fullmatch(re.escape(previous["version"]) + r":[a-f0-9]{64}",
                                        pins.get(slot, {}).get(k, "")) for k in WORKER_KEYS)):
            raise ValueError("Invalid previous Worker handoff")
        upper = previous["version"]
    points = set(config["points"])
    if (not points or len(points) != len(config["points"]) or not config["flows"]
            or set(receiver["approved"]) != set(config["flows"])
            or set().union(*map(set, receiver["approved"].values())) != points):
        raise ValueError("Worker observation coverage mismatch")
    if sampler_revision(read, config) != config["revision"]:
        raise ValueError("Worker sampler revision mismatch")
    pin = version + ":" + hashlib.sha256(read("ambulance_bot/selenium_local.py")).hexdigest()
    for key in WORKER_KEYS:
        if pins.get(key) != pin:
            raise ValueError("Stale Worker evidence pin: " + key)


def verify_release_assets(root, version):
    package = root / "ambulance-return-public-package.zip"
    declared = (root / "ambulance-return-version.txt").read_text("utf-8-sig").strip()
    if declared != version:
        raise ValueError("Published version differs from the release tag")
    checksum = (root / (package.name + ".sha256.txt")).read_text("utf-8-sig").split()
    if checksum != [hashlib.sha256(package.read_bytes()).hexdigest(), package.name]:
        raise ValueError("Release checksum or filename mismatch")
    with zipfile.ZipFile(package) as archive:
        updater = archive.read("WinPython_公務電腦使用包/update_package.ps1")
        if updater != (root / "update_package.ps1").read_bytes():
            raise ValueError("Published updater differs from the packaged updater")
    return package


def main():
    runtime = Path(__file__).resolve().parents[1] / "WinPython_公務電腦使用包"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version")
    parser.add_argument("--template", type=Path, default=runtime / "templates/system_updates.html")
    parser.add_argument("--package", type=Path)
    parser.add_argument("--assets-dir", type=Path, help="Check all four release assets against Git")
    parser.add_argument("--git-ref")
    parser.add_argument("--duty-history", type=Path, default=runtime / "templates/sinposmart_update_history.json")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--refresh-stage", type=Path)
    actions.add_argument("--check-stage", type=Path)
    args = parser.parse_args()
    if args.refresh_stage or args.check_stage:
        stage = args.refresh_stage or args.check_stage
        if args.refresh_stage:
            refresh_sampling(stage)
        verify_sampling(lambda name: (stage / name).read_bytes(),
                        (stage / "VERSION.txt").read_text("utf-8-sig").strip())
        return 0
    version = args.version or (runtime / "VERSION.txt").read_text(encoding="utf-8-sig").strip()
    try:
        if args.template.resolve() == (runtime / "templates/system_updates.html").resolve():
            verify_sampling(lambda name: (runtime / name).read_bytes(), version)
        source = args.template.read_bytes()
        verify_notes(source.decode("utf-8-sig"), version)
        duty_source = args.duty_history.read_bytes()
        duty_version = verify_duty_history(duty_source.decode("utf-8-sig"))
        if args.assets_dir:
            if not args.git_ref:
                raise ValueError("Release assets require a Git reference")
            bundle = verify_release_assets(args.assets_dir, version)
            if args.package and args.package.resolve() != bundle.resolve():
                raise ValueError("Release assets must describe the reviewed ZIP")
            args.package = bundle
        if args.package:
            with zipfile.ZipFile(args.package) as archive:
                if args.git_ref:
                    verify_git_package(runtime.parent, archive, args.git_ref)
                else:
                    verify_release_inventory(archive.namelist())
                prefix = "WinPython_公務電腦使用包/"
                if args.git_ref or prefix + "worker.py" in archive.namelist():
                    verify_sampling(lambda name: archive.read(prefix + name), version)
                if archive.read(prefix + "VERSION.txt").decode("utf-8-sig").strip() != version:
                    raise ValueError("Packaged version does not match release version.")
                if archive.read(prefix + "templates/system_updates.html") != source:
                    raise ValueError("Packaged updates page does not match the reviewed source.")
                if archive.read(prefix + "templates/sinposmart_update_history.json") != duty_source:
                    raise ValueError("Packaged duty update history does not match the reviewed source.")
    except (SyntaxError, ValueError, OSError, KeyError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        print(f"System updates check failed: {error}", file=sys.stderr)
        return 1
    print(f"System updates verified: {version}; duty history: {duty_version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
