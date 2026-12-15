"""Read checkout and remote diagnostics without changing Git or GitHub settings."""

import os
import re
import shlex
import subprocess
from pathlib import Path

from .worker import credential_free_remote


def _probe(repo, *args, missing_ok=False):
    """Return trimmed stdout or a safe failure reason, withholding command stderr."""
    env = dict(
        os.environ,
        GIT_TERMINAL_PROMPT="0",
        GH_PROMPT_DISABLED="1",
        GIT_OPTIONAL_LOCKS="0",
        GCM_INTERACTIVE="never",
        GIT_ALLOW_PROTOCOL="https:ssh",
        GIT_NO_LAZY_FETCH="1",
        GIT_ASKPASS="/usr/bin/false",
        SSH_ASKPASS_REQUIRE="never",
        GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UpdateHostKeys=no",
    )
    try:
        result = subprocess.run(
            args,
            check=False,
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return None, f"{args[0]} timed out"
    except FileNotFoundError:
        return None, f"{args[0]} unavailable"
    except OSError:
        return None, f"Cannot run {args[0]}"
    if missing_ok and result.returncode == 1:
        # These read-only Git probes use 1 for an absent key or reference.
        return "", ""
    if result.returncode:
        return None, f"{args[0]} check failed"
    return result.stdout.strip(), ""


def _github_slug(url):
    """Map a single credential-free GitHub remote to its repository API path."""
    match = re.fullmatch(
        r"(?:git@github\.com:|ssh://git@github\.com(?::22)?/|https://github\.com(?::443)?/)"
        r"([a-z0-9-]+/[a-z0-9_.-]+)",
        credential_free_remote(url or ""),
        re.IGNORECASE | re.ASCII,
    )
    if match:
        slug = match[1].removesuffix(".git")
        if slug.split("/")[1] not in {"", ".", ".."}:
            return slug
    return None


def inspect(repo: Path, *, push=False, github_account=None) -> list[dict]:
    """Report local snapshot readiness and optionally require verified GitHub push rights."""
    checks = []

    def add(name, status, detail, fix=""):
        """Append one diagnostic with a suggested command for any issue."""
        checks.append({"name": name, "status": status, "detail": detail, "fix": fix})

    def git(*args, missing_ok=False):
        """Run a read-only Git query in the selected checkout."""
        return _probe(repo, "git", *args, missing_ok=missing_ok)

    inside, reason = git("rev-parse", "--is-inside-work-tree")
    if inside != "true":
        add("repository", "error", reason or "Expected a Git worktree", "git status")
        return checks
    add("repository", "ok", "Git worktree detected")
    missing = []
    for key in ("user.name", "user.email"):
        value, reason = git("config", "--get", key, missing_ok=True)
        if reason:
            break
        if not value:
            missing.append(key)
    if reason:
        add("identity", "warning", reason, f"git config --get {key}")
    elif missing:
        add(
            "identity",
            "warning",
            "Missing Git settings: " + ", ".join(missing),
            "git config --local --edit",
        )
    else:
        add("identity", "ok", "Git name and email configured")

    branch, reason = git("symbolic-ref", "--quiet", "--short", "HEAD", missing_ok=True)
    if branch:
        add("branch", "ok", branch)
    elif reason:
        add("branch", "warning", reason, "git branch --show-current")
    else:
        add(
            "branch",
            "warning",
            "Select a branch with --branch when launching from detached HEAD",
            "git branch --list",
        )
    commit, reason = git(
        "rev-parse", "--verify", "--quiet", "HEAD^{commit}", missing_ok=True
    )
    if commit:
        add("commit", "ok", commit)
    else:
        add(
            "commit",
            "error",
            reason or "No readable HEAD commit",
            "git status" if reason else "git commit",
        )
    shallow, reason = git("rev-parse", "--is-shallow-repository")
    if shallow == "true":
        add(
            "history",
            "error",
            "Worker bundles require a full checkout",
            "git fetch --unshallow",
        )
    elif shallow != "false":
        add(
            "history",
            "warning",
            reason or "Could not verify checkout history",
            "git rev-parse --is-shallow-repository",
        )
    changes, reason = git("status", "--porcelain=v1", "-z", "--untracked-files=normal")
    if changes is None:
        add("worktree", "warning", reason, "git status")
    elif changes:
        add(
            "worktree",
            "warning",
            "Local changes detected. Snapshots include only committed files. "
            "Staged, unstaged and untracked changes stay local.",
            "git status --short",
        )
    else:
        add("worktree", "ok", "Clean worktree")

    remotes, reason = git("remote")
    names = (remotes or "").splitlines()
    if "origin" not in names:
        if remotes is None:
            add("remote", "warning", reason, "git remote")
        else:
            add("remote", "ok", "Local Git bundle. No origin configured.")
        if push and remotes is None:
            add("push", "error", reason, "allocate doctor git --push")
        elif push:
            add(
                "push",
                "error",
                "Push verification requires a GitHub origin",
                "git remote add origin git@github.com:OWNER/REPOSITORY.git",
            )
        return checks

    url, reason = git("remote", "get-url", "--", "origin")
    slug = _github_slug(url)
    if credential_free_remote(url or ""):
        add("remote", "ok", f"origin ({slug})" if slug else "origin")
        refs, reason = git(
            "-c",
            "credential.interactive=false",
            "-c",
            "credential.helper=",
            "ls-remote",
            "--",
            "origin",
            "HEAD",
        )
        if refs is None:
            add(
                "read",
                "warning",
                f"Remote read failed ({reason}). Local bundles remain available.",
                "git ls-remote -- origin HEAD",
            )
        else:
            add("read", "ok", "Remote readable")
    else:
        add(
            "remote",
            "warning",
            reason
            or "Use an SSH or HTTPS origin without embedded credentials. Local bundles remain available.",
            "allocate doctor git"
            if reason
            else "git remote set-url origin REPOSITORY_URL",
        )

    target = None
    if push:
        urls, reason = git("remote", "get-url", "--push", "--all", "--", "origin")
        target = _github_slug(urls)
        if reason:
            add("push", "error", reason, "allocate doctor git --push")
        elif not target:
            add(
                "push",
                "error",
                "Verification requires one credential-free GitHub.com push URL for origin",
                "git remote set-url --push origin git@github.com:OWNER/REPOSITORY.git",
            )
    if not (slug or target):
        return checks

    login, reason = _probe(
        repo, "gh", "api", "--hostname", "github.com", "user", "--jq", ".login"
    )
    auth_fix = "gh auth status --hostname github.com"
    verified = bool(login) and (
        not github_account or login.casefold() == github_account.casefold()
    )
    if not login:
        add("github", "warning", reason or "GitHub login unavailable", auth_fix)
    elif not verified:
        auth_fix = "gh auth switch --hostname github.com --user " + shlex.quote(
            github_account
        )
        add(
            "github",
            "warning",
            "Active GitHub account differs from requested account",
            auth_fix,
        )
    else:
        add("github", "ok", "GitHub authentication verified")
    if push and target:
        if not verified:
            add(
                "push",
                "error",
                reason or "GitHub account verification required",
                auth_fix,
            )
        else:
            endpoint = f"repos/{target}"
            allowed, reason = _probe(
                repo,
                "gh",
                "api",
                "--hostname",
                "github.com",
                endpoint,
                "--jq",
                ".permissions.push",
            )
            if allowed == "true":
                add("push", "ok", f"GitHub reports push permission for {target}")
            else:
                add(
                    "push",
                    "error",
                    reason or f"Push permission unconfirmed for {target}",
                    f"gh api --hostname github.com {endpoint} --jq .permissions",
                )
    return checks
