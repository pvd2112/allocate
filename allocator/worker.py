"""Pin Git inputs locally, choose an image and reconstruct the checkout over IAP."""

import re
import shlex
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path

from . import config, progress, project
from .environment import viper_bucket
from .leases import IMAGES

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = {"cpu": "ubuntu", "gpu": "cuda"}
PROJECT_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}"
# Only credential-free transports and repository paths can appear on a worker.
_HOST = r"[A-Za-z0-9][A-Za-z0-9.-]*"
_REMOTE = re.compile(
    rf"(?:git@{_HOST}:|(?:https://|ssh://(?:git@)?){_HOST}(?::[0-9]+)?/)"
    r"(?P<path>(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+)"
)


@dataclass(frozen=True)
class Source:
    """A committed branch and the minimum checkout metadata needed by the VM."""

    name: str
    branch: str
    revision: str
    origin: str
    bundle: Path
    manifests: dict[str, bytes]
    bucket: str | None = None
    dirty: bool = False
    user_name: str = ""
    user_email: str = ""
    recovery: Path | None = None


def credential_free_remote(value):
    """Return a portable SSH or HTTPS repository URL, or an empty string."""
    match = _REMOTE.fullmatch(value)
    if match and not {".", ".."}.intersection(match["path"].split("/")):
        return value
    return ""


def checkout(value):
    """Resolve a path, an unambiguous project name or a credential-free Git URL."""
    value = str(value)
    if credential_free_remote(value):
        return value
    path = Path(value).expanduser()
    if not path.exists() and re.fullmatch(PROJECT_NAME, value):
        candidates = [Path.home() / root / value for root in ("projects", "Developer")]
        found = [p for p in candidates if (p / ".git").exists()]
        if len(found) > 1:
            raise ValueError(
                "Several checkouts match. Supply the full repository path."
            )
        if found:
            path = found[0]
    if path.is_dir():
        result = subprocess.run(
            ["git", "-C", path, "rev-parse", "--show-toplevel"],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return Path(result.stdout.strip()).resolve()
    raise ValueError(
        "Choose a Git checkout or an SSH or HTTPS repository URL without credentials"
    )


def _config(repo, key):
    result = subprocess.run(
        ["git", "-C", repo, "config", "--get", key],
        text=True,
        capture_output=True,
        check=False,
    )
    value = result.stdout.strip()
    return value if not result.returncode and value.isprintable() else ""


def prepare(value, branch, directory, *, bundle=True):
    """Freeze one branch without copying local edits, credentials or Git config.

    Image inspection consumes the same pinned manifests with bundle=False.
    """
    path = checkout(value)
    local = isinstance(path, Path)
    name = (
        path.name
        if local
        else _REMOTE.fullmatch(path)["path"].split("/")[-1].removesuffix(".git")
    )
    if not re.fullmatch(PROJECT_NAME, name):
        raise ValueError("Unsupported project directory name")
    if branch and (
        branch.startswith("-")
        or subprocess.run(
            ["git", "check-ref-format", "refs/heads/" + branch], check=False
        ).returncode
    ):
        raise ValueError("Invalid project branch")
    repo = directory / "source"
    archive = directory / "source.bundle"
    clone = ["git", "clone", "--quiet", "--bare", "--single-branch", "--no-tags"]
    if branch:
        clone += ["--branch", branch]
    subprocess.run([*clone, "--", path, repo], check=True, timeout=180)

    def git(*args, **kwargs):
        return subprocess.check_output(["git", "-C", repo, *args], **kwargs)

    ref = subprocess.run(
        ["git", "-C", repo, "symbolic-ref", "-q", "HEAD"],
        text=True,
        capture_output=True,
        check=False,
    ).stdout.strip()
    if not ref.startswith("refs/heads/") or branch and ref != "refs/heads/" + branch:
        raise ValueError("Select a branch instead of a tag or detached commit")
    branch = ref.removeprefix("refs/heads/")
    revision = git("rev-parse", ref, text=True).strip()
    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("Use a full checkout to create a self-contained Git bundle")
    origin = (
        credential_free_remote(_config(path, "remote.origin.url")) if local else path
    )
    dirty = local and bool(
        subprocess.check_output(
            [
                "git",
                "--no-optional-locks",
                "-C",
                path,
                "status",
                "--porcelain",
                "--untracked-files=normal",
                "--ignore-submodules=none",
            ]
        )
    )
    paths = git("ls-tree", "--name-only", ref).decode().splitlines()
    manifests = {
        key: git("show", f"{ref}:{key}") for key in project.MANIFESTS if key in paths
    }
    if bundle:
        git("bundle", "create", str(archive.resolve()), ref)
    identity = path if local else repo
    return Source(
        name,
        branch,
        revision,
        origin,
        archive,
        manifests,
        bucket=viper_bucket(repo, revision),
        dirty=dirty,
        user_name=_config(identity, "user.name"),
        user_email=_config(identity, "user.email"),
    )


def select_image(cloud, kind, choice, source=None):
    """Return the boot URL, seed revision and compatibility evidence for a launch."""
    for prefix in (
        "https://www.googleapis.com/compute/v1/",
        "https://compute.googleapis.com/compute/v1/",
    ):
        choice = choice.removeprefix(prefix)
    if choice in (DEFAULT[kind], IMAGES[kind]):
        return None, "", None
    if choice in DEFAULT.values():
        raise ValueError(f"Use --image {DEFAULT[kind]} on a {kind.upper()}")
    choice = choice.removeprefix(f"projects/{cloud.project}/global/images/")
    if choice.startswith(("projects/", "common-cu")):
        owner = "ubuntu-os-cloud" if kind == "cpu" else "deeplearning-platform-release"
        base = f"projects/{owner}/global/images/"
        name = choice.removeprefix(base)
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name) or not (
            name.startswith("ubuntu-2404-")
            if kind == "cpu"
            else name.startswith("common-cu") and "-ubuntu-2404-nvidia-" in name
        ):
            raise ValueError(f"Expected a compatible {owner} image")
        image = cloud.call(
            "https://compute.googleapis.com/compute/v1/" + base + name, missing=True
        )
        if (
            not image
            or image.get("status") != "READY"
            or image.get("deprecated")
            or image.get("architecture", "X86_64") != "X86_64"
        ):
            raise ValueError("Image must be ready, current and x86-64")
        return image["selfLink"], "", None
    if kind == "gpu":
        if choice != "auto":
            raise ValueError("Choose cuda or a named Google CUDA image for the L4")
        return None, "", None
    details = None
    if source:
        slug = ""
        if all(key in source.manifests for key in project.MANIFESTS):
            try:
                slug = project.project_slug(source.manifests)
            except (KeyError, ValueError):
                pass
            else:
                details = project.selection(
                    cloud,
                    slug,
                    source.manifests,
                    source.revision,
                    source.bundle.parent / "source",
                    choice,
                )
        if details is None:
            details = {
                "image": "Ubuntu 24.04",
                "project": source.name,
                "revision": source.revision,
                "link": None,
                "match": "fallback",
                "reason": "Missing or unsupported project image inputs.",
            }
        image = details["link"]
    elif choice == "auto":
        return None, "", None
    else:
        named = project.IMAGE_NAME.fullmatch(choice)
        slug = named["slug"] if named else choice
        image = project.selected(cloud, slug, name=choice if named else None)
    if choice != "auto" and (
        not image or choice not in (slug, image.rsplit("/", 1)[-1])
    ):
        raise ValueError(
            "No verified CPU image matches this selection. Use auto or ubuntu."
        )
    return image, details["revision"] if image and details else "", details


