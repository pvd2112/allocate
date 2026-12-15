"""Exercise the worker payload, checkout and recovery without cloud access."""

import base64
import hashlib
import io
import json
import os
import runpy
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from allocator import (
    capacity_advisor,
    config,
    leases,
    preempt,
    recovery,
    restore,
    worker,
)


def git(repo, *args):
    """Use local test repositories and capture Git's output."""
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


class WorkerCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GIT_ALLOW_PROTOCOL": "file",
                    "GIT_CONFIG_GLOBAL": str(self.root / "global"),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                },
            )
        )
        self.repo = self.root / "projects" / "demo"
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Dana O'Neil")
        git(self.repo, "config", "user.email", "dana@example.invalid")
        (self.repo / "file").write_text("committed\n")
        self.config = self.repo / "viper.toml"
        self.config.write_text(
            '[viper_cloud]\nprovider="gcs"\nbucket="original-bucket"'
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "launch")
        self.revision = git(self.repo, "rev-parse", "HEAD")
        (self.root / "launch-revision").write_text(self.revision)
        (self.root / "launch-branch").write_text("main")
        (self.root / "launch-project").write_text("demo")
        self.enterContext(patch.object(preempt, "ROOT", self.root))
        self.enterContext(patch.object(Path, "home", return_value=self.root))

    def _install(self, source):
        """Run the actual remote command in a temporary HOME with synthetic SSH."""
        home = self.root / "worker"
        home.mkdir()
        settings = config.Settings(
            project="demo-project",
            account="host@example.invalid",
            regions=("us-west1",),
            workflow_region="us-west1",
            nat="existing",
        )
        vm = {"name": "allocate-cpu-1-2", "model": "STANDARD"}
        for name, command in (("hostname", "echo " + vm["name"]), ("sudo", "exit 0")):
            path = home / name
            path.write_text("#!/bin/sh\n" + command + "\n")
            path.chmod(0o700)
        archive = worker.package(self.root, source)
        with tarfile.open(archive) as payload:
            self.assertIn("allocator/nat.yaml", payload.getnames())
            self.assertIn("allocator/environment.py", payload.getnames())
            self.assertIn("allocator/config.py", payload.getnames())
            self.assertEqual("source.bundle" in payload.getnames(), source is not None)
            self.assertFalse(
                any(
                    "/.git" in name or "config.toml" in name
                    for name in payload.getnames()
                )
            )
        host = (vm, ["ssh"], ["--", "-a", "-T"])
        with patch.object(worker.progress, "run_setup") as run:
            worker.install(
                host,
                archive,
                source,
                cloud=Mock(settings=settings),
                seed=False,
                match="fallback",
            )
        args = run.call_args.args[0]
        self.assertEqual(args[-3:], ["--", "-a", "-T"])
        command = args[1].removeprefix("--command=")
        self.assertNotIn(settings.account, command)
        with archive.open("rb") as data:
            result = subprocess.run(
                ["bash", "-c", command],
                cwd=home,
                env=dict(
                    os.environ,
                    HOME=str(home),
                    PATH=str(home) + os.pathsep + os.environ["PATH"],
                ),
                stdin=data,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertFalse((home / "tools/allocate/source.bundle").exists())
        self.assertFalse((home / "tools/allocate/recovery.tar.gz").exists())
        with (
            patch.object(Path, "home", return_value=home),
            patch.object(config, "_context", side_effect=AssertionError),
        ):
            nested = config.resolve()
        self.assertEqual(nested.project, settings.project)
        self.assertEqual(nested.account, settings.service_account)
        self.assertEqual(nested.regions, settings.regions)
        self.assertEqual(nested.nat, "existing")
        executable = home / ".local/bin/allocate"
        self.assertEqual(executable.resolve(), home / "tools/allocate/allocator/cli.py")
        self.assertTrue(os.access(executable, os.X_OK))
        return home, result

    def _recovery_client(self):
        """Attach a test worker identity and leave the upload command to the test."""
        client = self.enterContext(patch.object(preempt, "Cloud")).return_value
        account = "worker@example.invalid"
        client.account = client.service_account = account
        client.project = "demo-project"
        values = {
            "instance/service-accounts/default/email": account,
            "project/project-id": client.project,
            "project/numeric-project-id": "123",
            "instance/name": "allocate-cpu-1-2",
            "instance/attributes/allocate-owner": "a" * 32,
            "instance/attributes/allocate-repository": "b" * 32,
        }
        self.enterContext(
            patch.object(
                preempt, "metadata", side_effect=lambda name: (values[name], None)
            )
        )
        self.enterContext(patch("allocator.metadata.read", preempt.metadata))
        self.enterContext(patch.object(preempt, "verify_bucket"))
        return client


class GitWorker(WorkerCase):
    def test_dirty_local_checkout_only_sends_committed_branch(self):
        git(
            self.repo, "remote", "add", "origin", "https://token@host.invalid/user/demo"
        )
        git(self.repo, "switch", "-qc", "work")
        self.config.write_text('bucket="other-bucket"')
        git(self.repo, "commit", "-qam", "different branch")
        (self.repo / "file").write_text("staged")
        git(self.repo, "add", "file")
        (self.repo / "file").write_text("unstaged")
        (self.repo / "private").write_text("local")
        source = worker.prepare("demo", "main", self.root)
        self.assertTrue(source.dirty)
        self.assertEqual(source.origin, "")
        self.assertEqual(source.bucket, "original-bucket")
        self.assertEqual(source.revision, self.revision)
        self.assertEqual(
            git(self.root, "bundle", "list-heads", source.bundle),
            self.revision + " refs/heads/main",
        )
        copy = self.root / "copy"
        git(self.root, "clone", "-q", "-b", "main", source.bundle, copy)
        self.assertEqual((copy / "file").read_text(), "committed\n")
        self.assertFalse((copy / "private").exists())
        self.assertNotIn("token", git(copy, "config", "--local", "--list"))

    def test_private_remote_resolves_locally_and_pins_branch(self):
        url = "git@git.example.invalid:team/demo.git"
        git(self.root, "config", "--global", f"url.{self.repo.as_uri()}.insteadOf", url)
        source = worker.prepare(url, None, self.root)
        self.assertEqual(
            (source.name, source.branch, source.origin), ("demo", "main", url)
        )
        self.assertEqual(source.revision, self.revision)
        self.assertFalse(source.dirty)
        self.assertTrue(source.bundle.is_file())

    def test_rejects_unsafe_url_tag_and_ambiguous_name(self):
        for value in (
            "https://token@git.invalid/demo",
            "https://git.invalid/demo?auth=token",
            "ssh://git:password@host.invalid/repo",
            "ext::command",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                worker.checkout(value)
        for value in (
            "ssh://git@git.invalid:2222/a/repo.git",
            "https://git.invalid/a/repo",
        ):
            self.assertEqual(worker.checkout(value), value)
        (self.root / "Developer/demo/.git").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Several checkouts"):
            worker.checkout("demo")
        with self.assertRaisesRegex(ValueError, "Invalid project branch"):
            worker.prepare(self.repo, "--help", self.root)
        git(self.repo, "tag", "version")
        with self.assertRaisesRegex(ValueError, "branch"):
            worker.prepare(self.repo, "version", self.root)

    def test_shell_installs_git_identity_with_pinned_commit(self):
        url = "git@host.invalid:team/demo.git"
        git(self.repo, "remote", "add", "origin", url)
        source = worker.prepare(self.repo, None, self.root)
        home, result = self._install(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        repo = home / "projects/demo"
        self.assertEqual(git(repo, "rev-parse", "HEAD"), source.revision)
        self.assertEqual(git(repo, "config", "--local", "user.name"), "Dana O'Neil")
        self.assertEqual(
            git(repo, "config", "--local", "user.email"), "dana@example.invalid"
        )
        self.assertEqual(git(repo, "remote", "get-url", "origin"), url)
        self.assertIn("VIPER bucket · gs://original-bucket", result.stdout)

    def test_shell_rejects_revision_mismatch_before_setup(self):
        from dataclasses import replace

        source = worker.prepare(self.repo, None, self.root)
        home, result = self._install(replace(source, revision="0" * 40))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("differs", result.stderr)
        self.assertFalse((home / "tools/allocate/launch-revision").exists())

    def test_bare_worker_has_the_same_nested_context(self):
        home, result = self._install(None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((home / "tools/allocate/launch-project").read_text(), "\n")
        self.assertFalse((home / "projects").exists())
        page = subprocess.check_output(
            [home / ".local/bin/allocate", "help", "restore"],
            cwd=home,
            env=dict(os.environ, HOME=str(home)),
            text=True,
        )
        self.assertIn("allocate restore --list", page)

    def test_preemption_and_manual_save_target_the_launch_commit(self):
        self.config.write_text('[viper_cloud]\nprovider="gcs"\nbucket="changed-bucket"')
        git(self.repo, "commit", "-qam", "changed")
        git(self.repo, "replace", self.revision, "HEAD")
        with patch.object(preempt, "backup", return_value="saved") as backup:
            self.assertEqual(preempt.save_here(), "saved")
            with redirect_stdout(io.StringIO()):
                preempt.rescue("demo")
            self.assertEqual(backup.call_count, 2)
            for call in backup.call_args_list:
                self.assertEqual(
                    call.args, (self.repo, self.revision, "original-bucket")
                )

    def test_absent_destination_allows_only_clean_unchanged_checkout(self):
        git(self.repo, "rm", "-q", "viper.toml")
        git(self.repo, "commit", "-qm", "local")
        revision = git(self.repo, "rev-parse", "HEAD")
        (self.root / "launch-revision").write_text(revision)
        self.assertEqual(preempt.save_here(), "skipped · clean checkout")
        (self.repo / "local").touch()
        with self.assertRaisesRegex(ValueError, "--no-save"):
            preempt.save_here()
        (self.repo / "local").unlink()
        (self.repo / ".viper").mkdir()
        with self.assertRaisesRegex(ValueError, "--no-save"):
            preempt.save_here()

    def test_snapshot_collects_tracked_changes_and_valid_pointers_only(self):
        (self.repo / "file").write_text("edited\n")
        (self.repo / "private").touch()
        pointers = self.repo / ".viper/pointers/versions"
        pointers.mkdir(parents=True)
        good = "a" * 64 + ".sha256"
        (pointers / good).write_text("b" * 64 + "\n")
        (pointers / ("c" * 64 + ".sha256")).symlink_to(pointers / good)
        (pointers / ("d" * 64 + ".sha256")).write_text("invalid")
        archive = recovery.snapshot(self.repo, self.revision, self.root)
        with tarfile.open(archive) as data:
            self.assertEqual(
                set(data.getnames()),
                {
                    "revision.json",
                    "tracked.patch",
                    f".viper/pointers/versions/{good}",
                },
            )
            self.assertIn(b"+edited", data.extractfile("tracked.patch").read())

    def test_new_publication_during_backup_invalidates_save(self):
        def backup(*args, **kwargs):
            op = self.repo / ".viper/publications/new/operation.json"
            op.parent.mkdir(parents=True)
            op.write_text("{}")
            return "saved"

        with (
            patch.object(preempt, "backup", side_effect=backup),
            patch.object(preempt, "publications", return_value=""),
            self.assertRaisesRegex(RuntimeError, "changed during save"),
        ):
            preempt.save_project("demo")

    def test_backup_checks_identity_and_upload_integrity(self):
        client = self._recovery_client()
        original = subprocess.run
        uploads = []
        checksum = {}

        def dispatch(args, **kwargs):
            if args[0] == "git":
                return original(args, **kwargs)
            uploads.append(args)
            checksum["md5Hash"] = base64.b64encode(
                hashlib.md5(args[-2].read_bytes(), usedforsecurity=False).digest()
            ).decode()
            return subprocess.CompletedProcess(args, 0)

        client.call.return_value = checksum
        self.enterContext(patch.object(preempt.subprocess, "run", side_effect=dispatch))
        self.assertIn("preview · 0 tracked", preempt.save_here(dry_run=True))
        self.assertEqual(uploads, [])
        message = preempt.save_here()
        self.assertEqual(len(uploads), 1)
        key = uploads[0][-1].removeprefix("gs://original-bucket/")
        self.assertTrue(
            key.startswith(f"allocate/recovery/{'a' * 32}/{'b' * 32}/{self.revision}/")
        )
        self.assertIn(restore.recovery_id(key), message)
        self.assertIn("gs://original-bucket", message)
        self.assertNotIn(key, message)
        self.assertIn("--project=demo-project", uploads[0])
        self.assertIn("--account=" + client.service_account, uploads[0])
        self.assertIn("--if-generation-match=0", uploads[0])
        client.account = "other@example.invalid"
        with self.assertRaisesRegex(RuntimeError, "attached service account"):
            preempt.save_here()
        self.assertEqual(len(uploads), 1)

    def test_upload_reports_only_known_permission_denials(self):
        client = self._recovery_client()
        original = subprocess.run

        def dispatch(args, **kwargs):
            if args[0] == "git":
                return original(args, **kwargs)
            self.assertEqual(args[:3], ["gcloud", "storage", "cp"])
            return subprocess.CompletedProcess(
                args, 1, stderr=b"secret\xff\n" + detail.encode()
            )

        self.enterContext(patch.object(preempt.subprocess, "run", side_effect=dispatch))
        for detail, permission in (
            ("does not have storage.objects.list access", "storage.objects.list"),
            ("Permission 'storage.objects.create' denied", "storage.objects.create"),
            ("Permission 'storage.objects.get' denied", "storage.objects.get"),
            ("Permission 'storage.objects.delete' denied", None),
            ("storage.objects.list succeeded, then network failed", None),
        ):
            with self.subTest(detail=detail):
                with self.assertRaises(RuntimeError) as error:
                    preempt.save_here()
                message = str(error.exception)
                self.assertNotIn("secret", message)
                self.assertIn("gs://original-bucket", message)
                if permission:
                    self.assertIn(
                        f"grant {permission} to {client.service_account}", message
                    )
                else:
                    self.assertNotIn("storage.objects.", message)
                    self.assertIn("allocate doctor viper", message)


class Workers(unittest.TestCase):
    def test_spot_notice_is_independent_of_machine_and_project(self):
        for kind, model in (
            ("cpu", "SPOT"),
            ("gpu", "SPOT"),
            ("cpu", "STANDARD"),
            ("gpu", "FLEX_START"),
        ):
            req = capacity_advisor.Request(kind, model, 3600)
            body = leases.insert_body(
                req,
                "vm",
                "lease",
                "zone",
                "subnet",
                service_account="worker@example.invalid",
                owner="f" * 32,
            )
            self.assertEqual(
                body["scheduling"].get("preemptionNoticeDuration"),
                {"seconds": "120"} if model == "SPOT" else None,
            )
        with patch.object(
            preempt, "metadata", side_effect=[("FALSE", "a"), ("TRUE", "b")]
        ) as read:
            preempt.wait()
            self.assertIn("last_etag=a", read.call_args.args[0])

    def test_cpu_fallback_and_gpu_image_boundaries(self):
        cloud = Mock(project="demo-project")
        source = worker.Source("demo", "main", "a" * 40, "", Path("source.bundle"), {})
        self.assertEqual(
            worker.select_image(cloud, "gpu", "auto", source), (None, "", None)
        )
        image, rev, details = worker.select_image(cloud, "cpu", "auto", source)
        self.assertEqual((image, rev, details["match"]), (None, "", "fallback"))
        self.assertEqual(details["revision"], source.revision)
        for kind, choice in (
            ("cpu", "cuda"),
            ("gpu", "demo"),
            ("gpu", "ubuntu"),
            ("cpu", "demo"),
        ):
            with self.assertRaises(ValueError):
                worker.select_image(cloud, kind, choice, source)
        cloud.call.assert_not_called()

    def test_plan_status_and_image_without_admission(self):
        row = {
            "zone": "us-east4-a",
            "source": "standard",
            "obtainability": None,
            "estimated_spot_seconds": None,
            "network": {"create": False},
        }
        for kind, ranked, as_json in (("cpu", [row], False), ("gpu", [], True)):
            report = {
                "machine": "demo",
                "model": "STANDARD",
                "project": "demo-project",
                "seconds": 3600,
                "ranked": ranked,
                "excluded": {"us-west1": "quota"},
            }
            args = SimpleNamespace(
                kind=kind,
                model="STANDARD",
                duration=3600,
                region=None,
                nat="existing",
                machine=None,
                project=None,
                image="auto",
                plan=True,
                json=as_json,
            )
            with (
                patch.object(capacity_advisor, "plan", return_value=report),
                patch.object(leases, "admit", side_effect=AssertionError),
                patch.object(worker, "package", side_effect=AssertionError),
                redirect_stdout(io.StringIO()) as output,
            ):
                launch = runpy.run_path(str(worker.ROOT / "allocator/cli.py"))["launch"]
                if ranked:
                    launch(args, Mock(), None)
                    self.assertIn("us-east4-a", output.getvalue())
                    self.assertIn("quota", output.getvalue())
                else:
                    with self.assertRaises(SystemExit) as error:
                        launch(args, Mock(), None)
                    self.assertEqual(error.exception.code, 1)
                    self.assertEqual(
                        json.loads(output.getvalue())["image"], leases.IMAGES[kind]
                    )

    def test_bare_worker_and_remote_identity(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(preempt, "ROOT", Path(tmp)),
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.object(preempt, "metadata", return_value=("11", None)),
        ):
            (Path(tmp) / "launch-project").write_text("\n")
            self.assertEqual(
                preempt.save_here(instance_id="11"), "skipped · no project"
            )
            with self.assertRaisesRegex(RuntimeError, "identity changed"):
                preempt.save_here(instance_id="12")
