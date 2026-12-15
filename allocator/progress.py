"""Sparse CLI updates from the latest observation, without extra cloud requests."""

import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from threading import Event, Thread


class Reporter:
    def __init__(self, message):
        self.started = self.last = time.monotonic()
        self.current = (message, "")
        self.shown = ("", "")
        self.stages = None

    def tick(self, now):
        message, detail = self.current
        # The installer publishes a phase, never its own elapsed time.
        path = self.stages
        if path is not None:
            with suppress(OSError):
                phase = path.read_text(errors="replace").strip()
                if phase:
                    message, _, detail = phase.partition("\t")
        elapsed = int(now - self.started)
        # A new phase is more useful than a changing percentage or a heartbeat.
        if message != self.shown[0]:
            interval = 5
        elif detail != self.shown[1]:
            interval = 12
        else:
            interval = 25 if elapsed < 120 else 60
        if not message or now - self.last < interval:
            return
        self.last, self.shown = now, (message, detail)
        suffix = f" · {detail}" if detail else ""
        print(f"[{elapsed}s] {message}{suffix}", file=sys.stderr, flush=True)

    def run(self, stop):
        while not stop.wait(1):
            self.tick(time.monotonic())


_active = None


@contextmanager
def reporting(message):
    """Enable updates for the CLI only. The preemption service stays silent."""
    global _active
    reporter = Reporter(message)
    stop = Event()
    thread = Thread(target=reporter.run, args=(stop,), daemon=True)
    thread.start()
    _active = reporter
    try:
        yield
    finally:
        _active = None
        stop.set()
        thread.join()


def stage(message, observation=""):
    if _active:
        _active.current = (message, observation)


def detail(value):
    if _active:
        _active.current = (_active.current[0], value)


_SUMMARY = (
    "Environment ready",
    "Libraries · ",
    "VIPER bucket · gs://",
    "WARNING:",
    "Warning:",
    "Cache unavailable.",
    "Retrying Python setup ",
)


def _stop_setup(process, isolated):
    # Give the installation script time to run its EXIT trap before rollback.
    if isolated:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
    else:
        process.terminate()
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)
    if isolated:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.returncode is None:
        process.kill()
    process.wait()


def run_setup(
    argv, *, verbose=False, stages=None, timeout=1200, start_new_session=True, **kwargs
):
    """Keep setup output private until failure or --verbose. Return receipt lines.

    Interactive key preparation keeps the controlling terminal. Other steps run
    in their own session so an interrupt also stops parallel setup commands.
    """
    reporter = _active
    summary = []
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as log:
        success = False
        if reporter:
            reporter.stages = stages
        try:
            with subprocess.Popen(
                argv,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=start_new_session,
                **kwargs,
            ) as process:
                try:
                    status = process.wait(timeout=timeout)
                    # SSH arguments can include a complete bootstrap script.
                    if status:
                        raise subprocess.CalledProcessError(status, "worker setup")
                except BaseException:
                    # Parallel installers can outlive an unsuccessful script.
                    _stop_setup(process, start_new_session)
                    raise
                success = True
        except subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired("worker setup", timeout) from None
        finally:
            if reporter:
                reporter.stages = None
            log.seek(0)
            for line in log:
                if any(
                    key in line for key in ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-")
                ):
                    continue
                if verbose or not success:
                    sys.stderr.write(line)
                if success and line.startswith(_SUMMARY):
                    summary.append(line.rstrip())
    return list(dict.fromkeys(summary))
