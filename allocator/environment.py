"""Summarize the pinned checkout and the environment installed on the worker."""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path


def _manifest(repo, revision, name):
    result = subprocess.run(
        ["git", "--no-replace-objects", "show", f"{revision}:{name}"],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        return {}
    try:
        return tomllib.loads(result.stdout.decode())
    except ValueError:
        return {}


def valid_bucket_name(name):
    """Accept the single-component GCS bucket names used in VIPER destinations."""
    return isinstance(name, str) and bool(
        re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,61}[a-z0-9]", name)
    )


def viper_settings(data):
    """Validate VIPER's optional cloud destination for setup, receipts and recovery."""
    storage = data.get("storage", {})
    remote = data.get("viper_cloud", {})
    if not isinstance(storage, dict) or not isinstance(remote, dict):
        raise TypeError("Expected storage and viper_cloud tables")
    destination = storage.get("destination", "local")
    if not isinstance(destination, str) or (
        destination != "local"
        and not re.fullmatch(r"viper://[a-z][a-z0-9_-]*/[a-z][a-z0-9_-]*", destination)
    ):
        raise ValueError("Invalid storage.destination")
    if "viper_cloud" not in data and destination == "local":
        return None, "", destination
    name = remote.get("bucket")
    if remote.get("provider") != "gcs" or not valid_bucket_name(name):
        raise ValueError("Expected a GCS provider and bucket in viper_cloud")
    prefix = remote.get("prefix", "viper")
    if (
        not isinstance(prefix, str)
        or any(part in ("", ".", "..") for part in prefix.split("/"))
        or "\\" in prefix
        or not prefix.isprintable()
    ):
        raise ValueError("Invalid viper_cloud.prefix")
    return name, prefix, destination


def viper_bucket(repo, revision):
    """Use the same committed destination for the launch receipt and recovery."""
    try:
        return viper_settings(_manifest(repo, revision, "viper.toml"))[0]
    except (TypeError, ValueError):
        return None


def libraries(project, installed):
    """Match direct requirements to installed distributions without printing URLs."""

    def normalized(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    dependencies = project.get("dependencies") if isinstance(project, dict) else None
    if not isinstance(dependencies, list):
        return []
    versions = {normalized(name): version for name, version in installed if name}
    result = {}
    for req in dependencies:
        if not isinstance(req, str):
            continue
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", req)
        if match and (version := versions.get(normalized(match[1]))):
            result[normalized(match[1])] = f"{match[1]} {version}"
    return list(result.values())


# Use the project's interpreter to read installed metadata without importing
# project code. The worker's system Python handles TOML even for older projects.
_METADATA = """
import importlib.metadata as metadata
import json
import platform
packages = [d.metadata for d in metadata.distributions()]
print(json.dumps([platform.python_version(), [(p["Name"], p["Version"]) for p in packages]]))
"""


def report(repo, revision, *, python):
    """Print the launch destination and optional versions from the project interpreter."""
    if bucket := viper_bucket(repo, revision):
        print(f"VIPER bucket · gs://{bucket}")
    if not python:
        return
    interpreter = repo / ".venv/bin/python"
    if not interpreter.is_file():
        print("Environment ready")
        return
    data = subprocess.check_output([interpreter, "-IB", "-c", _METADATA], cwd=repo)
    # A site startup hook can write its own line before the metadata.
    try:
        version, installed = json.loads(data.splitlines()[-1])
    except (IndexError, ValueError):
        print("Environment ready · Package details unavailable")
        return
    unit = "package" if len(installed) == 1 else "packages"
    print(f"Environment ready · {len(installed)} {unit} · Python {version}")
    # Sync consumes restored edits too. Only the VIPER destination stays pinned.
    manifest = repo / "pyproject.toml"
    if manifest.is_symlink() or not manifest.is_file():
        return
    try:
        with manifest.open("rb") as stream:
            project = tomllib.load(stream).get("project")
    except (OSError, ValueError):
        return
    if names := libraries(project, installed):
        print("Libraries · " + " · ".join(names))


if __name__ == "__main__":
    marker = Path(__file__).resolve().parents[1] / "launch-revision"
    revision = marker.read_text().strip() if marker.is_file() else "HEAD"
    report(Path.cwd(), revision, python="--python" in sys.argv)
