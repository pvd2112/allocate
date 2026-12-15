"""Exercise the release checker process boundary without requiring Lean."""

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools import check_release as runner


class ReleaseChecker(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.probe = self.root / "checker"
        self.probe.write_text(
            '#!/bin/sh\nIFS= read -r nonce\ncat > "$0.input"\nprintf "ACCEPT %s\\n" "$nonce"\n'
        )
        self.probe.chmod(0o700)
        self.digest = hashlib.sha256(self.probe.read_bytes()).hexdigest()
        self.checker = runner.Checker(self.probe, self.digest)
        self.values = (
            [["a\nπ", None], True, False],
            ["demo"],
            ["/zones/z/instances/name"],
        )

    def test_bound_reply(self):
        """A real subprocess gets three compact JSON lines in a fresh scope."""
        first = runner.frame(*self.values)
        second = runner.frame(*self.values)
        self.assertNotEqual(first[0], second[0])
        for lines in (first, second):
            self.checker.check("sample", lines)
            nonce = lines[0].decode("ascii")
            self.assertRegex(nonce, r"^[a-f0-9]{32}$")
            payload = (self.root / "checker.input").read_bytes()
            self.assertTrue(payload.endswith(b"\n"))
            self.assertEqual(payload.split(b"\n")[:-1], lines[1:])
            self.assertEqual(
                [json.loads(row) for row in lines[1:]],
                [[nonce, value] for value in self.values],
            )
            self.assertIn('"a\\nπ",null],true,false'.encode(), payload)

    def test_reject_unbound(self):
        lines = runner.frame(*self.values)
        ok = b"ACCEPT " + lines[0] + b"\n"
        stale = b"ACCEPT " + runner.frame(*self.values)[0] + b"\n"
        for code, out, err in (
            (0, stale, b""),
            (0, ok.rstrip(), b""),
            (0, ok * 2, b""),
            (0, ok, b"warning"),
            (0, b"", b""),
            (1, ok, b""),
        ):
            reply = subprocess.CompletedProcess([], code, out, err)
            with (
                self.subTest(code=code, out=out, err=err),
                patch.object(runner.subprocess, "run", return_value=reply),
                self.assertRaisesRegex(RuntimeError, "exact acceptance"),
            ):
                self.checker.check("sample", lines)

    def test_reject_unpinned_or_replaced_binary(self):
        link = self.root / "link"
        link.symlink_to(self.probe)
        with self.assertRaises(OSError):
            runner.Checker(link, self.digest)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            runner.Checker(self.probe, "0" * 64)
        self.probe.write_text("#!/bin/sh\nexit 1\n")
        with patch.object(runner.subprocess, "run") as launch:
            with self.assertRaisesRegex(ValueError, "changed"):
                self.checker.check("sample", runner.frame(*self.values))
            launch.assert_not_called()

    def test_failed_process_is_not_a_rejection(self):
        lines = runner.frame(*self.values)
        for reply in (
            subprocess.CompletedProcess([], -9, b"", b""),
            subprocess.CompletedProcess([], 1, b"ACCEPT", b""),
            subprocess.CompletedProcess([], 1, b"", b"crash"),
            subprocess.CompletedProcess([], 0, b"", b""),
        ):
            with (
                patch.object(runner.subprocess, "run", return_value=reply),
                self.assertRaisesRegex(RuntimeError, "explicit rejection"),
            ):
                self.checker.check("sample", lines, reject=True)
        with patch.object(
            runner.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("checker", 30),
        ) as launch:
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                self.checker.check("sample", lines, reject=True)
            self.assertEqual(launch.call_args.kwargs["timeout"], 30)

    def test_bad_inputs_never_start_a_process(self):
        cycle = []
        cycle.append(cycle)
        with patch.object(runner.subprocess, "run") as launch:
            for bad in (["\ud800"], [1], [object()], cycle, {}):
                with self.assertRaises((ValueError, RecursionError)):
                    runner.verify(self.checker, [("bad", bad, [], [])])
            launch.assert_not_called()

    def test_run_requires_both_decisions_and_checks_bad_frames(self):
        yes = ("yes", *self.values)
        no = ("no", *self.values[:2], [])
        for cases in ([], [yes], [no]):
            with self.assertRaisesRegex(ValueError, "at least one"):
                runner.verify(Mock(), cases)
        check = Mock()
        released, blocked, rejected = runner.verify(check, [yes, no])
        self.assertEqual((released, blocked), (1, 1))
        failures = check.check.call_args_list[2:]
        self.assertEqual(len(failures), rejected)
        self.assertTrue(all(call.kwargs["reject"] for call in failures))
        self.assertTrue(
            {
                "replayed frame",
                "missing DELETE",
                "wrong source nonce",
                "duplicate DELETE",
                "invalid JSON",
            }.issubset(call.args[0] for call in failures)
        )
        # The shell fixture rubber-stamps every nonce, so verification must fail.
        with self.assertRaisesRegex(RuntimeError, "explicit rejection"):
            runner.verify(self.checker, [yes, no])
