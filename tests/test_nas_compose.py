from pathlib import Path
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class NasComposeTests(unittest.TestCase):
    def test_disaster_recorder_mount_includes_nas_shared_folder(self) -> None:
        compose_text = (PROJECT_ROOT / "compose.nas.yml").read_text(encoding="utf-8")

        self.assertIn(
            "source: /volume1/nas/搶救災害硬碟/救災行車紀錄器",
            compose_text,
        )
        self.assertNotIn(
            "source: /volume1/搶救災害硬碟/救災行車紀錄器",
            compose_text,
        )

    def test_nas_worker_prepares_ems_under_an_existing_nas_bind_mount(self) -> None:
        compose_text = (PROJECT_ROOT / "compose.nas.yml").read_text(encoding="utf-8")
        self.assertIn('NAS_RECORD_FOLDERS_ENABLED: "true"', compose_text)
        self.assertIn('EMS_RECORD_ROOT: "/data/ems-records"', compose_text)
        self.assertIn("source: /volume1/nas/救護硬碟/救護密錄器及行車紀錄器", compose_text)
        self.assertIn("target: /data/ems-records", compose_text)
        self.assertIn("create_host_path: false", compose_text)

    def test_nas_package_includes_default_compose_filename(self) -> None:
        build_script = (PROJECT_ROOT / "scripts" / "build_nas_package.ps1").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            'Copy-FileToOutput -Source $compose -RelativePath "compose.yaml"',
            build_script,
        )

    def test_nas_package_includes_shared_static_assets(self) -> None:
        build_script = (PROJECT_ROOT / "scripts" / "build_nas_package.ps1").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            'foreach ($dir in @("ambulance_bot", "templates", "static"))',
            build_script,
        )


if __name__ == "__main__":
    unittest.main()
