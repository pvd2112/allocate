"""Resolve live targets, preserve paid runtime across stops and restore the same VM."""

import fcntl
import json
import re
import socket
import subprocess
import sys
import time
import uuid

from ssh_config import PREFIX as WORKLOAD
from ssh_config import role, sync

from . import leases, network, progress
from .cloud import Cloud, error_message
from .leases import deadline, timestamp
from .ownership import owner_id, owns
from .project import connection, ssh_route

ERRORS = (RuntimeError, ValueError, OSError, subprocess.SubprocessError)


def inventory(cloud):
    """Discover workers for this project and launch account only."""
    owner = owner_id(cloud)
    progress.stage("Checking VM status")
    output = subprocess.check_output(
        [
            "gcloud",
            "compute",
            "instances",
            "list",
            f"--project={cloud.project}",
            f"--account={cloud.account}",
            (
                "--format=json(name,id,zone,status,labels,creationTimestamp,machineType,"
                'metadata.items.filter("key~^allocate-owner$"),'
                "disks[].boot,disks[].diskSizeGb,lastStartTimestamp,lastStopTimestamp,"
                "scheduling,resourceStatus.scheduling.terminationTimestamp)"
            ),
        ]
    )
    result = []
    for vm in json.loads(output):
        labels = vm.get("labels") or {}
        if not owns(vm, owner) or not re.fullmatch(
            r"[0-9a-f]{32}", labels.get("allocate-lease", "")
        ):
            continue
        try:
            kind = role(vm["name"])
        except ValueError:
            continue
        if labels.get("workload") != WORKLOAD[kind]:
            continue
        vm["zone"] = vm["zone"].rsplit("/", 1)[-1]
        result.append(vm)
    return result


def remaining(vm, record):
    """Return remaining seconds, counting only time spent running."""
    if vm["status"] == "RUNNING":
        return max(0, deadline(vm) - int(time.time()))
    if vm["status"] != "TERMINATED":
        return None
    # A failed start may already have shortened maxRunDuration. Never subtract
    # the previous run twice. The saved budget belongs to exactly one boot.
    if (
        vm.get("lastStartTimestamp")
        and record.get("paused_boot") == timestamp(vm["lastStartTimestamp"])
        and "remaining" in record
    ):
        return record["remaining"]
    if vm.get("lastStartTimestamp") and vm.get("lastStopTimestamp"):
        end = deadline(vm)
        if record.get("deadline") and record.get("boot") == timestamp(
            vm["lastStartTimestamp"]
        ):
            end = min(end, record["deadline"])
        return max(0, end - timestamp(vm["lastStopTimestamp"]))
    return None


def clock(seconds):
    """Render an elapsed duration or an unavailable value."""
    if seconds is None:
        return "—"
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def local(cloud, vm):
    """Load only the local lease matching this project, VM and zone."""
    owner = owner_id(cloud)
    path = leases.path_for(vm["name"], owner)
    if not path.is_file():
        return {}
    rec = json.loads(path.read_text())
    if (
        rec.get("project") == cloud.project
        and rec.get("owner") == owner
        and owns(vm, owner)
        and rec.get("zone") == vm["zone"]
        and rec.get("name") == vm["name"]
        and rec.get("id") == str(vm["id"])
        and rec.get("disk_id")
        and rec.get("lease")
        and rec["lease"] == vm["labels"].get("allocate-lease")
    ):
        return rec
    return {}


def reported_time(vm, record):
    """Keep other workers visible if a schedule lacks timestamps."""
    try:
        return remaining(vm, record)
    except (KeyError, TypeError, ValueError):
        return None


def time_detail(cloud, vm, model):
    """Describe the live or paused runtime for a worker."""
    state = vm["status"]
    if state == "PENDING" and model == "FLEX_START":
        return "queued"
    if state not in ("RUNNING", "TERMINATED"):
        return state.lower()
    stopped = state == "TERMINATED"
    seconds = reported_time(vm, local(cloud, vm) if stopped else {})
    if stopped:
        return "stopped" if seconds is None else f"paused, {clock(seconds)} left"
    if seconds is None:
        return "time unavailable"
    if not seconds:
        return "limit reached"
    return f"up to {clock(seconds)}" if model == "SPOT" else f"{clock(seconds)} left"


