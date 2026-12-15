"""Discover the current checkout and share checks between init and doctor."""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import config, gcp_setup, git_access, iap, network, viper_setup, worker
from .capacity_advisor import placement_regions
from .cloud import ApiError, Cloud

ERRORS = (ValueError, OSError, RuntimeError, subprocess.SubprocessError)


def repository(value=None):
    """Resolve the local checkout. An explicit URL never inherits the caller's repo."""
    if value:
        root = worker.checkout(value)
        return root if isinstance(root, Path) else None
    here = Path.cwd()
    return next((p for p in (here, *here.parents) if (p / ".git").exists()), None)


def _finding(name, detail, status="ok", fix=""):
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def _identity(args, settings, repo, interactive):
    """Use native gcloud sign-in and project discovery only during interactive init."""
    if not interactive or not shutil.which("gcloud"):
        return settings
    if not settings.account and input("Sign in with gcloud? [y/N] ").lower() in {
        "y",
        "yes",
    }:
        subprocess.run(["gcloud", "auth", "login"], check=True)
        settings = config.resolve(gcp_project=args.gcp_project, repository=repo)
    if settings.account and not settings.project:
        projects = subprocess.check_output(
            [
                "gcloud",
                "projects",
                "list",
                "--account=" + settings.account,
                "--format=value(projectId)",
                "--quiet",
            ],
            text=True,
            timeout=30,
        ).splitlines()
        if projects:
            chosen = projects[0]
            if len(projects) > 1:
                print("Available projects", *projects, sep="\n  ")
                chosen = input("Google Cloud project ID: ").strip()
                if chosen not in projects:
                    raise ValueError("Choose a project listed by gcloud.")
            settings = config.resolve(gcp_project=chosen, repository=repo)
    return settings


def _remember(settings, repo, apply):
    """Persist only a project chosen outside the active configuration."""
    if config.resolve(repository=repo).project == settings.project:
        return []
    path = Path.home() / ".config/allocate/config.toml"
    if path.exists() or (repo and (repo / "allocate.toml").exists()):
        return [
            _finding(
                "Defaults",
                "Using the override for this invocation only.",
                "warning",
                "Set project under [gcp] in your Allocate configuration to keep it.",
            )
        ]
    if apply:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open("x", encoding="utf-8") as target:
            target.write(f'[gcp]\nproject = "{settings.project}"\n')
    return [
        _finding(
            "Defaults",
            ("Saved " if apply else "Would save ")
            + settings.project
            + " in "
            + str(path),
        )
    ]


def _network(cloud, apply):
    """Check the same private route and setup plans used by worker provisioning."""
    results = []
    setup = [(iap, "IAP")]
    if cloud.settings.nat == "ephemeral":
        setup.append((network, "NAT cleanup"))
    for module, name in setup:
        try:
            if apply:
                changed = module.setup(cloud)
                results.append(_finding(name, "Configured" if changed else "Ready"))
            elif module.ready(cloud):
                results.append(_finding(name, "Ready"))
            else:
                results.append(
                    _finding(name, "Setup required", "error", "allocate init --admin")
                )
        except ERRORS as exc:
            limited = not apply and (
                isinstance(exc, PermissionError)
                or (isinstance(exc, ApiError) and exc.status == 403)
            )
            results.append(
                _finding(
                    name,
                    ("Unverified · " if limited else "") + str(exc),
                    "warning" if limited else "error",
                    "allocate init --admin --plan",
                )
            )
    for region in placement_regions(cloud.settings, "cpu"):
        try:
            route = network.egress(cloud, region, cloud.settings.nat)
            results.append(
                _finding(region, route.get("nat") or "Ephemeral NAT on demand")
            )
        except ERRORS as exc:
            results.append(
                _finding(region, str(exc), "error", f"allocate nat inspect {region}")
            )
    return results


def _image(repo, cloud):
    """Use the exact launch revision and image selector without making a Git bundle."""
    with tempfile.TemporaryDirectory() as directory:
        source = worker.prepare(str(repo), None, Path(directory), bundle=False)
        image, _, details = worker.select_image(
            cloud, "cpu", cloud.settings.image, source
        )
        details = details or {}
        return [
            _finding(
                "CPU image",
                " · ".join(
                    filter(
                        None,
                        [
                            details.get("image") or image or "Ubuntu 24.04",
                            details.get("match"),
                            details.get("reason"),
                        ],
                    )
                ),
            )
        ]


def _emit(rows, as_json):
    """Report every check, retaining actionable errors even in a partial run."""
    passed = all(row["status"] != "error" for row in rows)
    if as_json:
        print(json.dumps({"ok": passed, "checks": rows}, indent=2))
    else:
        labels = {"ok": "✓", "warning": "!", "error": "×"}
        for row in rows:
            print(f"{labels[row['status']]} {row['name']:<19} {row['detail']}")
            if row.get("fix"):
                print("  " + row["fix"])
    return 0 if passed else 1


