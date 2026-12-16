from pathlib import Path
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ReleaseScriptTests(unittest.TestCase):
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
        self.assertLess(workflow.index("verify_system_updates.py"), workflow.index("gh release upload"))
        self.assertIn("--package UPDATE/ambulance-return-public-package.zip", workflow)


if __name__ == "__main__":
    unittest.main()