def report_rows(cloud, targets):
    """Expand read-only filters in one pass. Keep ownership actions single-VM."""
    rows = inventory(cloud)
    matches = {}
    for vm in sorted(rows, key=lambda v: v["name"]):
        name = vm["name"]
        target = role(name)
        if not targets or target in targets or name in targets:
            matches.setdefault(target, []).append(vm)
    found = set(matches) | {vm["name"] for group in matches.values() for vm in group}
    missing = set(targets) - found
    if missing:
        raise ValueError("No matching VM for " + ", ".join(sorted(missing)))
    if not matches:
        print("No allocated VMs.")
    result = []
    for target, machines in matches.items():
        for vm in machines:
            label = vm["name"] if len(machines) > 1 or vm["name"] in targets else target
            result.append((target, label, vm))
    return result


def time_left(cloud, targets):
    """Print remaining runtime for each selected worker."""
    for _, label, vm in report_rows(cloud, targets):
        model = vm.get("scheduling", {}).get("provisioningModel", "UNKNOWN")
        print(
            f"{label}  {model.replace('_', '-').capitalize()} · {time_detail(cloud, vm, model)}"
        )


def status(cloud, targets):
    """Show current VM state and whether a matching local lease exists."""
    rows = report_rows(cloud, targets)
    if not rows:
        return
    print(
        "TARGET  STATE        MODEL       TIME LEFT  ZONE                   LOCAL  VM"
    )
    for target, _, vm in rows:
        rec = local(cloud, vm)
        state = "STOPPED" if vm["status"] == "TERMINATED" else vm["status"]
        model = vm["scheduling"]["provisioningModel"]
        print(
            f"{target:7} {state:12} {model:11} {clock(reported_time(vm, rec)):10} "
            f"{vm['zone']:22} {'yes' if rec else 'no':6} {vm['name']}"
        )
    if any(vm["status"] == "TERMINATED" for _, _, vm in rows):
        print("Stopped VMs retain their disks. Release them when finished.")


def select(cloud, short, name=None, *, rows=None, missing_ok=False):
    """Select exactly one worker, rejecting ambiguous short names."""
    rows = [
        vm
        for vm in (inventory(cloud) if rows is None else rows)
        if role(vm["name"]) == short and (name is None or vm["name"] == name)
    ]
    if len(rows) > 1:
        if name:
            raise RuntimeError(
                f"Multiple VMs named {name}. Check the zones in allocate status."
            )
        raise RuntimeError(
            f"Multiple {short} VMs. Use a full VM name from allocate status."
        )
    if not rows and name and not missing_ok:
        raise RuntimeError(f"No matching {short} VM named {name}.")
    return rows[0] if rows else None


def usage(vm, rec, duration, now):
    """Return wall time and billable compute seconds in the trailing window."""
    created = timestamp(vm["creationTimestamp"])
    started = timestamp(vm["lastStartTimestamp"])
    stopped = timestamp(vm["lastStopTimestamp"]) if vm.get("lastStopTimestamp") else 0
    runs = {int(k): v for k, v in rec.get("runs", {}).items()}
    # After a second stop the API exposes only the latest boot and stop.
    unknown_history = not rec and vm["status"] == "TERMINATED"
    resumed = unknown_history or any(k < started for k in runs) or 0 < stopped < started
    since = (
        max(created, now - duration) if duration else (started if resumed else created)
    )
    if (unknown_history and since < started) or (
        since < stopped < started and not runs
    ):
        raise ValueError(
            "Prior runtime unavailable. Check cost on the launch computer."
        )
    if vm["status"] == "RUNNING":
        runs[started] = now
    elif stopped >= started:
        runs[started] = stopped
    elif started not in runs:
        raise ValueError("Missing stop time. Check allocate status.")
    seconds = 0
    for begin, end in runs.items():
        overlap = max(0, min(now, end) - max(since, begin))
        # Compute Engine applies a one-minute minimum at each start.
        seconds += max(60, overlap) if since <= begin <= now else overlap
    return max(0, now - since), seconds


