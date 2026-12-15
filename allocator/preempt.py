"""Share project recovery across manual saves, release and Spot preemption."""

import base64
import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from allocator import progress, recovery, restore
from allocator.cloud import Cloud
from allocator.environment import viper_bucket
from allocator.metadata import read as metadata
from allocator.metadata import worker_project_number
from allocator.ownership import owner_id
from allocator.project import RECOVERY_PERMISSIONS, STORAGE, verify_bucket


def wait():
    """Wait for a Spot preemption signal with the metadata long-poll API."""
    path = "instance/preempted"
    suffix = ""
    while True:
        try:
            value, tag = metadata(path + suffix)
        except OSError:
            time.sleep(2)
            continue
        if value == "TRUE":
            return
        if tag:
            suffix = f"?wait_for_change=true&last_etag={tag}&timeout_sec=50"
        else:
            time.sleep(2)


def backup(repo, revision, bucket, *, dry_run=False, captured=None):
    """Verify the attached identity and bucket before creating an immutable archive."""
    cloud = Cloud()
    progress.stage("Checking the recovery bucket")
    project_number = worker_project_number(cloud)
    verify_bucket(bucket, cloud.call(STORAGE + "/" + bucket), project_number)
    owner = owner_id(cloud)
    repository, _ = metadata("instance/attributes/allocate-repository")
    with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
        directory = Path(tmp)
        progress.stage("Collecting Git changes and VIPER pointers")
        archive = recovery.snapshot(repo, revision, directory, captured=captured)
        info = json.loads((directory / "revision.json").read_text())
        if info["branch"] != (ROOT / "launch-branch").read_text().strip():
            raise ValueError("Switch back to the launch branch before saving.")
        counts = restore.counts(info)
        if dry_run:
            restore.prefix(owner, repository, revision)
            return f"preview · {counts} · gs://{bucket}"
        vm, _ = metadata("instance/name")
        key = restore.object_key(owner, repository, revision, vm, archive)
        target = f"gs://{bucket}/{key}"
        progress.stage("Uploading the recovery archive")
        result = subprocess.run(
            [
                "gcloud",
                "storage",
                "cp",
                "--if-generation-match=0",
                f"--account={cloud.service_account}",
                f"--project={cloud.project}",
                archive,
                target,
            ],
            capture_output=True,
            timeout=65,
            check=False,
        )
        if result.returncode:
            # Only surface known permission names. gcloud output may contain secrets.
            detail = (result.stderr or b"").decode(errors="replace")
            for permission in RECOVERY_PERMISSIONS:
                if (
                    f"Permission '{permission}' denied" in detail
                    or f"does not have {permission} access" in detail
                ):
                    raise RuntimeError(
                        "Recovery upload denied. Ask an administrator to grant "
                        f"{permission} to {cloud.service_account} on gs://{bucket}."
                    )
            raise RuntimeError(
                f"Upload failed to {target}. Run allocate doctor viper on the worker."
            )
        progress.stage("Verifying the uploaded archive")
        obj = cloud.call(f"{STORAGE}/{bucket}/o/" + key.replace("/", "%2F"))
        if (
            obj.get("md5Hash")
            != base64.b64encode(
                hashlib.md5(archive.read_bytes(), usedforsecurity=False).digest()
            ).decode()
        ):
            raise RuntimeError(f"Could not verify {target}")
    return f"saved · {restore.recovery_id(key)} · {counts} · gs://{bucket}"


def recovery_inputs(repo):
    """Guard against changes while saving, including edits to an existing file."""
    if recovery.has_other_work(repo):
        raise ValueError(
            "Save covers the launch branch only. Preserve any stashes and merge "
            "or export work on other branches before release."
        )
    pointers = recovery.pointers(repo)
    operations = {
        str(path.relative_to(repo))
        for path in (repo / ".viper/publications").glob("*/operation.json")
    }
    if recovery.untracked(repo) - pointers.keys() - operations:
        raise ValueError(
            "Untracked files would be lost. Run git status on the worker, then "
            "stage files to keep with git add or ignore files you can discard."
        )
    return (recovery.state(repo), pointers), operations


def retry_failed(dry_run):
    """Use the project interpreter and let VIPER manage locks and retry eligibility."""
    from viper.storage import publication_status, retry_publication

    operations = list(Path(".viper/publications").glob("*/operation.json"))
    states = {p: publication_status(p).status for p in operations}
    failed = [p for p, state in states.items() if state == "failed"]
    if dry_run:
        print(
            f"{len(failed)} to retry · {sum(s == 'pending' for s in states.values())} pending"
        )
        return
    for path in failed:
        retry_publication(path)
    # Waiting for pending uploads matters before a destructive release.
    deadline = time.monotonic() + 85
    while True:
        remaining = [
            p for p in operations if publication_status(p).status != "complete"
        ]
        if not remaining:
            print(f"{len(failed)} retried · {len(operations)} published")
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("VIPER publications still incomplete")
        time.sleep(2)


