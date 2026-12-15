"""Verify and atomically maintain project-scoped CPU and GPU SSH aliases."""

import fcntl
import os
import pwd
import re
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

PREFIX = {kind: "allocate-" + kind for kind in ("cpu", "gpu")}


def role(name):
    """Identify an Allocate worker by its complete generated name."""
    for short, prefix in PREFIX.items():
        if re.fullmatch(rf"{prefix}-[0-9]+-[0-9]+", name):
            return short
    raise ValueError("Use cpu, gpu or a full Allocate VM name.")


def markers(short):
    """Return the exact delimiters for a managed alias."""
    if short not in PREFIX:
        raise ValueError("Use cpu or gpu.")
    return f"# BEGIN allocate {short}\n", f"# END allocate {short}\n"


def _identity(project, account):
    # OpenSSH expands percent tokens inside ProxyCommand before running the shell.
    return f"--project={project}", "--account=" + account.replace("%", "%%")


def update(config, block, short, *, project, account, released=None):
    """Edit just this client’s managed alias, preserving newer leases and user entries."""
    begin, end = markers(short)
    if begin in config or end in config:
        before, _, rest = config.partition(begin)
        old, found, after = rest.partition(end)
        if (
            not found
            or begin in after
            or end in before + after
            or not re.fullmatch(rf"Host {short}\n(?:    [^\n]+\n)+", old)
        ):
            raise ValueError(f"Check the {short} markers in ~/.ssh/config.")
        proxy = re.search(
            rf"^    ProxyCommand .+ compute start-iap-tunnel ({PREFIX[short]}-[0-9]+-[0-9]+) %p (.+)$",
            old,
            re.MULTILINE,
        )
        if not proxy:
            raise ValueError(f"Check the {short} proxy in ~/.ssh/config.")
        if not proxy[2].startswith(" ".join(_identity(project, account)) + " "):
            if block:
                raise ValueError(
                    f"The {short} alias belongs to a different project or account."
                )
            return config
        if released and released != proxy[1]:
            return config
        config = before + after
    elif not block:
        return config
    for hosts in re.findall(r"(?im)^[ \t]*host[ \t=]+([^\n]+)", config):
        if short in shlex.split(hosts.lower(), comments=True):
            raise ValueError(f"Found an unmanaged {short} alias. Check ~/.ssh/config.")
    # Keep global options global and put the specific alias before wildcard hosts.
    first = re.search(r"(?im)^(?:[ \t]*#[^\n]*\n)*[ \t]*(?:host|match)[ \t=]", config)
    pos = first.start() if first else len(config)
    prefix = config[:pos]
    if block and prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + block + config[pos:]


def alias(vm, instance_id, *, short, project, account, zone):
    """Build an IAP alias only after gcloud has verified the worker host key."""
    if role(vm) != short or not re.fullmatch(r"[0-9]+", instance_id or ""):
        raise ValueError(f"Unexpected {short} instance name or ID.")
    if (
        not re.fullmatch(r"[a-z0-9-]+", project or "")
        or not re.fullmatch(r"[a-zA-Z0-9@_.%+-]+", account or "")
        or not re.fullmatch(r"[a-z0-9-]+", zone or "")
    ):
        raise ValueError("Invalid project, account or zone for SSH.")
    host = f"compute.{instance_id}"
    keys = Path.home() / ".ssh/google_compute_known_hosts"
    if subprocess.run(
        ["ssh-keygen", "-F", host, "-f", keys], check=False, stdout=subprocess.DEVNULL
    ).returncode:
        raise RuntimeError(
            f"Missing verified host key for {vm}. Connect with gcloud compute ssh first."
        )
    gcloud = shutil.which("gcloud")
    if not gcloud:
        raise RuntimeError("Google Cloud CLI is missing from PATH.")
    proxy = shlex.join(
        [
            gcloud,
            "compute",
            "start-iap-tunnel",
            vm,
            "%p",
            *_identity(project, account),
            f"--zone={zone}",
            "--listen-on-stdin",
            "--verbosity=error",
        ]
    )
    user = pwd.getpwuid(os.getuid()).pw_name
    begin, end = markers(short)
    return f"""{begin}Host {short}
    HostName {host}
    HostKeyAlias {host}
    User {user}
    StrictHostKeyChecking yes
    ForwardAgent no
    IdentityFile ~/.ssh/google_compute_engine
    IdentitiesOnly yes
    UserKnownHostsFile ~/.ssh/google_compute_known_hosts
    CheckHostIP no
    ProxyCommand {proxy}
{end}"""


def sync(
    short, vm=None, instance_id=None, *, project, account, zone=None, released=None
):
    """Verify a candidate SSH configuration and install it under a directory lock."""
    block = (
        alias(vm, instance_id, short=short, project=project, account=account, zone=zone)
        if vm
        else ""
    )
    path = Path.home() / ".ssh/config"
    if not block and not path.exists():
        return
    path.parent.mkdir(mode=0o700, exist_ok=True)
    # Lock the directory rather than the config inode replaced at commit.
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("Refusing to replace a symlink at ~/.ssh/config.")
        original = path.read_bytes() if path.exists() else b""
        result = update(
            original.decode(),
            block,
            short,
            project=project,
            account=account,
            released=released,
        ).encode()
        if not vm and result == original:
            return
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            candidate = Path(tmp) / "config"
            candidate.write_bytes(result)
            candidate.chmod(0o600)
            command = ["ssh", "-G", "-F", candidate, short]
            if vm:
                # Test the candidate itself, with no forwarded agent or reused socket.
                command = [
                    "ssh",
                    "-F",
                    candidate,
                    "-S",
                    "none",
                    "-a",
                    "-T",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=10",
                    short,
                    "hostname -s",
                ]
            check = subprocess.run(
                command,
                check=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
                text=True,
            )
            if check.returncode:
                raise RuntimeError(check.stderr.strip() or f"SSH failed for {short}")
            if vm and check.stdout.strip() != vm:
                raise RuntimeError(f"SSH returned the wrong host for {short}.")
            if result != original:
                if (path.read_bytes() if path.exists() else b"") != original:
                    raise RuntimeError(
                        "SSH configuration changed during verification. Retry."
                    )
                os.replace(candidate, path)
    finally:
        os.close(directory)