def cost(cloud, targets, duration):
    """Print compute and boot disk charges within the requested window."""
    from .pricing import price_list

    rows = report_rows(cloud, targets)
    if not rows:
        return
    now = int(time.time())

    def price_key(vm):
        if vm["status"] not in ("RUNNING", "TERMINATED") or not vm.get(
            "lastStartTimestamp"
        ):
            return None
        machine = vm["machineType"].rsplit("/", 1)[-1]
        region = vm["zone"].rsplit("-", 1)[0]
        model = vm["scheduling"]["provisioningModel"].lower()
        return machine, region, "standard" if model == "flex_start" else model

    workers = [(label, vm, price_key(vm)) for _, label, vm in rows]
    timings = {}
    for label, vm, key in workers:
        if key:
            try:
                timings[label] = usage(vm, local(cloud, vm), duration, now)
            except ValueError as error:
                raise ValueError(f"{label}  {error}") from error
    progress.stage("Looking up compute and disk prices")
    needed = {key for _, _, key in workers if key}
    rates = price_list(cloud, False, needed=needed)["prices"] if needed else {}
    for label, vm, key in workers:
        name = vm["name"]
        if not key:
            print(f"{label}  {vm['status']}  cost unavailable")
            continue
        machine, region, model = key
        proxy = vm["scheduling"]["provisioningModel"].lower() == "flex_start"
        hourly = rates.get(machine, {}).get(region, {}).get(model)
        monthly = rates["pd-balanced"].get(region)
        size = next((int(d["diskSizeGb"]) for d in vm["disks"] if d.get("boot")), None)
        if not (hourly and monthly and size):
            raise ValueError(
                f"Incomplete rates or boot disk size for {name} in {region}."
            )
        elapsed, compute = timings[label]
        usd = (hourly * compute + monthly * size * elapsed / 730) / 3600
        amount = "<$0.0001" if 0 < usd < 0.0001 else f"~${usd:.4f}"
        print(
            f"{label}  {clock(elapsed)}  {amount}"
            + (" (Standard rate)" if proxy else "")
        )


def connect(cloud, vm, *, announce=True, ready=False):
    """Verify an IAP connection and install the local SSH alias."""
    short = role(vm["name"])
    if vm.get("status") not in ("RUNNING", "allocated"):
        raise RuntimeError(
            f"{vm['name']} is {vm['status']}. Use allocate start {vm['name']} if stopped."
        )
    # gcloud establishes the instance-specific host key before the alias probe.
    if not ready:
        connection(cloud, vm)
    progress.stage(f"Verifying SSH for {short}")
    sync(
        short,
        vm["name"],
        str(vm["id"]),
        project=cloud.project,
        account=cloud.account,
        zone=vm["zone"],
    )
    if announce:
        print(f"Connect to {vm['name']} with\nssh {short}", file=sys.stderr)


def refresh(cloud, short, name):
    """Reconcile a local alias with a worker in the selected project."""
    vm = select(cloud, short, name)
    if vm is None:
        sync(short, project=cloud.project, account=cloud.account)
        print(f"No {short} VM in {cloud.project}.")
    elif vm["status"] == "TERMINATED":
        clear(cloud, short, vm["name"])
        print(f"{vm['name']} is stopped. Restart with allocate start {vm['name']}")
    else:
        try:
            connect(cloud, vm)
        except ERRORS:
            print(
                f"Direct connection: gcloud compute ssh {vm['name']} --tunnel-through-iap "
                f"--zone={vm['zone']} --account={cloud.account} --project={cloud.project}",
                file=sys.stderr,
            )
            raise


def clear(cloud, short, name):
    """Remove only the alias owned by the worker whose lifecycle changed."""
    try:
        sync(short, released=name, project=cloud.project, account=cloud.account)
    except ERRORS as error:
        print(f"Check the {short} SSH alias. {error}", file=sys.stderr)


def checked(cloud, record):
    """Verify the leased VM identity, schedule and network before changes."""
    progress.stage("Verifying VM and lease")
    vm, disk = leases.resources(cloud, "/zones/" + record["zone"], record["name"])
    if not vm:
        raise RuntimeError("VM disappeared. Check allocate status before retrying.")
    leases.verify(record, vm, disk, project=cloud.project, owner=owner_id(cloud))
    sched = vm["scheduling"]
    if (
        sched.get("provisioningModel") != record["model"]
        or sched.get("instanceTerminationAction") != "DELETE"
        or not sched.get("maxRunDuration", {}).get("seconds")
        or vm["networkInterfaces"][0].get("accessConfigs")
    ):
        raise RuntimeError(
            "Unexpected VM schedule, workload or network. Check the lease."
        )
    return vm


def change(cloud, record, action, body=None):
    """Submit one lifecycle operation, wait and verify the same lease."""
    scope = "/zones/" + record["zone"]
    url = f"{scope}/instances/{record['name']}/{action}?requestId={uuid.uuid4()}"
    verb = {
        "start": "Starting",
        "stop": "Stopping",
        "setScheduling": "Updating runtime for",
    }[action]
    progress.stage(f"{verb} {role(record['name'])} in {record['zone']}")
    op = cloud.call(url, "POST", body)
    result = cloud.wait(scope, op)
    if result.get("error"):
        raise RuntimeError(
            f"{action} failed for {record['name']}. {error_message(result['error'])}"
        )
    return checked(cloud, record)


