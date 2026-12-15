"""Resolve Allocate settings locally. Importing this module performs no I/O.

Use [gcp], [network], [github], [environment], [cpu] and [gpu] tables in
~/.config/allocate/config.toml or the selected repository's allocate.toml.
Settings are merged field by field. A worker keeps its own Google identity.
"""

import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    """Resolved values. Empty project and account allow offline diagnostics."""

    project: str = ""
    account: str = ""
    service_account: str = ""
    workflow_region: str = "us-east4"
    regions: tuple[str, ...] = ()
    nat: str = "ephemeral"
    image: str = "auto"
    cpu: dict = field(default_factory=dict)
    gpu: dict = field(default_factory=dict)
    github_account: str | None = None
    # Retain the result of the same discovery pass when init considers saving it.
    project_override: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self):
        for key, pattern in _RULES.items():
            value = getattr(self, key)
            if key in ("project", "account", "service_account") and value == "":
                continue
            if key == "github_account" and value is None:
                continue
            _validate(key, value, pattern)
        if not isinstance(self.regions, tuple):
            raise TypeError("Expected a tuple of regions")
        for region in self.regions:
            _validate("regions", region, _REGION)
        _options("cpu", self.cpu)
        _options("gpu", self.gpu)
        if self.service_account and not self.service_account.endswith(
            f"@{self.project}.iam.gserviceaccount.com"
        ):
            raise ValueError("gcp.service_account must belong to the selected project")
        if self.project and self.service_account == "":
            object.__setattr__(
                self,
                "service_account",
                f"allocate-worker@{self.project}.iam.gserviceaccount.com",
            )


class ContextError(ValueError):
    """gcloud could not establish whether an account or project is configured."""

    fix = "Run gcloud config list, then retry."


def _context():
    """Read the active local gcloud core settings without prompting."""
    try:
        output = subprocess.check_output(
            ["gcloud", "config", "list", "--format=json"],
            env={**os.environ, "CLOUDSDK_CORE_DISABLE_PROMPTS": "1"},
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=30,
        )
        data = json.loads(output)
    except FileNotFoundError:
        # Offline diagnostics handle a missing SDK separately.
        return {}
    except subprocess.TimeoutExpired as exc:
        raise ContextError(
            f"gcloud config list timed out after {exc.timeout}s."
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ContextError("gcloud config list failed.") from exc
    except ValueError as exc:
        raise ContextError("gcloud config list returned invalid JSON.") from exc
    core = data.get("core", {}) if isinstance(data, dict) else None
    if not isinstance(core, dict):
        raise ContextError("gcloud config list returned an invalid configuration.")
    return core


_NAME = r"[a-z][a-z0-9-]{0,61}[a-z0-9]|[a-z]"
_REGION = r"[a-z]+-[a-z]+[0-9]+"
_RULES = {
    "project": r"[a-z][a-z0-9-]{4,28}[a-z0-9]",
    "account": r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+",
    "service_account": r"[a-z0-9-]+@(?:[a-z0-9-]+\.)+gserviceaccount\.com",
    "github_account": r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?",
    "workflow_region": _REGION,
    "nat": r"ephemeral|existing",
    "image": _NAME,
}


def _validate(key, value, pattern):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"Invalid {key}")


def _options(kind, values):
    if not isinstance(values, dict):
        raise TypeError(f"Expected a [{kind}] table")
    for key, value in values.items():
        name = f"{kind}.{key}"
        if key == "spot":
            if not isinstance(value, bool):
                raise ValueError(f"Expected a boolean for {name}")
        elif key == "duration":
            _validate(name, value, r"[1-9][0-9]{0,9}[mhd]")
            seconds = int(value[:-1]) * {"m": 60, "h": 3600, "d": 86400}[value[-1]]
            if not 600 <= seconds <= 604800:
                raise ValueError(f"Choose 10m to 7d for {name}")
        elif key == "accelerator" and kind == "gpu":
            _validate(name, value, r"[Ll]4")
        elif key == "machine":
            _validate(name, value, _NAME)
        else:
            raise ValueError(f"Unknown setting {name}")


_SECTIONS = {
    "gcp": ("project", "account", "service_account", "workflow_region", "regions"),
    "network": ("nat",),
    "github": ("account",),
    "environment": ("image",),
}
_IDENTITY = ("project", "account", "service_account")


def _read(path):
    """Read the supported TOML sections into the fields used by Settings."""
    try:
        with path.open("rb") as stream:
            tables = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    values = {}
    for section, table in tables.items():
        if section not in (*_SECTIONS, "cpu", "gpu") or not isinstance(table, dict):
            raise ValueError(
                f"Expected a supported settings table for {section} in {path}"
            )
        if section in ("cpu", "gpu"):
            _options(section, table)
            values[section] = table
            continue
        for name, value in table.items():
            if name not in _SECTIONS[section]:
                raise ValueError(f"Unknown setting {section}.{name} in {path}")
            key = "github_account" if section == "github" else name
            if key == "regions":
                if not isinstance(value, list) or not value:
                    raise ValueError("Expected a nonempty gcp.regions list")
                for region in value:
                    _validate("gcp.regions", region, _REGION)
                value = tuple(value)
            else:
                _validate(f"{section}.{name}", value, _RULES[key])
            values[key] = value
    return values


def resolve(*, gcp_project=None, repository=None, discover=True) -> Settings:
    """Resolve CLI, repository, user and gcloud settings in descending priority."""
    values = _read(Path.home() / ".config/allocate/config.toml")
    worker = values.get("service_account")
    if repository is not None:
        local = _read(Path(repository) / "allocate.toml")
        if worker and values.get("account") == worker:
            # A checkout can carry the launch operator's identity. Nested
            # workers must continue using the identity assigned by the VM.
            for key in _IDENTITY:
                local.pop(key, None)
        for kind in ("cpu", "gpu"):
            values.setdefault(kind, {}).update(local.pop(kind, {}))
        values.update(local)
    if gcp_project is not None:
        _validate("gcp_project", gcp_project, _RULES["project"])
    if discover and (
        "account" not in values or not (gcp_project or values.get("project"))
    ):
        core = _context()
        for key in ("project", "account"):
            if key not in values and core.get(key) not in (None, "", "(unset)"):
                values[key] = core[key]
    if gcp_project is not None:
        values["project_override"] = gcp_project != values.get("project")
        values["project"] = gcp_project
    return Settings(**values)


def render_for_worker(settings: Settings) -> str:
    """Pass only project-local worker authentication and network routing to a VM."""
    if not settings.project or not settings.service_account:
        raise ValueError("Configure the worker project and service account")
    gcp = {
        "project": settings.project,
        "account": settings.service_account,
        "service_account": settings.service_account,
        "workflow_region": settings.workflow_region,
    }
    if settings.regions:
        gcp["regions"] = settings.regions
    lines = ["[gcp]", *(f"{key} = {json.dumps(value)}" for key, value in gcp.items())]
    return "\n".join([*lines, "", "[network]", f"nat = {json.dumps(settings.nat)}"])
