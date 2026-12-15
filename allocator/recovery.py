"""Recover one Git branch, its index, working changes and VIPER pointers."""

import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import zlib
from pathlib import Path

LIMIT = 64 * 1024**2
MANIFESTS = ("pyproject.toml", "uv.lock", ".python-version")
POINTER = re.compile(r"\.viper/pointers/versions/[a-f0-9]{64}\.sha256")
DIGEST = re.compile(rb"[a-f0-9]{64}\n?")
OID = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")
DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames")


def _git(repo, *args, data=None, env=None):
    """Take data only from this checkout, without invoking Git hooks."""
    settings = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    settings.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
    )
    result = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "--no-optional-locks",
            "-c",
            "core.hooksPath=" + os.devnull,
            "-c",
            "core.fsmonitor=false",
            "-c",
            "transfer.fsckObjects=true",
            *args,
        ],
        cwd=repo,
        env=settings | (env or {}),
        input=data,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            f"Recovery failed during git {args[0]}. Check the launch commit, "
            "branch and conflicting files."
        )
    return result.stdout


def _branch(repo):
    return (
        _git(repo, "symbolic-ref", "HEAD").decode().strip().removeprefix("refs/heads/")
    )


def has_other_work(repo):
    """Other worktrees and unmerged branches cannot travel in a branch snapshot."""
    trees = _git(repo, "worktree", "list", "--porcelain").splitlines()
    if sum(line.startswith(b"worktree ") for line in trees) > 1:
        return True
    return bool(
        _git(
            repo,
            "for-each-ref",
            "--count=1",
            "--format=%(objectname)",
            "--no-merged=HEAD",
            "refs/heads",
            "refs/tags",
            "refs/stash",
        )
    )


def untracked(repo):
    """Ignore only paths excluded by Git, including private environments."""
    names = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    return {os.fsdecode(name) for name in names.split(b"\0") if name}


def _changes(repo, base, *tree, env=None):
    """Reject changes that could redirect an install outside the checkout."""
    raw = _git(repo, *DIFF, "--raw", "-z", base, *tree, "--", env=env)
    rows = raw.split(b"\0")
    changed = {}
    for info, path in zip(rows[::2], rows[1::2], strict=False):
        old, new, *_ = info.split()
        if new not in (b"000000", b"100644", b"100755"):
            raise ValueError(
                "Recovery requires regular files. Check symlinks and submodules."
            )
        changed[os.fsdecode(path)] = old == b":000000"
    if any(str(parent) in changed for path in changed for parent in Path(path).parents):
        raise ValueError(
            "Save file-to-directory replacements separately before recovery"
        )
    return changed


def check_index(repo):
    """Git may hide edited paths from both status and diff."""
    if _git(
        repo, *DIFF, "--name-only", "--diff-filter=A", "--ita-invisible-in-index", "--"
    ):
        raise ValueError("Stage intent-to-add files with git add before recovery")
    for row in _git(repo, "ls-files", "--stage", "-v", "-z").split(b"\0"):
        if row and not row.startswith(b"H "):
            raise ValueError(
                "Resolve conflicts and clear hidden index flags before recovery"
            )
        if row.startswith(b"H 160000 "):
            raise ValueError(
                "Save submodule changes separately before releasing this worker"
            )


def state(repo):
    """Read the named branch, pinned head and both layers of tracked edits."""
    branch = _branch(repo)
    head = _git(repo, "rev-parse", "HEAD").decode().strip()
    check_index(repo)
    diff = (*DIFF, "--binary", "--no-color", "--src-prefix=a/", "--dst-prefix=b/")
    staged = _git(repo, *diff, "--cached", head, "--")
    working = _git(repo, *diff, "--")
    if len(staged) + len(working) > LIMIT:
        raise ValueError("Recovery changes exceed 64 MiB")
    return branch, head, staged, working


def pointers(repo):
    """Read only regular VIPER hash files under the project root."""
    result = {}
    for path in (repo / ".viper/pointers/versions").glob("*.sha256"):
        name = path.relative_to(repo).as_posix()
        if (
            POINTER.fullmatch(name)
            and path.resolve() == path
            and path.is_file()
            and path.stat().st_size <= 65
            and DIGEST.fullmatch(data := path.read_bytes())
        ):
            result[name] = data
    return result