def save_stop(rec, vm):
    """Record a completed boot and preserve the remaining runtime for retries."""
    budget = remaining(vm, rec)
    if budget is None:
        budget = max(0, deadline(vm) - int(time.time()))
    boot = timestamp(vm["lastStartTimestamp"])
    end = (
        timestamp(vm["lastStopTimestamp"])
        if vm.get("lastStopTimestamp")
        else int(time.time())
    )
    rec.setdefault("runs", {}).setdefault(str(boot), end)
    rec.update(
        status="stopped",
        remaining=budget,
        paused_boot=boot,
        deadline=None,
    )
    leases.save(rec)
    return budget


def stop(cloud, rec, vm):
    """Pause a worker and clear its matching alias while retaining the disk."""
    name = rec["name"]
    if vm["status"] == "RUNNING":
        vm = change(cloud, rec, "stop")
    if vm["status"] != "TERMINATED":
        raise RuntimeError(f"{name} is {vm['status']}. Check allocate status.")
    budget = save_stop(rec, vm)
    clear(cloud, role(name), name)
    print(f"Stopped {name}. {clock(budget)} left. Disk charges continue until release.")


def start(cloud, rec, vm):
    """Resume a worker within its saved runtime budget and refresh SSH."""
    name = rec["name"]
    region = rec["zone"].rsplit("-", 1)[0]
    if vm["status"] == "TERMINATED":
        # Persist the previous run before shortening maxRunDuration so retries
        # after a capacity failure never deduct the same run twice.
        budget = save_stop(rec, vm)
        if budget < 30:
            raise RuntimeError(
                "No usable runtime remains. Save the disk contents before releasing."
            )
        prior = vm["scheduling"]
        if budget > int(prior["maxRunDuration"]["seconds"]):
            raise RuntimeError("Lease duration changed. Check the VM schedule.")
        if budget != int(prior["maxRunDuration"]["seconds"]):
            schedule = {
                k: prior[k]
                for k in (
                    "provisioningModel",
                    "instanceTerminationAction",
                    "onHostMaintenance",
                    "automaticRestart",
                    "preemptionNoticeDuration",
                )
                if k in prior
            }
            schedule["maxRunDuration"] = {"seconds": str(budget)}
            vm = change(cloud, rec, "setScheduling", schedule)
        if (
            vm["status"] != "TERMINATED"
            or int(vm["scheduling"]["maxRunDuration"]["seconds"]) != budget
        ):
            raise RuntimeError(
                "Could not confirm the remaining runtime. Check allocate status."
            )
        rec["network"] = network.ensure(cloud, region, rec.get("nat", "ephemeral"))
        # Provisioning egress may take minutes. Recheck the target before starting it.
        checked(cloud, rec)
        vm = change(cloud, rec, "start")
    if vm["status"] != "RUNNING":
        raise RuntimeError(f"{name} is {vm['status']}. Check allocate status.")
    new_deadline = deadline(vm)
    rec.update(
        status="allocated",
        boot=timestamp(vm["lastStartTimestamp"]),
        deadline=new_deadline,
    )
    rec.pop("remaining", None)
    rec.pop("paused_boot", None)
    leases.save(rec)
    print(f"{name} running. {clock(remaining(vm, rec))} left.", flush=True)
    try:
        connect(cloud, dict(vm, zone=rec["zone"]))
    except ERRORS as exc:
        raise RuntimeError(
            f"{name} is running. Retry setup with allocate start {name}. {exc}"
        ) from exc


def local_name():
    """Return this host’s generated Allocate name when running on a worker."""
    name = socket.gethostname().split(".")[0]
    try:
        role(name)
    except ValueError:
        return None
    return name