# A worker can launch another worker. Keep the runtime explicit so neither
# neighboring distributions nor extra files in the package travel to the VM.
_MODULES = (
    "__init__",
    "capacity_advisor",
    "cli",
    "cloud",
    "config",
    "environment",
    "examples",
    "gcp_setup",
    "git_access",
    "iap",
    "images",
    "leases",
    "lifecycle",
    "metadata",
    "network",
    "onboarding",
    "ownership",
    "preempt",
    "pricing",
    "progress",
    "project",
    "receipt",
    "recovery",
    "restore",
    "ssh_config",
    "viper_setup",
    "worker",
)


def tools():
    """Return the installed runtime resources, relative to the worker root."""
    scripts = (*project.RECIPE, "sync_environment.sh", "worker.sh")
    return sorted(
        [
            *(f"allocator/{name}.py" for name in _MODULES),
            *(f"allocator/scripts/{name}" for name in scripts),
            "allocator/compute-skus.csv",
            "allocator/nat.yaml",
        ]
    )


def package(directory, source=None):
    """Ship only the pinned bundle and recovery selected for this launch."""
    output = directory / "worker.tar"
    with tarfile.open(output, "w") as archive:
        for name in tools():
            path = ROOT / name
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"Missing or unsafe worker resource: {name}")
            archive.add(path, arcname=name, recursive=False)
        if source:
            archive.add(source.bundle, arcname="source.bundle", recursive=False)
            if source.recovery is not None:
                if source.recovery.is_symlink() or not source.recovery.is_file():
                    raise ValueError("Expected a regular recovery archive")
                archive.add(source.recovery, arcname="recovery.tar.gz", recursive=False)
    return output


def install(host, archive, source, *, cloud, seed, match, verbose=False):
    """Install the payload via IAP using the VM's attached identity for nested work."""
    vm, ssh, flags = host
    args = [config.render_for_worker(cloud.settings), vm["model"], str(int(seed))]
    if source:
        args += [
            source.name,
            source.branch,
            source.revision,
            source.origin,
            source.user_name,
            source.user_email,
            match,
        ]
    command = (
        f'set -eu; test "$(hostname -s)" = {shlex.quote(vm["name"])}; '
        'umask 077; mkdir -p "$HOME/tools"; mkdir "$HOME/tools/allocate"; '
        'cd "$HOME/tools/allocate"; tar -xf -; '
        f"ALLOCATE_VERBOSE={int(verbose)} bash allocator/scripts/worker.sh "
        + shlex.join(args)
    )
    progress.stage(
        "Installing worker tools and project" if source else "Installing worker tools"
    )
    with archive.open("rb") as stream:
        return progress.run_setup(
            [*ssh, "--command=" + command, *flags],
            stdin=stream,
            verbose=verbose,
        )
