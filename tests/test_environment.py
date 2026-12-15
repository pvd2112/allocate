"""Check the worker's receipt against committed inputs and installed metadata."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from allocator import environment, progress


class EnvironmentTests(unittest.TestCase):
    def test_direct_versions_exclude_uninstalled_extras_and_source_urls(self):
        project = {
            "dependencies": [
                "some_pkg[gcs] @ https://example.invalid/private.whl",
                "other>=0.1",
                "absent; platform_system == 'Windows'",
            ]
        }
        installed = [("Some-Pkg", "2.1"), ("Other", "1.5"), ("transitive", "3")]
        self.assertEqual(
            environment.libraries(project, installed), ["some_pkg 2.1", "other 1.5"]
        )
        self.assertEqual(environment.libraries(None, installed), [])

    def test_project_receipt_uses_the_launch_commit_and_actual_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            script = root / "allocator/environment.py"
            script.parent.mkdir()
            script.write_bytes(Path(environment.__file__).read_bytes())

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", repo, *args], text=True
                ).strip()

            repo.mkdir()
            git("init", "-q")
            config = repo / "viper.toml"
            config.write_text('[viper_cloud]\nprovider="gcs"\nbucket="original-bucket"')
            (repo / "pyproject.toml").write_text('[project]\ndependencies=["demo>=1"]')
            git("add", ".")
            identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
            git(*identity, "commit", "-qm", "launch")
            (root / "launch-revision").write_text(git("rev-parse", "HEAD"))
            config.write_text('[viper_cloud]\nprovider="gcs"\nbucket="other-bucket"')
            git(*identity, "commit", "-qam", "new revision")
            config.write_text("malformed")
            cmd = [sys.executable, "-IB", script]
            bucket = "VIPER bucket · gs://original-bucket"
            self.assertEqual(progress.run_setup(cmd, cwd=repo), [bucket])
            subprocess.run(
                [sys.executable, "-m", "venv", "--without-pip", ".venv"],
                cwd=repo,
                check=True,
            )
            site = next((repo / ".venv/lib").glob("python*/site-packages"))
            dist = site / "demo-1.2.dist-info"
            dist.mkdir()
            (dist / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: demo\nVersion: 1.2\n"
            )
            lines = progress.run_setup([*cmd, "--python"], cwd=repo)
            self.assertEqual(lines[0], bucket)
            self.assertIn("Environment ready · 1 package · Python", lines[1])
            self.assertEqual(lines[2], "Libraries · demo 1.2")

            # A restore can change direct dependencies without changing the
            # launch commit that identifies the original recovery bucket.
            restored = site / "restored-2.0.dist-info"
            restored.mkdir()
            (restored / "METADATA").write_text(
                "Metadata-Version: 2.1\nName: restored\nVersion: 2.0\n"
            )
            (repo / "pyproject.toml").write_text(
                '[project]\ndependencies=["restored>=2"]'
            )
            lines = progress.run_setup([*cmd, "--python"], cwd=repo)
            self.assertEqual(lines[0], bucket)
            self.assertEqual(lines[2], "Libraries · restored 2.0")

    def test_unknown_or_invalid_destinations_are_omitted(self):
        from unittest.mock import patch

        for config in (
            {},
            "bad",
            {"provider": "s3", "bucket": "example"},
            {"provider": "gcs", "bucket": "bad\nname"},
        ):
            with patch.object(
                environment, "_manifest", return_value={"viper_cloud": config}
            ):
                self.assertIsNone(environment.viper_bucket(".", "HEAD"))

    def test_setup_and_recovery_share_destination_validation(self):
        remote = {"provider": "gcs", "bucket": "demo-bucket"}
        self.assertEqual(
            environment.viper_settings({"viper_cloud": remote}),
            ("demo-bucket", "viper", "local"),
        )
        for prefix in ("../outside", "/outside", "some//path", "some/./path"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                environment.viper_settings({"viper_cloud": dict(remote, prefix=prefix)})