def publications(repo, *, dry_run=False):
    """Check publication records and finish failed uploads during a real save."""
    if not any((repo / ".viper/publications").glob("*/operation.json")):
        return ""
    python = repo / ".venv/bin/python"
    if not python.is_file():
        raise RuntimeError(
            "VIPER publications found but the project interpreter is missing"
        )
    mode = "--check-publications" if dry_run else "--retry-failed"
    result = subprocess.run(
        [python, "-IBu", __file__, mode],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=95,
    )
    if result.returncode:
        raise RuntimeError(
            "VIPER publication check failed or uploads remain incomplete"
        )
    return result.stdout.strip()


def save_project(project, *, dry_run=False, spot=False):
    """The same project snapshot for manual save, release and preemption."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", project):
        raise ValueError("Invalid launch project")
    repo = Path.home() / "projects" / project
    base = ROOT / "launch-revision"
    if (
        not base.is_file()
        or not (repo / ".git").is_dir()
        or (repo / ".git").is_symlink()
        or repo.resolve() != repo
    ):
        raise RuntimeError("Missing or invalid project checkout or launch revision")
    rev = base.read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", rev):
        raise ValueError("Invalid launch revision")
    name = viper_bucket(repo, rev)
    if not name:
        recovery.check_index(repo)
        head = subprocess.check_output(
            ["git", "--no-replace-objects", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip()
        changes = subprocess.check_output(
            [
                "git",
                "--no-replace-objects",
                "--no-optional-locks",
                "status",
                "--porcelain",
                "--untracked-files=normal",
                "--ignore-submodules=none",
            ],
            cwd=repo,
        )
        if (
            head == rev
            and not changes
            and not (repo / ".viper").exists()
            and not recovery.has_other_work(repo)
        ):
            return "skipped · clean checkout"
        raise ValueError(
            "The launch commit has no VIPER GCS destination. Copy your work before "
            "running allocate release with --no-save."
        )
    # A user can resolve untracked files and retry. A preemption notice
    # gives us one chance to upload the recoverable files before shutdown.
    before = None if spot else recovery_inputs(repo)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        uploads = pool.submit(publications, repo, dry_run=dry_run)
        saved = backup(
            repo, rev, name, dry_run=dry_run, captured=before[0] if before else None
        )
        try:
            progress.stage("Checking VIPER publications")
            result = uploads.result()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            if spot:
                print(f"VIPER publication check failed. {error}", file=sys.stderr)
                return saved
            raise RuntimeError(f"{saved} · {error}") from error
    if not dry_run and not spot and recovery_inputs(repo) != before:
        raise RuntimeError(
            "Project changed during save. Pause edits and uploads, then retry."
        )
    return f"{saved} · {result}" if result else saved


def save_here(*, dry_run=False, instance_id=None):
    """Verify the remote VM and recover only its recorded launch checkout."""
    if instance_id and metadata("instance/id")[0] != instance_id:
        raise RuntimeError("VM identity changed")
    marker = ROOT / "launch-project"
    if not marker.is_file():
        raise RuntimeError("Missing worker project metadata")
    project = marker.read_text().strip()
    if not project:
        if (ROOT / "launch-revision").exists() or any(
            (Path.home() / "projects").glob("*/.git")
        ):
            raise RuntimeError("Found a checkout without a configured launch project")
        return "skipped · no project"
    return save_project(project, dry_run=dry_run)


def rescue(project):
    """Run the optional shutdown hook alongside project recovery on preemption."""
    repo = Path.home() / "projects" / project
    hook = Path.home() / ".config/allocate/on-preempt"
    work = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        if hook.is_file() and os.access(hook, os.X_OK):
            work.append(
                pool.submit(
                    subprocess.run,
                    [hook],
                    cwd=repo if repo.is_dir() else Path.home(),
                    check=True,
                    timeout=95,
                )
            )
        if project:
            work.append(pool.submit(save_project, project, spot=True))
        for task in concurrent.futures.as_completed(work):
            if error := task.exception():
                print("Preemption cleanup failed:", error, file=sys.stderr)
            elif isinstance(task.result(), str):
                print(task.result())


if __name__ == "__main__":
    if sys.argv[1:] in (["--retry-failed"], ["--check-publications"]):
        sys.exit(retry_failed(sys.argv[1] == "--check-publications"))
    wait()
    print("Spot preemption notice received")
    # Leave a margin for shutdown and a late metadata response.
    signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
    signal.alarm(105)
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(
            ["wall", "Spot VM is being reclaimed. Save your work now."],
            check=False,
            timeout=2,
        )
    rescue(sys.argv[1] if len(sys.argv) > 1 else "")
