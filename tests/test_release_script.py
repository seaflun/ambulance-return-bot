from pathlib import Path
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ReleaseScriptTests(unittest.TestCase):
    def test_release_inventory_rejects_test_residue_and_ambiguous_paths(self):
        from scripts.verify_system_updates import verify_release_inventory
        prefix = "WinPython_公務電腦使用包/"
        valid = ["app.py", "templates/overtime.html", "config.json.example", "ambulance_bot/task_store.py"]
        verify_release_inventory([prefix + name for name in valid])
        for name in ["__pycache__/app.pyc", "worker.bak", "a.PYC", "logs/job.txt", "tmp/probe.html",
                     "portal-audit-duty_work_log_error-test.html", "readback-duty_work_log_error-test.html",
                     "../version.txt", "worker.py.", "a\\b.py", "C:/run.bat", "/app.py", "APP.PY", "app.py"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                verify_release_inventory([prefix + "app.py", prefix + name])
        with self.assertRaises(ValueError):
            verify_release_inventory(["another-root/version.txt"])

    def test_rejects_shadowed_methods_and_invalid_syntax(self):
        from scripts.verify_system_updates import check_python_member
        with self.assertRaisesRegex(ValueError, "duplicate run"):
            check_python_member("worker.py", b"class A:\n def run(self): pass\n def run(self): pass")
        with self.assertRaises(SyntaxError):
            check_python_member("worker.py", b"return 42")
        check_python_member("worker.py", b"class A:\n @property\n def x(self): pass\n @x.setter\n def x(self, value): pass")

    def test_both_release_paths_compare_zip_to_git(self):
        script = (PROJECT_ROOT / "scripts/publish_ambulance_return_release.ps1").read_text(encoding="utf-8")
        workflow = (PROJECT_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("--git-ref $TargetCommitish", script)
        self.assertIn("--git-ref $env:GITHUB_SHA", workflow)

    def test_git_package_rejects_changed_content_and_wrong_manifest(self):
        import hashlib
        import io
        import json
        import zipfile
        from unittest.mock import patch
        from scripts.verify_system_updates import verify_git_package

        prefix = "WinPython_公務電腦使用包/"
        blob = hashlib.sha1(b"blob 3\0ok\n").hexdigest()
        listing = f"100644 blob {blob}\t{prefix}app.py\0".encode()
        for body, files, valid in [(b"ok\r\n", ["app.py"], True), (b"stale", ["app.py"], False),
                                    (b"ok\n", ["extra.py"], False)]:
            with self.subTest(body=body, files=files), zipfile.ZipFile(io.BytesIO(), "w") as archive:
                archive.writestr(prefix+"app.py", body)
                archive.writestr(prefix+"UPDATE_MANIFEST.json", json.dumps(
                    dict(schema_version=1, files=files+["UPDATE_MANIFEST.json"])))
                with patch("subprocess.check_output", return_value=listing):
                    if valid:
                        verify_git_package(PROJECT_ROOT, archive, "a"*40)
                    else:
                        with self.assertRaises(ValueError):
                            verify_git_package(PROJECT_ROOT, archive, "a"*40)

    def test_release_tag_targets_the_current_commit(self) -> None:
        script = (
            PROJECT_ROOT / "scripts" / "publish_ambulance_return_release.ps1"
        ).read_text(encoding="utf-8")

        self.assertIn("[string]$TargetCommitish", script)
        self.assertIn("git -C $project rev-parse HEAD", script)
        self.assertIn("--target $TargetCommitish", script)

    def test_notes_check_precedes_publication_in_both_release_paths(self) -> None:
        script = (PROJECT_ROOT / "scripts" / "publish_ambulance_return_release.ps1").read_text(encoding="utf-8")
        workflow = (PROJECT_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertLess(script.index("verify_system_updates.py"), script.index("gh release create"))
        self.assertIn("--package $zipPath", script)
        self.assertIn('if ($LASTEXITCODE -ne 0)', script)
        self.assertLess(workflow.index("verify_system_updates.py"), workflow.index("gh release create"))
        self.assertNotIn("--clobber", workflow)
        self.assertNotIn("gh release upload", workflow)
        self.assertIn("gh release download", workflow)
        self.assertIn("--assets-dir", workflow)
        self.assertIn("--assets-dir", script)
        self.assertIn("update_package.ps1", workflow)
        self.assertLess(workflow.index("gh release download"), workflow.index("build_public_duty_package"))
        self.assertGreaterEqual(workflow.count("if: steps.published.outputs.exists == 'false'"), 2)

    def test_release_bundle_rejects_missing_stale_and_corrupt_assets(self):
        from scripts.verify_system_updates import verify_release_assets
        from tempfile import TemporaryDirectory
        import hashlib
        import zipfile

        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "ambulance-return-public-package.zip"
            updater = root / "update_package.ps1"
            version = root / "ambulance-return-version.txt"
            checksum = root / (package.name + ".sha256.txt")
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("WinPython_公務電腦使用包/update_package.ps1", b"reviewed")
            digest = hashlib.sha256(package.read_bytes()).hexdigest()
            files = {updater: "reviewed", version: "2026.12.17.0230", checksum: digest + "  " + package.name}
            with self.assertRaises((ValueError, OSError)):
                verify_release_assets(root, files[version])
            for path, data in files.items():
                path.write_bytes(data.encode("utf-8"))
            self.assertEqual(verify_release_assets(root, files[version]), package)
            for path, data in files.items():
                with self.subTest(path=path.name), self.assertRaises(ValueError):
                    path.write_bytes(b"stale")
                    verify_release_assets(root, files[version])
                path.write_bytes(data.encode("utf-8"))
            checksum.write_text("0"*64 + "  " + package.name, encoding="ascii")
            with self.assertRaises(ValueError):
                verify_release_assets(root, files[version])

    def test_private_review_bundle_matches_sender(self):
        import hashlib, subprocess, sys, tempfile
        from pathlib import Path
        from scripts import deploy_overtime_website as deploy
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for name in deploy.RULE_FILES:
                path=root/name
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_bytes(name.encode())
            key,payload=deploy.review_bundle(root,root)
            self.assertEqual(key,hashlib.sha256(b"".join(hashlib.sha256(f.encode()).digest()
                                                         for f in deploy.RULE_FILES)).hexdigest())
            for _ in range(2):
                subprocess.run([sys.executable,"-I","-B","-c",deploy.INSTALL_REVIEW],input=payload,
                               cwd=tmp,check=True)
            for name in deploy.RULE_FILES:
                self.assertEqual((root/key/name).read_bytes(),name.encode())
            (root/deploy.RULE_FILES[0]).write_bytes(b"drift")
            with self.assertRaises(ValueError):
                deploy.review_bundle(root,root/key)

    def test_deploy_idle_requires_fresh_time_and_empty_queues(self):
        import sqlite3
        import time
        from contextlib import closing
        from tempfile import TemporaryDirectory
        from scripts.deploy_overtime_website import idle

        with TemporaryDirectory() as temp, closing(sqlite3.connect(":memory:")) as db:
            path = Path(temp) / "audit.sqlite"
            now = int(time.time())
            db.executescript("CREATE TABLE months(state); CREATE TABLE team(state); "
                             "CREATE TABLE notice_search(state,created); CREATE TABLE notice_images(state,created); "
                             "CREATE TABLE query_worker(id INTEGER PRIMARY KEY,state,updated);")
            def scan():
                snapshot = db.serialize()
                path.write_bytes(snapshot)
                result = idle(path.parent)
                self.assertEqual(path.read_bytes(), snapshot)
                return result
            self.assertFalse(scan())
            for state, delta, expected in [("idle", 0, True), ("waiting", -30, True), ("busy", 0, False),
                                           ("idle", -200, False), ("idle", 3600, False)]:
                db.execute("INSERT OR REPLACE INTO query_worker VALUES(1,?,?)", (state, now+delta))
                self.assertEqual(scan(), expected, (state, delta))
            db.execute("UPDATE query_worker SET state='idle',updated=?", (now,))
            for table, flag in [("months", "running"), ("team", "confirmed"), ("notice_search", "queued"),
                                ("notice_images", "running")]:
                with self.subTest(table=table):
                    db.execute("SAVEPOINT attempt")
                    values = (flag, now) if table.startswith("notice") else (flag,)
                    db.execute(f"INSERT INTO {table} VALUES({','.join('?'*len(values))})", values)
                    self.assertFalse(scan())
                    db.execute("ROLLBACK TO attempt")
                    db.execute("RELEASE attempt")
            self.assertTrue(scan())

    def test_deployment_restores_partial_copies_and_guard_errors(self):
        from scripts import deploy_overtime_website as deploy
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        for failure in ("write", "guard", "busy"):
            with self.subTest(failure=failure), TemporaryDirectory() as directory:
                root = Path(directory)
                package, backup, installed = (root/name for name in ("new", "backup", "installed"))
                names = ("sample", "other", "version")
                for folder in (package, backup, installed):
                    folder.mkdir()
                    for name in names:
                        (folder/name).write_bytes(b"new" if folder == package else b"old")

                def copy(src, dest):
                    if failure == "write" and src == package/"other":
                        dest.write_bytes(b"partial")
                        raise OSError("write interrupted")
                    dest.write_bytes(src.read_bytes())

                def check():
                    if failure == "guard":
                        raise OSError("guard unavailable")
                    return False

                with patch.object(deploy, "checked_copy", side_effect=copy):
                    with self.assertRaises((RuntimeError, OSError)):
                        deploy.install_checked(package, installed, backup, names, check)
                    self.assertEqual([b"old"]*3, [(installed/name).read_bytes() for name in names])
                    deploy.install_checked(package, installed, backup, names[:1], lambda: True)
                    self.assertEqual(b"new", (installed/"sample").read_bytes())


if __name__ == "__main__":
    unittest.main()