def _auth_timeout(error):
    return _finding(
        "Google Cloud",
        f"gcloud timed out after {error.timeout}s.",
        "error",
        "Run gcloud auth list, then retry.",
    )


def configuration_error(error, as_json):
    """Use the same output format for configuration and provider failures."""
    if isinstance(error, subprocess.TimeoutExpired):
        return _emit([_auth_timeout(error)], as_json)
    if isinstance(error, config.ContextError):
        return _emit([_finding("Google Cloud", str(error), "error", error.fix)], as_json)
    return _emit(
        [
            _finding(
                "Configuration",
                str(error),
                "error",
                "Check allocate.toml and ~/.config/allocate/config.toml, then run allocate doctor.",
            )
        ],
        as_json,
    )


def run(args, settings, repo):
    """Run requested checks. Only init can change settings or install infrastructure."""
    initialize = args.kind == "init"
    apply = initialize and not args.plan
    interactive = (
        apply and not args.non_interactive and not args.json and sys.stdin.isatty()
    )
    section = getattr(args, "section", None)
    rows = []

    def check(name, fix, probe, *params, **options):
        try:
            findings = probe(*params, **options)
        except ERRORS as exc:
            findings = [_finding(name, str(exc), "error", fix)]
        rows.extend(findings)
        return all(item["status"] != "error" for item in findings)

    if section in (None, "git") and repo:
        check(
            "Git",
            "git status",
            git_access.inspect,
            repo,
            push=args.push,
            github_account=settings.github_account,
        )
    if not repo and (
        args.push
        or section in ("git", "image", "viper")
        or getattr(args, "viper", False)
    ):
        rows.append(
            _finding("Repository", "Run inside a Git checkout.", "error", "git status")
        )
        return _emit(rows, args.json)
    if section == "git":
        return _emit(rows, args.json)

    try:
        settings = _identity(args, settings, repo, interactive)
        if not settings.account and not shutil.which("gcloud"):
            raise FileNotFoundError("gcloud")
        if not settings.account:
            rows.append(
                _finding(
                    "Account",
                    "No active Google Cloud account.",
                    "error",
                    "gcloud auth login",
                )
            )
        if not settings.project:
            rows.append(
                _finding(
                    "Project",
                    "Choose a Google Cloud project.",
                    "error",
                    "allocate init --gcp-project PROJECT_ID",
                )
            )
        if not settings.account or not settings.project:
            return _emit(rows, args.json)
        cloud = Cloud(settings)
        rows.append(_finding("Google Cloud", f"{cloud.project} · {cloud.account}"))
    except FileNotFoundError:
        rows.append(
            _finding(
                "Google Cloud CLI",
                "Install gcloud.",
                "error",
                "https://cloud.google.com/sdk/docs/install",
            )
        )
        return _emit(rows, args.json)
    except config.ContextError as exc:
        rows.append(_finding("Google Cloud", str(exc), "error", exc.fix))
        return _emit(rows, args.json)
    except subprocess.TimeoutExpired as exc:
        rows.append(_auth_timeout(exc))
        return _emit(rows, args.json)
    except ERRORS as exc:
        rows.append(_finding("Google Cloud", str(exc), "error", "gcloud auth login"))
        return _emit(rows, args.json)

    admin = apply and args.admin
    if admin and cloud.account == cloud.service_account:
        rows.append(
            _finding(
                "Administrator",
                "Sign in as a project administrator.",
                "error",
                "gcloud auth login",
            )
        )
        return _emit(rows, args.json)

    ready = True
    if section in (None, "gcp"):
        ready = check(
            "Cloud setup",
            "allocate doctor gcp",
            gcp_setup.initialize,
            cloud,
            apply=admin,
        )
    if section in (None, "network"):
        check("Network", "allocate doctor network", _network, cloud, admin and ready)
    if repo and section in (None, "viper"):
        if initialize and args.viper:
            check(
                "VIPER",
                "allocate doctor viper",
                viper_setup.initialize,
                repo,
                cloud,
                apply=apply and ready,
            )
        else:
            check("VIPER", "allocate doctor viper", viper_setup.inspect, repo, cloud)
    if repo and section in (None, "image"):
        check("Image", "allocate image list", _image, repo, cloud)
    if initialize and (args.gcp_project or interactive) and (ready or not apply):
        check(
            "Defaults",
            "allocate init --plan",
            _remember,
            settings,
            repo,
            apply and ready,
        )
    return _emit(rows, args.json)
