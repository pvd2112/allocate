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
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from allocator import progress
from allocator.cloud import Cloud
from allocator.environment import viper_bucket
from allocator.project import STORAGE, verify_bucket

METADATA = "http://metadata.google.internal/computeMetadata/v1/"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def metadata(path):
    """Read a value and its change token directly from the VM metadata server."""
    request = urllib.request.Request(
        METADATA + path, headers={"Metadata-Flavor": "Google"}
    )
    with OPENER.open(request, timeout=65) as response:
        return response.read().decode().strip(), response.headers.get("ETag")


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


def snapshot(repo, revision, directory):
    """Create a patch against the launch commit without writing the index."""
    head = subprocess.check_output(
        ["git", "--no-replace-objects", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    patch = directory / "tracked.patch"
    with patch.open("wb") as output:
        subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "diff",
                "--binary",
                "--no-ext-diff",
                "--no-textconv",
                revision,
                "--",
            ],
            cwd=repo,
            stdout=output,
            check=True,
            timeout=20,
        )
    if patch.stat().st_size > 64 * 1024**2:
        raise ValueError("Recovery patch exceeds 64 MiB")
    (directory / "revision.json").write_text(
        json.dumps({"base": revision, "head": head})
    )
    archive = directory / "recovery.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=1) as out:
        out.add(directory / "revision.json", arcname="revision.json")
        out.add(patch, arcname=patch.name)
        # Include new VIPER hashes, never arbitrary untracked files or raw artifacts.
        for path in (repo / ".viper/pointers/versions").glob("*.sha256"):
            if (
                re.fullmatch(r"[0-9a-f]{64}\.sha256", path.name)
                and path.resolve() == path
                and path.is_file()
                and path.stat().st_size <= 66
                and re.fullmatch(rb"[0-9a-f]{64}\n?", path.read_bytes())
            ):
                out.add(path, arcname=str(path.relative_to(repo)), recursive=False)
    return archive


def backup(repo, revision, bucket, *, dry_run=False):
    """Verify the attached identity and bucket before creating an immutable archive."""
    cloud = Cloud()
    if (
        cloud.account != cloud.service_account
        or cloud.service_account
        != metadata("instance/service-accounts/default/email")[0]
        or cloud.project != metadata("project/project-id")[0]
    ):
        raise RuntimeError("Expected the VM project and attached service account")
    progress.stage("Checking the recovery bucket")
    owner, _ = metadata("project/numeric-project-id")
    verify_bucket(bucket, cloud.call(STORAGE + "/" + bucket), owner)
    vm, _ = metadata("instance/name")
    key = f"allocate/recovery/{vm}/{time.time_ns()}.tar.gz"
    target = f"gs://{bucket}/{key}"
    with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
        directory = Path(tmp)
        progress.stage("Collecting Git changes and VIPER pointers")
        archive = snapshot(repo, revision, directory)
        with (directory / "tracked.patch").open("rb") as patch:
            changes = sum(line.startswith(b"diff --git ") for line in patch)
        with tarfile.open(archive) as tar:
            pointers = sum(item.name.startswith(".viper/pointers/") for item in tar)
        counts = f"{changes} tracked change{'s' if changes != 1 else ''} · {pointers} VIPER pointers"
        if dry_run:
            return f"preview · {counts} · gs://{bucket}/allocate/recovery/{vm}/"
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
            raise RuntimeError(f"Upload failed to {target}")
        progress.stage("Verifying the uploaded archive")
        obj = cloud.call(f"{STORAGE}/{bucket}/o/" + key.replace("/", "%2F"))
        if (
            obj.get("md5Hash")
            != base64.b64encode(
                hashlib.md5(archive.read_bytes(), usedforsecurity=False).digest()
            ).decode()
        ):
            raise RuntimeError(f"Could not verify {target}")
    return f"saved · {counts} · {target}"


def recovery_inputs(repo):
    """New uploads or pointers during a save invalidate its snapshot."""
    return (
        set((repo / ".viper/publications").glob("*/operation.json")),
        set((repo / ".viper/pointers/versions").glob("*.sha256")),
    )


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


def save_project(project, *, dry_run=False):
    """The same project snapshot for manual save, release and preemption."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", project):
        raise ValueError("Invalid launch project")
    repo = Path.home() / "projects" / project
    base = ROOT / "launch-revision"
    if not base.is_file() or not (repo / ".git").is_dir() or repo.resolve() != repo:
        raise RuntimeError("Missing or invalid project checkout or launch revision")
    rev = base.read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", rev):
        raise ValueError("Invalid launch revision")
    name = viper_bucket(repo, rev)
    if not name:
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
        if head == rev and not changes and not (repo / ".viper").exists():
            return "skipped · clean checkout"
        raise ValueError(
            "The launch commit has no VIPER GCS destination. Copy your work before "
            "running allocate release with --no-save."
        )
    before = recovery_inputs(repo) if not dry_run else None
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        uploads = pool.submit(publications, repo, dry_run=dry_run)
        saved = backup(repo, rev, name, dry_run=dry_run)
        try:
            progress.stage("Checking VIPER publications")
            result = uploads.result()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"{saved} · {error}") from error
    if not dry_run and recovery_inputs(repo) != before:
        raise RuntimeError(
            "VIPER publications changed during save. Pause new uploads and retry."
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
            work.append(pool.submit(save_project, project))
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
