"""Run the printed examples through allocate's entry point with isolated services."""

import io
import json
import runpy
import shlex
import signal
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from allocator import __version__, lifecycle, onboarding, restore
from allocator.config import Settings
from allocator.examples import EXAMPLES
from allocator.worker import Source

CLI = Path(__file__).resolve().parents[1] / "allocator/cli.py"
FAMILY = "allocate-demo-cpu"
VALUES = {
    "SAVE_ID": "70c85efa29ad",
    "VM_NAME": "allocate-gpu-1700000000-12",
    "IMAGE_NAME": FAMILY + "-" + "a" * 16,
}
REPO = Path("/projects/demo")
REVISION = "a" * 40


class ExampleInvocations(unittest.TestCase):
    """Invoke the displayed commands and verify their effects at service boundaries."""

    def setUp(self):
        """Replace external I/O while keeping parsing, validation and dispatch real."""
        for target in (
            "subprocess.Popen",
            "os.execv",
            "urllib.request.urlopen",
            "socket.create_connection",
        ):
            self.enterContext(patch(target, side_effect=AssertionError(target)))
        self.enterContext(patch("os.umask"))
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.effects = {}

        def stub(path, result=None):
            mock = self.enterContext(
                patch("allocator." + path, autospec=True, return_value=result)
            )
            self.effects[path] = mock
            return mock

        self.settings = Settings(project="research-lab", account="user@example.org")
        self.client = self.enterContext(patch("allocator.cloud.Cloud", autospec=True))
        self.cloud = self.client.return_value
        self.cloud.account = self.settings.account
        self.cloud.service_account = self.settings.service_account
        self.cloud.project = self.settings.project
        self.cloud.settings = self.settings
        self.cloud.workflow = "test-workflow"
        self.cloud.wait.return_value = {}
        stub("config.resolve", self.settings)
        stub("onboarding.repository", REPO)
        # Keep the actual command renderers, including their JSON output.
        stub("onboarding.run").side_effect = onboarding.run
        self.enterContext(patch.object(onboarding, "Cloud", return_value=self.cloud))
        for probe in (
            "git_access.inspect",
            "gcp_setup.initialize",
            "onboarding._network",
            "onboarding._image",
            "onboarding._remember",
            "viper_setup.initialize",
            "viper_setup.inspect",
        ):
            stub(probe, [])
        stub("network.ready", False)
        stub("network.setup", True)
        stub("lifecycle.local_name")
        for name in ("status", "time_left", "cost"):
            handler = getattr(lifecycle, name)
            stub("lifecycle." + name).side_effect = handler
        stub("lifecycle.local", {})
        stub(
            "lifecycle.inventory",
            [
                {"name": name, "zone": "us-east4-a", "status": "PENDING"}
                for name in ("allocate-cpu-1700000000-42", VALUES["VM_NAME"])
            ],
        )
        for target in (
            "save",
            "manage",
            "refresh",
            "connection",
            "connect",
        ):
            stub("lifecycle." + target)
        stub(
            "network.inventory",
            [
                {
                    "create": False,
                    "managed": False,
                    "region": "asia-east1",
                    "nat": "shared",
                    "router": "router",
                    "workers": [],
                }
            ],
        )
        stub("iap.setup")
        stub("iap.verify")
        stub("pricing.compare", {"machine": "test", "usd_per_hour": {}})
        stub(
            "project.selection",
            {
                "project": "demo",
                "revision": REVISION,
                "image": "Ubuntu",
                "match": "fallback",
                "reason": "No cache",
                "link": None,
            },
        )
        stub("project.build")
        image = {
            "name": VALUES["IMAGE_NAME"],
            "family": FAMILY,
            "id": "1",
            "creationTimestamp": "2026-01-01",
            "status": "READY",
            "labels": {"managed-by": "allocate", "verified": "yes"},
        }
        stub(
            "project.inventory",
            [dict(image, id="2", name=FAMILY + "-" + "b" * 16), image],
        )
        self.source = Source(
            name="demo",
            branch="main",
            revision=REVISION,
            origin="",
            bundle=REPO / "source.bundle",
            manifests={
                "pyproject.toml": b'[project]\nname = "demo"\n',
                "uv.lock": b"version = 1",
                ".python-version": b"3.13",
            },
        )
        stub("worker.prepare", self.source)
        self.restored = replace(self.source, recovery=REPO / "recovery.tar.gz")
        stub("restore.run").side_effect = restore.run
        self.saved = {"id": VALUES["SAVE_ID"], "head": "b" * 40, "base": REVISION}
        stub(
            "restore.discover",
            [
                dict(
                    self.saved,
                    compatible=True,
                    saved="2026-01-01T10:00:00Z",
                    worker=VALUES["VM_NAME"],
                    uri="gs://demo/save",
                )
            ],
        )
        stub("restore._download", self.restored.recovery)
        stub("recovery.apply", dict(self.saved, changes=1, pointers=2))
        stub("restore.prepare", (self.restored, self.saved))
        stub("worker.package")
        stub("worker.install", [])
        net = {"create": False, "subnet": "default", "nat": "shared"}
        zone = {
            "zone": "us-east4-a",
            "network": net,
            "source": "test",
            "obtainability": None,
            "estimated_spot_seconds": None,
        }
        base = {
            "project": "test",
            "machine": "test",
            "model": "STANDARD",
            "seconds": 3600,
        }
        stub("capacity_advisor.plan").side_effect = lambda *_: dict(
            base, ranked=[zone], excluded={}
        )
        stub(
            "leases.admit",
            dict(
                base,
                name=VALUES["VM_NAME"],
                zone=zone["zone"],
                status="allocated",
                deadline=1700000000,
                image="test",
                id="1",
                disk_id="2",
                lease="test",
                owner="a" * 32,
                attempts=[],
                network=net,
            ),
        )
        stub("leases.release").side_effect = AssertionError("unexpected rollback")

    def check_route(self, words):
        """Validate the route, forwarded options and which operations may mutate."""
        command = words[0]
        if command == "--version":
            self.client.assert_not_called()
            self.effects["config.resolve"].assert_not_called()
            return
        self.effects["config.resolve"].assert_called_once_with(
            gcp_project=words[words.index("--gcp-project") + 1]
            if "--gcp-project" in words
            else None,
            repository=None if "--bare" in words else REPO,
            discover=words[:2] != ["doctor", "git"],
        )
        if command in ("init", "doctor"):
            self.client.assert_not_called()
            onboarding = self.effects["onboarding.run"]
            onboarding.assert_called_once()
            args, settings, repo = onboarding.call_args.args
            self.assertIs(settings, self.settings)
            self.assertEqual(repo, REPO)
            self.assertEqual(args.kind, command)
            for name in ("admin", "plan", "viper", "non_interactive", "json", "push"):
                self.assertEqual(
                    getattr(args, name, False), "--" + name.replace("_", "-") in words
                )
            if command == "doctor":
                self.assertEqual(
                    args.section,
                    words[1]
                    if len(words) > 1 and not words[1].startswith("-")
                    else None,
                )
            return
        self.client.assert_called_once_with(self.settings)
        if command in ("cpu", "gpu"):
            self.effects["capacity_advisor.plan"].assert_called_once()
            req = self.effects["capacity_advisor.plan"].call_args.args[1]
            self.assertEqual(req.kind, command)
            self.assertEqual(req.nat, "existing" if "--nat" in words else "ephemeral")
            if "--region" in words:
                self.assertEqual(req.region, words[words.index("--region") + 1])
            for flag, model in (
                ("--spot", "SPOT"),
                ("--standard", "STANDARD"),
                ("--flex", "FLEX_START"),
            ):
                if flag in words:
                    self.assertEqual(req.model, model)
            if "--machine" in words:
                self.assertEqual(req.machine, words[words.index("--machine") + 1])
            for target in (
                "leases.admit",
                "worker.install",
                "worker.package",
                "lifecycle.connect",
            ):
                self.assertEqual(
                    self.effects[target].call_count, int("--plan" not in words)
                )
            source = None if "--bare" in words else self.source
            restore = self.effects["restore.prepare"]
            if "--restore" in words:
                restore.assert_called_once_with(
                    self.cloud,
                    self.source,
                    self.effects["worker.prepare"].call_args.args[2],
                    VALUES["SAVE_ID"] if VALUES["SAVE_ID"] in words else "latest",
                )
                source = self.restored
            else:
                restore.assert_not_called()
            if "--plan" in words:
                self.effects["iap.setup"].assert_not_called()
                self.effects["iap.verify"].assert_not_called()
            else:
                install = self.effects["worker.install"].call_args
                self.assertIs(install.kwargs["cloud"], self.cloud)
                self.assertEqual(install.kwargs["verbose"], "--verbose" in words)
                self.assertIs(install.args[2], source)
                self.assertIs(self.effects["worker.package"].call_args.args[1], source)
            prepare = self.effects["worker.prepare"]
            if "--bare" in words:
                prepare.assert_not_called()
                self.effects["onboarding.repository"].assert_not_called()
            else:
                prepare.assert_called_once()
                self.assertEqual(
                    prepare.call_args.args[:2],
                    (
                        "." if "." in words else str(REPO),
                        "main" if "--branch" in words else None,
                    ),
                )
        elif command == "restore":
            run = self.effects["restore.run"]
            run.assert_called_once()
            cloud, repo, args = run.call_args.args
            self.assertIs(cloud, self.cloud)
            self.assertEqual(repo, REPO)
            self.assertEqual(
                args.selector,
                VALUES["SAVE_ID"] if VALUES["SAVE_ID"] in words else "latest",
            )
            self.assertEqual(args.list, "--list" in words)
            self.assertEqual(args.plan, "--plan" in words)
            self.assertEqual(args.json, "--json" in words)
            self.effects["leases.admit"].assert_not_called()
        elif command == "save":
            self.effects["lifecycle.save"].assert_called_once_with(
                [arg for arg in words[1:] if arg != "--plan"],
                dry_run="--plan" in words,
                cloud=self.cloud,
            )
        elif command in ("status", "time", "cost"):
            action = "time_left" if command == "time" else command
            targets = [word for word in words[1:] if word != "--json"]
            seconds = None
            if "--duration" in targets:
                index = targets.index("--duration")
                duration = targets[index + 1]
                seconds = (
                    int(duration[:-1]) * {"m": 60, "h": 3600, "d": 86400}[duration[-1]]
                )
                del targets[index : index + 2]
            self.effects["lifecycle." + action].assert_called_once_with(
                self.cloud,
                targets,
                *([seconds] if command == "cost" else []),
                **({"as_json": True} if "--json" in words else {}),
            )
        elif command in ("start", "stop", "release"):
            self.effects["lifecycle.manage"].assert_called_once_with(
                self.cloud, command, words[1], no_save="--no-save" in words
            )
        elif command == "image":
            if words[1:2] in (["build"], ["update"]):
                self.effects["project.build"].assert_called_once()
                self.assertEqual(
                    self.effects["project.build"].call_args.kwargs["preview"],
                    "--plan" in words,
                )
            elif words[1:3] == ["inspect", "."]:
                self.effects["project.selection"].assert_called_once()
            else:
                self.assertTrue(self.effects["project.inventory"].called)
            if "." in words:
                prepare = self.effects["worker.prepare"]
                prepare.assert_called_once()
                self.assertFalse(prepare.call_args.kwargs["bundle"])
        elif command == "nat":
            if words[1:2] == ["setup"]:
                if "--plan" in words:
                    self.effects["network.ready"].assert_called_once_with(self.cloud)
                    self.effects["network.setup"].assert_not_called()
                else:
                    self.effects["network.setup"].assert_called_once_with(self.cloud)
            else:
                self.effects["network.inventory"].assert_called_once_with(
                    self.cloud,
                    words[2] if words[1:2] == ["inspect"] else None,
                )
        elif command == "spot":
            self.effects["pricing.compare"].assert_called_once_with(
                self.cloud,
                words[1],
                words[words.index("--region") + 1] if "--region" in words else None,
                "--refresh" in words,
            )
        elif command == "ssh":
            self.effects["lifecycle.refresh"].assert_called_once_with(
                self.cloud, words[1], words[2] if len(words) > 2 else None
            )
        else:
            self.fail(f"Missing dispatch check for {command}")
        if "--apply" in words:
            self.cloud.call.assert_called_once_with(
                "/global/images/" + VALUES["IMAGE_NAME"], "DELETE"
            )
        else:
            self.cloud.call.assert_not_called()

    def test_restore_before_image_selection_and_admission(self):
        """Previews and launch receipts name the exact save sent to the installer."""
        for plan in (False, True):
            for as_json in (False, True):
                words = ["cpu", "--restore", VALUES["SAVE_ID"]]
                if plan:
                    words.append("--plan")
                if as_json:
                    words.append("--json")
                with (
                    self.subTest(words=words),
                    patch.object(sys, "argv", [str(CLI), *words]),
                    patch(
                        "allocator.worker.select_image", return_value=(None, "", None)
                    ) as select,
                    redirect_stdout(io.StringIO()) as out,
                    redirect_stderr(io.StringIO()),
                ):
                    runpy.run_path(str(CLI), run_name="__main__")
                    self.assertIs(select.call_args.args[3], self.restored)
                    if as_json:
                        self.assertEqual(
                            json.loads(out.getvalue())["restore"], self.saved
                        )
                    else:
                        self.assertIn(VALUES["SAVE_ID"], out.getvalue())
                        self.assertIn("HEAD " + self.saved["head"][:12], out.getvalue())

    def test_failed_restore_prevents_launch(self):
        """Reject incompatible saves before selecting an image or allocating compute."""
        self.effects["restore.prepare"].side_effect = ValueError("Incompatible save")
        with (
            patch.object(
                sys, "argv", [str(CLI), "gpu", "--duration", "1h", "--restore"]
            ),
            patch("allocator.worker.select_image", side_effect=AssertionError),
            redirect_stdout(io.StringIO()) as out,
            self.assertRaisesRegex(SystemExit, "Incompatible save"),
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        self.assertEqual(out.getvalue(), "")
        self.effects["leases.admit"].assert_not_called()
        self.effects["worker.package"].assert_not_called()

    def test_cache_policy_reaches_installer_and_receipt(self):
        """Implicit and explicit checkouts receive the same image decision."""
        for match in ("compatible", "exact", "fallback"):
            details = {
                "match": match,
                "revision": REVISION,
                "reason": "test",
                "link": None if match == "fallback" else "image",
            }
            self.effects["project.selection"].return_value = details
            for target in ([], ["."]):
                with (
                    self.subTest(match=match, target=target),
                    patch.object(
                        sys,
                        "argv",
                        [str(CLI), "cpu", *target, "--branch", "main", "--json"],
                    ),
                    redirect_stdout(io.StringIO()) as out,
                    redirect_stderr(io.StringIO()),
                ):
                    runpy.run_path(str(CLI), run_name="__main__")
                    result = json.loads(out.getvalue())
                    self.assertEqual(result["image_selection"], details)
                    self.assertEqual(result["revision"], REVISION)
                    install = self.effects["worker.install"].call_args
                    self.assertEqual(install.kwargs["match"], match)
                    self.assertEqual(install.kwargs["seed"], match != "fallback")

    def test_launch_outside_git_uses_bare_worker(self):
        """A missing checkout never creates an implicit project."""
        self.effects["onboarding.repository"].return_value = None
        for kind in ("cpu", "gpu"):
            with (
                self.subTest(kind=kind),
                patch.object(
                    sys, "argv", [str(CLI), kind, "--duration", "2h", "--json"]
                ),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()),
            ):
                runpy.run_path(str(CLI), run_name="__main__")
                self.effects["worker.prepare"].assert_not_called()
                self.assertIsNone(self.effects["worker.install"].call_args.args[2])
                self.assertNotIn("code_project", json.loads(out.getvalue()))

    def test_reject_conflicting_source_before_account_lookup(self):
        """An explicit repository or branch cannot accompany a bare launch."""
        for kind in ("cpu", "gpu"):
            for option in (["."], ["--branch", "main"], ["--project", "."]):
                with (
                    self.subTest(kind=kind, option=option),
                    patch.object(
                        sys,
                        "argv",
                        [str(CLI), kind, "--bare", *option, "--duration", "2h"],
                    ),
                    redirect_stderr(io.StringIO()) as err,
                    self.assertRaises(SystemExit) as stop,
                ):
                    runpy.run_path(str(CLI), run_name="__main__")
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("--bare", err.getvalue())
                self.effects["config.resolve"].assert_not_called()
                self.client.assert_not_called()

    def test_gpu_uses_configured_defaults_before_cli_overrides(self):
        """The same launch accepts inferred settings and explicit replacements."""
        self.settings.gpu.update(duration="2h", spot=False)
        for options, seconds, model in (
            ([], 7200, "STANDARD"),
            (["--spot", "--duration", "1h"], 3600, "SPOT"),
        ):
            with (
                self.subTest(options=options),
                patch.object(
                    sys, "argv", [str(CLI), "gpu", *options, "--plan", "--json"]
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                runpy.run_path(str(CLI), run_name="__main__")
            req = self.effects["capacity_advisor.plan"].call_args.args[1]
            self.assertEqual((req.seconds, req.model), (seconds, model))
            self.effects["leases.admit"].assert_not_called()

    def test_dirty_checkout_reports_selected_commit(self):
        """Local edits remain visible in diagnostics and stay outside the launch revision."""
        self.effects["worker.prepare"].return_value = replace(self.source, dirty=True)
        with (
            patch.object(sys, "argv", [str(CLI), "cpu", "--json"]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        report = json.loads(out.getvalue())
        self.assertTrue(report["dirty"])
        self.assertEqual(report["revision"], REVISION)
        self.assertIn("excluded", err.getvalue())
        self.assertEqual(
            self.effects["worker.install"].call_args.args[2].revision, REVISION
        )

    def test_setup_signals_restore_handlers_and_allow_one_rollback(self):
        """Restore every signal handler even when cancellation repeats during rollback."""
        setup_lease = runpy.run_path(str(CLI))["setup_lease"]
        signals = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
        previous = {sig: signal.getsignal(sig) for sig in signals}
        release = self.effects["leases.release"]
        args = (self.cloud, None, {})

        def interrupt(sig):
            signal.getsignal(sig)(sig, None)

        with setup_lease(*args):
            pass
        release.assert_not_called()
        self.assertEqual({sig: signal.getsignal(sig) for sig in signals}, previous)

        for sig in signals:
            release.reset_mock()
            release.side_effect = lambda *_: interrupt(signal.SIGTERM)
            with (
                self.subTest(sig=sig),
                self.assertRaises(SystemExit) as stop,
                setup_lease(*args),
            ):
                interrupt(sig)
            self.assertEqual(stop.exception.code, 128 + sig)
            release.assert_called_once_with(self.cloud, VALUES["VM_NAME"])
            self.assertEqual({sig: signal.getsignal(sig) for sig in signals}, previous)

    def test_termination_as_setup_failure_unwinds_still_cleans_up(self):
        """Preserve rollback if termination races with an installer failure."""
        setup_lease = runpy.run_path(str(CLI))["setup_lease"]
        release = self.effects["leases.release"]
        release.side_effect = None
        error = RuntimeError("installation failed")
        sent = False

        def terminate(frame, event, arg):
            nonlocal sent
            if (
                not sent
                and frame.f_code is setup_lease.__wrapped__.__code__
                and event == "line"
                and sys.exception() is error
            ):
                sent = True
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, frame)
            return terminate

        previous = sys.gettrace()
        try:
            sys.settrace(terminate)
            with (
                self.assertRaises((RuntimeError, SystemExit)),
                setup_lease(self.cloud, None, {}),
            ):
                raise error
        finally:
            sys.settrace(previous)
        self.assertTrue(sent)
        release.assert_called_once_with(self.cloud, VALUES["VM_NAME"])

    def test_signal_during_admission_releases_before_setup(self):
        """Release an admitted lease even if cancellation arrived before the result."""
        admit = self.effects["leases.admit"]
        release = self.effects["leases.release"]
        release.side_effect = None

        def interrupted(*args, **kwargs):
            # The VM exists but the caller has yet to receive its lease.
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return admit.return_value

        admit.side_effect = interrupted
        with (
            patch.object(sys, "argv", [str(CLI), "cpu", "--json"]),
            redirect_stdout(io.StringIO()) as out,
            self.assertRaises(SystemExit) as stop,
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        self.assertEqual(stop.exception.code, 143)
        self.assertEqual(out.getvalue(), "")
        release.assert_called_once_with(self.cloud, VALUES["VM_NAME"])
        self.effects["worker.install"].assert_not_called()

    def test_setup_failure_rolls_back_before_receipt(self):
        """An installation failure releases the admitted VM exactly once."""
        self.effects["leases.release"].side_effect = None
        self.effects["worker.install"].side_effect = RuntimeError("bootstrap failed")
        with (
            patch.object(sys, "argv", [str(CLI), "cpu", ".", "ubuntu", "--json"]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as stop,
        ):
            runpy.run_path(str(CLI), run_name="__main__")
        self.effects["leases.release"].assert_called_once_with(
            self.cloud, VALUES["VM_NAME"]
        )
        self.effects["lifecycle.connect"].assert_not_called()
        self.assertEqual(stop.exception.code, 1)
        self.assertEqual(json.loads(out.getvalue()), {"error": "bootstrap failed"})

    def test_empty_and_missing_monitor_targets(self):
        """An empty inventory succeeds. An explicit missing worker fails clearly."""
        self.effects["lifecycle.inventory"].return_value = []
        for command in ("status", "cost", "time"):
            for targets in ([], ["gpu"]):
                with (
                    self.subTest(command=command, targets=targets),
                    patch.object(
                        sys, "argv", ["allocate", command, *targets, "--json"]
                    ),
                    redirect_stdout(io.StringIO()) as out,
                    redirect_stderr(io.StringIO()),
                ):
                    if targets:
                        with self.assertRaises(SystemExit) as stop:
                            runpy.run_path(str(CLI), run_name="__main__")
                        self.assertEqual(stop.exception.code, 1)
                        self.assertIn("gpu", json.loads(out.getvalue())["error"])
                    else:
                        runpy.run_path(str(CLI), run_name="__main__")
                        self.assertEqual(json.loads(out.getvalue()), [])

    def test_every_printed_invocation(self):
        """Exercise every distinct printed example through the executable CLI."""
        for command in sorted({cmd for rows in EXAMPLES.values() for cmd, _ in rows}):
            words = [VALUES.get(token, token) for token in shlex.split(command)]
            for mock in [self.client, *self.effects.values()]:
                mock.reset_mock()
            out, err = io.StringIO(), io.StringIO()
            with (
                self.subTest(command=command),
                patch.object(sys, "argv", ["allocate", *words]),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                try:
                    runpy.run_path(str(CLI), run_name="__main__")
                except SystemExit as stop:
                    self.assertEqual(stop.code, 0, err.getvalue())
                self.check_route(words)
                if "--json" in words:
                    result = json.loads(out.getvalue())
                    self.assertIsInstance(result, (list, dict))
                    if words[0] in ("status", "time", "cost"):
                        self.assertTrue(result)
                        for row in result:
                            self.assertIn("name", row)
                            self.assertIn(
                                "cost_usd"
                                if words[0] == "cost"
                                else "remaining_seconds",
                                row,
                            )
                if words == ["--version"]:
                    self.assertEqual(out.getvalue(), f"allocate {__version__}\n")