def save_one(cloud, vm, *, dry_run=False):
    """Contact an exact running instance without changing the user's SSH aliases."""
    from .preempt import save_here

    name = vm["name"]
    short = role(name)
    progress.stage(
        f"Previewing {short} recovery" if dry_run else f"Saving {short} project"
    )
    if vm["status"] != "RUNNING":
        raise RuntimeError(f"{name} is {vm['status']}. Save requires a running VM.")
    ident = str(vm["id"])
    if not ident.isdigit():
        raise ValueError("Expected a numeric VM ID")
    if name == local_name():
        return save_here(dry_run=dry_run, instance_id=ident)
    ssh, flags = ssh_route(cloud, vm)
    command = (
        f'test "$(hostname -s)" = {name} && '
        f'exec "$HOME/.local/bin/allocate" save --instance-id {ident}'
        + (" --dry-run" if dry_run else "")
    )
    result = subprocess.run(
        [*ssh, "--verbosity=error", "--command=" + command, *flags],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if result.returncode:
        error = result.stderr.strip().splitlines()
        raise RuntimeError(
            error[-1][:500] if error else f"Unable to save {name} via IAP"
        )
    message = result.stdout.strip()
    if message not in (
        "skipped · no project",
        "skipped · clean checkout",
    ) and not message.startswith("preview · " if dry_run else "saved · "):
        raise RuntimeError(f"Unexpected save response from {name}")
    return message


def save(targets, *, dry_run=False, instance_id=None, cloud=None):
    """Save local work directly or route remote saves through the selected client."""
    from .preempt import save_here

    here = local_name()
    if instance_id:
        if not here or not instance_id.isdigit():
            raise ValueError(
                "A remote save requires an allocator VM and its numeric ID"
            )
        print(save_here(dry_run=dry_run, instance_id=instance_id))
        return
    if not targets and here:
        print(f"{role(here)}  {save_here(dry_run=dry_run)}")
        return
    if cloud is None:
        cloud = Cloud()
    rows = report_rows(cloud, targets)
    failed = False
    for _, label, vm in rows:
        if not targets and vm["status"] != "RUNNING":
            print(f"{label}  skipped · {vm['status'].lower()}")
            continue
        try:
            print(f"{label}  {save_one(cloud, vm, dry_run=dry_run)}", flush=True)
        except ERRORS as error:
            print(f"{label}  {error}", file=sys.stderr, flush=True)
            failed = True
    if failed:
        raise SystemExit(1)


def save_before_release(cloud, record, name):
    """Check lease identity before SSH. The delete path checks it again after saving."""
    owner = owner_id(cloud)
    leases.check_lease(record, name, project=cloud.project, owner=owner)
    vm, disk = leases.resources(cloud, "/zones/" + record["zone"], name)
    if not vm:
        return  # An expired VM can still have a lease to reconcile.
    leases.verify(record, vm, disk, project=cloud.project, owner=owner)
    try:
        result = save_one(cloud, dict(vm, zone=record["zone"]))
        if result == "skipped · no project" and record.get("code_project"):
            raise RuntimeError("The worker did not find the expected launch project")
        print(f"{role(name)}  {result}", flush=True)
    except ERRORS as error:
        raise RuntimeError(
            f"Warning: release cancelled. {error}\n"
            f"To delete without saving, run allocate release {name} --no-save"
        ) from error


def check_children(name, rows):
    """Keep the parent alive while it holds leases for nested workers."""
    children = sorted(
        v["name"] for v in rows if v["labels"].get("allocate-parent") == name
    )
    if children:
        raise RuntimeError(
            f"Release these workers from {name} first: " + ", ".join(children)
        )


def manage(cloud, action, target, *, no_save=False):
    """Serialize stop, start and release against a verified local lease."""
    if action not in ("stop", "start", "release"):
        raise ValueError("Choose stop, start or release.")
    rows = inventory(cloud) if action == "release" else None
    if target in WORKLOAD:
        vm = select(cloud, target, rows=rows)
        if not vm:
            raise RuntimeError(f"No {target} VM found. Check allocate status.")
        name = vm["name"]
    else:
        name = target
        short = role(name)
        # An expired worker may still have a local lease to reconcile.
        vm = select(cloud, short, name, rows=rows, missing_ok=action == "release")
    if rows is not None:
        check_children(name, rows)
    path = leases.path_for(name, owner_id(cloud))
    if not path.is_file():
        raise RuntimeError(
            f"No local lease for {name}. Use the account, project and computer that launched it."
        )
    with path.with_suffix(".lock").open("a") as lock:
        progress.stage(f"Waiting for the {role(name)} lease lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        progress.stage(f"Checking the {role(name)} lease")
        record = local(cloud, vm) if vm else None
        if vm and not record:
            raise RuntimeError(
                "No matching local lease. Check the VM identity and launch computer."
            )
        if action == "release":
            if not no_save:
                save_before_release(cloud, record or json.loads(path.read_text()), name)
            # A worker can launch a child while the parent is saving or waiting for the lock.
            check_children(name, inventory(cloud))
            released = leases.release(cloud, name)
            clear(cloud, role(name), name)
            print(f"Released {name} and its boot disk.", flush=True)
            gateway = released.get("network") or {}
            if gateway.get("nat"):
                print(network.after_release(cloud, released["region"], gateway))
        else:
            current = checked(cloud, record)
            if action == "stop":
                stop(cloud, record, current)
            else:
                start(cloud, record, current)