def _digests(files):
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def snapshot(repo: Path, revision: str, directory: Path, *, captured=None) -> Path:
    """Save commits since launch and tracked edits without changing the index."""
    if not OID.fullmatch(revision):
        raise ValueError("Invalid launch revision")
    (branch, head, staged, working), hashes = captured or (state(repo), pointers(repo))
    entries = hashes.copy()
    changed = len(_changes(repo, revision))
    files = {}
    for name in MANIFESTS:
        path = repo / name
        if path.is_symlink():
            raise ValueError(f"Expected a regular file for {name}")
        if path.is_file() and _git(repo, "ls-files", "--", name):
            files[name] = path.read_bytes()
    metadata = {
        "format": 1,
        "branch": branch,
        "base": revision,
        "head": head,
        "changes": changed,
        "pointers": len(entries),
        "manifests": _digests(files),
    }
    entries["revision.json"] = json.dumps(metadata).encode()
    (directory / "revision.json").write_bytes(entries["revision.json"])
    entries["tracked.patch"] = working
    if staged:
        entries["staged.patch"] = staged
    if head != revision:
        _git(repo, "merge-base", "--is-ancestor", revision, head)
        bundle = directory / "commits.bundle"
        _git(repo, "bundle", "create", bundle.resolve(), "^" + revision, "HEAD")
        if (
            _git(repo, "bundle", "list-heads", bundle.resolve())
            != f"{head} HEAD\n".encode()
        ):
            raise ValueError(
                "Git history changed during save. Retry when editing has paused."
            )
        if bundle.stat().st_size > LIMIT:
            raise ValueError("Recovery commits exceed 64 MiB")
        entries[bundle.name] = bundle.read_bytes()
    archive = directory / "recovery.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=1) as out:
        for name, data in sorted(entries.items()):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            out.addfile(member, io.BytesIO(data))
        if out.offset + tarfile.RECORDSIZE > LIMIT:
            raise ValueError("Recovery archive exceeds 64 MiB")
    # A save can be the last copy of this worker. Replay its actual archive first.
    _replay(repo, archive, revision, isolated=True, checkout=False)
    return archive


def _read(archive):
    """Bound expanded size and whitelist ordinary members. Never extract paths."""
    entries = {}
    allowed = {"revision.json", "commits.bundle", "staged.patch", "tracked.patch"}
    try:
        with gzip.open(archive, "rb") as stream:
            data = stream.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("Recovery archive exceeds 64 MiB")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as src:
            for item in src:
                name = item.name
                if (
                    not item.isfile()
                    or item.sparse is not None
                    or name in entries
                    or item.size < 0
                    or item.size > LIMIT
                    or name not in allowed
                    and not POINTER.fullmatch(name)
                ):
                    raise ValueError("Unexpected recovery archive member")
                file = src.extractfile(item)
                if file is None:
                    raise ValueError("Missing recovery file")
                value = file.read()
                if name not in allowed and not DIGEST.fullmatch(value):
                    raise ValueError("Invalid VIPER pointer")
                entries[name] = value
        meta = json.loads(entries.pop("revision.json"))
    except (
        EOFError,
        OSError,
        zlib.error,
        tarfile.TarError,
        KeyError,
        RecursionError,
    ) as exc:
        raise ValueError("Invalid recovery archive") from exc
    if (
        not isinstance(meta, dict)
        or meta.get("format") != 1
        or not isinstance(meta.get("head"), str)
        or not OID.fullmatch(meta["head"])
        or "tracked.patch" not in entries
        or ("commits.bundle" in entries) != (meta.get("base") != meta["head"])
        or meta.get("pointers") != len(entries.keys() - allowed)
        or not isinstance(meta.get("changes"), int)
        or meta["changes"] < 0
    ):
        raise ValueError("Invalid recovery metadata")
    return meta, entries


def _trees(repo, tmp, env, meta, entries):
    """Build and validate both trees in a private index before touching any files."""
    head = meta["head"]
    if "commits.bundle" in entries:
        bundle = tmp / "commits.bundle"
        bundle.write_bytes(entries.pop(bundle.name))
        if (
            _git(repo, "bundle", "unbundle", bundle, env=env)
            != f"{head} HEAD\n".encode()
        ):
            raise ValueError("Unexpected recovery commit")
        _git(repo, "merge-base", "--is-ancestor", meta["base"], head, env=env)
    _git(repo, "read-tree", head, env=env)
    trees = []
    for name in ("staged.patch", "tracked.patch"):
        if patch := entries.pop(name, None):
            _git(repo, "apply", "--cached", "--whitespace=nowarn", data=patch, env=env)
        trees.append(_git(repo, "write-tree", env=env).decode().strip())
    files = {}
    for row in _git(repo, "ls-files", "--stage", "-z", env=env).split(b"\0"):
        if not row:
            continue
        info, raw = row.split(b"\t", 1)
        mode, oid, _ = info.decode().split()
        path = os.fsdecode(raw)
        if path in MANIFESTS:
            if not mode.startswith("100"):
                raise ValueError(f"Expected a regular file for {path}")
            files[path] = _git(repo, "cat-file", "blob", oid, env=env)
        if path in entries:
            data = entries.pop(path)
            algo = "sha1" if len(oid) == 40 else "sha256"
            expected = hashlib.new(
                algo, f"blob {len(data)}\0".encode() + data, usedforsecurity=False
            )
            if not mode.startswith("100") or expected.hexdigest() != oid:
                raise ValueError("Conflicting tracked VIPER pointer")
    if _digests(files) != meta.get("manifests"):
        raise ValueError("Recovery environment differs from its saved manifests")
    for name, data in entries.items():
        # New VIPER pointers belong in the working tree, never in the staged tree.
        oid = (
            _git(repo, "hash-object", "-w", "--stdin", data=data, env=env)
            .decode()
            .strip()
        )
        _git(repo, "update-index", "--add", "--cacheinfo", "100644", oid, name, env=env)
    if entries:
        trees[-1] = _git(repo, "write-tree", env=env).decode().strip()
    return *trees, files


