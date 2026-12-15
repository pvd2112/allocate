"""Check simulated releases against a pinned Lean executable, one process per frame."""

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from pathlib import Path


def frame(source, request, observed):
    """Bind the three positional values to a fresh nonce before starting a process."""
    nonce = secrets.token_hex(16)

    def valid(value):
        if type(value) is list:
            return all(valid(item) for item in value)
        return value is None or type(value) in (str, bool)

    lines = [nonce.encode("ascii")]
    for value in (source, request, observed):
        if type(value) is not list or not valid(value):
            raise ValueError(
                "Expected positional arrays with string, Boolean or null fields"
            )
        lines.append(
            json.dumps(
                [nonce, value],
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
    return lines


def observation(status):
    return status.st_dev, status.st_ino, status.st_mtime_ns, status.st_ctime_ns


class Checker:
    """Pin the binary and detect a changed file throughout the run."""

    def __init__(self, path: Path, sha256: str):
        if not re.fullmatch("[0-9a-f]{64}", sha256):
            raise ValueError("Supply a lowercase SHA-256 digest")
        self.path = path.absolute()

        def regular_file(name, flags):
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

        with open(self.path, "rb", opener=regular_file) as stream:
            status = os.fstat(stream.fileno())
            if not stat.S_ISREG(status.st_mode) or not os.access(self.path, os.X_OK):
                raise ValueError("Expected an executable file")
            self.identity = observation(status)
            if hashlib.file_digest(stream, "sha256").hexdigest() != sha256:
                raise ValueError("Checker SHA-256 mismatch")
            self.unchanged()

    def unchanged(self):
        if observation(self.path.lstat()) != self.identity:
            raise ValueError("Checker changed during verification")

    def check(self, label, lines, *, reject=False):
        self.unchanged()
        try:
            result = subprocess.run(
                [self.path],
                input=b"\n".join(lines) + b"\n",
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"{label} · checker unavailable or timed out") from exc
        self.unchanged()
        if reject:
            # The probe rejects a frame silently with exit 1. A crash fails the run.
            if result.returncode != 1 or result.stdout or result.stderr:
                raise RuntimeError(f"{label} · expected an explicit rejection")
        elif (
            result.returncode
            or result.stderr
            or result.stdout != b"ACCEPT " + lines[0] + b"\n"
        ):
            raise RuntimeError(f"{label} · expected an exact acceptance reply")


def invalid_frames(allowed, blocked):
    """Challenge the same checker with altered copies of real observations."""
    source, request, observed = [json.loads(line)[1] for line in allowed[1:]]
    denied_source, denied_request, _ = [json.loads(line)[1] for line in blocked[1:]]
    yield "missing DELETE", frame(source, request, [])
    yield "duplicate DELETE", frame(source, request, observed * 2)
    yield "changed DELETE", frame(source, request, [observed[0] + "-other"])
    yield "unexpected DELETE", frame(denied_source, denied_request, observed)
    yield (
        "changed project",
        frame(source, [request[0] + "-other", *request[1:]], observed),
    )

    def fresh():
        return frame(source, request, observed)

    for index, name in enumerate(("source", "request", "observation"), 1):
        lines = fresh()
        lines[index] = allowed[index]
        yield f"wrong {name} nonce", lines
    yield "replayed frame", [fresh()[0], *allowed[1:]]
    yield "missing envelope", fresh()[:-1]
    lines = fresh()
    yield "extra envelope", [*lines, lines[-1]]
    yield "invalid JSON", [*fresh()[:-1], b"["]
    lines = fresh()
    yield "invalid nonce", [line.replace(lines[0], b"Z" * 32, 1) for line in lines]
    lines = fresh()
    lines[-1] = lines[-1].replace(b"/", b"\xff", 1)
    yield "invalid UTF-8", lines


def verify(checker, cases):
    """Require agreement on both decisions and rejection of all altered frames."""
    released = refused = rejected = 0
    allowed = blocked = None
    for label, source, request, observed in cases:
        lines = frame(source, request, observed)
        checker.check(label, lines)
        if observed:
            released += 1
            allowed = allowed or lines
        else:
            refused += 1
            blocked = blocked or lines
    if not allowed or not blocked:
        raise ValueError("Expected at least one release and one blocked release")
    for label, lines in invalid_frames(allowed, blocked):
        checker.check(label, lines, reject=True)
        rejected += 1
    return released, refused, rejected


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("checker", type=Path, metavar="PATH")
    parser.add_argument("--sha256", required=True, metavar="DIGEST")
    args = parser.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.release_cases import cases

    checker = Checker(args.checker, args.sha256)
    released, refused, rejected = verify(checker, cases())
    print(f"{released + refused} cases · {released} attempted DELETE · {refused} blocked")
    print(f"{rejected} invalid frames rejected")
    print(f"Checker SHA-256  {args.sha256}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Release check failed. {error}")
