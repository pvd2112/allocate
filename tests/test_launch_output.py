"""Exercise the installer boundary without connecting to a worker."""

import io
import os
import select
import signal
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from allocator import progress

SYNC = Path(__file__).resolve().parents[1] / "allocator/scripts/sync_environment.sh"


class SetupOutput(unittest.TestCase):
    def test_receipt_is_independent_of_verbose_and_stdout_stays_clean(self):
        script = """
        echo 'Reading package lists...'
        echo 'npm notice' >&2
        echo 'ssh-ed25519 fixture'
        echo 'Environment ready · 118 packages'
        echo 'Environment ready · 118 packages'
        echo 'Warning: cache expired' >&2
        """
        for verbose in (False, True):
            with (
                self.subTest(verbose=verbose),
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                lines = progress.run_setup(["bash", "-c", script], verbose=verbose)
                self.assertEqual(
                    lines,
                    [
                        "Environment ready · 118 packages",
                        "Warning: cache expired",
                    ],
                )
                self.assertEqual(out.getvalue(), "")
                self.assertNotIn("fixture", err.getvalue())
                self.assertEqual("npm notice" in err.getvalue(), verbose)
                self.assertEqual("Reading package lists" in err.getvalue(), verbose)

    def test_failure_shows_diagnostics_once_without_ssh_payload(self):
        for verbose in (False, True):
            with self.subTest(verbose=verbose), redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    progress.run_setup(
                        [
                            "bash",
                            "-c",
                            "echo building; echo 'installation failed' >&2; exit 17",
                            "private-arg",
                        ],
                        verbose=verbose,
                    )
                self.assertEqual(failure.exception.returncode, 17)
                self.assertNotIn("private-arg", str(failure.exception))
                self.assertEqual(err.getvalue(), "building\ninstallation failed\n")

    def test_failed_script_stops_parallel_installers(self):
        # An inherited writer keeps the pipe open until the last child exits.
        reader, writer = os.pipe()
        with os.fdopen(reader, "rb") as pipe:
            with (
                os.fdopen(writer, "wb"),
                self.assertRaises(subprocess.CalledProcessError) as failure,
            ):
                progress.run_setup(
                    ["bash", "-c", "trap '' HUP TERM; sleep 5 & exit 17"],
                    pass_fds=(writer,),
                )
            self.assertEqual(failure.exception.returncode, 17)
            self.assertTrue(select.select([pipe], [], [], 1)[0], "installer survived")
            self.assertEqual(pipe.read(), b"")

    def test_timeout_stops_group_and_replays_private_log(self):
        with (
            patch.object(os, "killpg", wraps=os.killpg) as stop,
            redirect_stderr(io.StringIO()) as err,
        ):
            with self.assertRaises(subprocess.TimeoutExpired) as failure:
                progress.run_setup(
                    ["bash", "-c", "echo starting; sleep 60 & wait", "private-arg"],
                    timeout=1,
                )
            self.assertEqual(stop.call_args_list[0].args[1], signal.SIGTERM)
            self.assertNotIn("private-arg", str(failure.exception))
            self.assertIn("starting", err.getvalue())

    def test_phase_file_uses_launch_clock_and_stops_after_setup(self):
        reporter = progress.Reporter("Allocating")
        spawn = subprocess.Popen
        with (
            tempfile.TemporaryDirectory() as tmp,
            redirect_stderr(io.StringIO()) as err,
        ):
            path = Path(tmp) / "phase"
            path.write_text("Waiting for SSH\tattempt 1/12\n")

            def install(*args, **kwargs):
                reporter.tick(reporter.started + 35)
                return spawn(*args, **kwargs)

            reporter.tick(reporter.started + 10)
            with (
                patch.object(progress, "_active", reporter),
                patch.object(subprocess, "Popen", install),
            ):
                progress.run_setup(["true"], stages=path)
                progress.stage("Verifying SSH")
                reporter.tick(reporter.started + 45)
            self.assertEqual(
                err.getvalue().splitlines(),
                [
                    "[10s] Allocating",
                    "[35s] Waiting for SSH · attempt 1/12",
                    "[45s] Verifying SSH",
                ],
            )

    def test_verbose_locked_sync_and_preserved_installer_status(self):
        for status in (0, 7):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                result = subprocess.run(
                    [
                        "bash",
                        SYNC,
                        "compatible",
                        "bash",
                        "-c",
                        f"echo syncing; exit {status}",
                    ],
                    env=dict(os.environ, ALLOCATE_VERBOSE="1"),
                    cwd=tmp,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, status)
                self.assertEqual(result.stderr, "syncing\n")