def _check_case(repo, tree, env):
    """A case-insensitive checkout must represent every file and directory."""
    if (
        _git(repo, "config", "--bool", "--default=false", "core.ignorecase").strip()
        == b"true"
    ):
        names = _git(repo, "ls-tree", "-rtz", "--name-only", tree, env=env).split(b"\0")
        folded = {
            unicodedata.normalize("NFD", os.fsdecode(name)).casefold() for name in names
        }
        if len(names) != len(folded):
            raise ValueError(
                "Conflicting path names. Restore on a case-sensitive filesystem."
            )


def _replay(repo, archive, revision, *, isolated, checkout):
    """Share archive checks across save, preview, local restore and fresh workers."""
    meta, entries = _read(archive)
    if (
        not OID.fullmatch(revision)
        or revision != meta.get("base")
        or _branch(repo) != meta.get("branch")
    ):
        raise ValueError("Recovery requires the original launch branch and commit")
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory).resolve()
        env = {}
        if isolated:
            objects = tmp / "objects"
            objects.mkdir()
            original = _git(
                repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"
            )
            env["GIT_OBJECT_DIRECTORY"] = str(objects)
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.fsdecode(original.strip())
        staged, working, files = _trees(
            repo, tmp, env | {"GIT_INDEX_FILE": str(tmp / "index")}, meta, entries
        )
        changes = _changes(repo, revision, working, env=env)
        if checkout:
            _check_case(repo, working, env)
            # Git can replace ignored paths, including a symlink in a parent directory.
            for name, added in changes.items():
                path = repo / name
                if added and (os.path.lexists(path) or path.resolve() != path):
                    raise ValueError("A restored file would overwrite a local path")
                for parent in Path(name).parents:
                    if os.path.lexists(repo / parent) and not (repo / parent).is_dir():
                        raise ValueError("A restored file would overwrite its parent")
            _git(repo, "read-tree", "-n", "-m", "-u", revision, working, env=env)
    return meta, staged, working, files


def _install(repo, base, head, staged, working):
    # Merge the working tree once, then restore the separately saved Git index.
    _git(repo, "read-tree", "-m", "-u", base, working)
    try:
        _git(repo, "read-tree", staged)
        _git(repo, "update-ref", "HEAD", head, base)
    except (OSError, ValueError, subprocess.SubprocessError):
        _git(repo, "read-tree", working)
        _git(repo, "update-index", "-q", "--refresh")
        _git(repo, "read-tree", "-m", "-u", working, base)
        raise


def apply(
    repo: Path, archive: Path, revision: str, *, dry_run=False, manifests=None
) -> dict:
    """Check a recovery against the exact launch branch, then fast-forward it."""
    repo = repo.resolve()
    if _git(repo, "rev-parse", "HEAD").decode().strip() != revision:
        raise ValueError("Recovery requires the original launch branch and commit")
    bare = _git(repo, "rev-parse", "--is-bare-repository").strip() == b"true"
    if bare and not dry_run:
        raise ValueError("Restore requires a working checkout")
    config = _git(repo, "config", "--local", "--includes", "--name-only", "--list")
    if any(key.startswith(b"filter.") for key in config.splitlines()):
        raise ValueError("Restore in a clean checkout without local Git filters")
    if not bare:
        check_index(repo)
        if _git(
            repo,
            "status",
            "--porcelain",
            "--untracked-files=normal",
            "--ignore-submodules=none",
        ):
            raise ValueError("Commit or stash your changes before restoring")
    meta, staged, working, files = _replay(
        repo, archive, revision, isolated=dry_run, checkout=not bare
    )
    if manifests is not None:
        manifests.update(files)
    if not dry_run:
        _install(repo, revision, meta["head"], staged, working)
    return meta


if __name__ == "__main__":
    try:
        apply(Path.cwd(), Path(sys.argv[1]), sys.argv[2])
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"Restore failed. {error}")
