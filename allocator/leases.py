"""Bounded placement and immutable ownership checks for one disposable VM."""

import datetime as dt
import json
import os
import re
import secrets
import socket
import sys
import time
import uuid
from pathlib import Path

from . import capacity_advisor as advisor
from . import network, progress
from .cloud import error_message
from .ownership import attribute, owner_id, owns
from .ssh_config import PREFIX, role

STATE = Path.home() / ".local/state/allocate/leases"
NOTICE_SECONDS = 120
IMAGES = {
    "cpu": "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64",
    "gpu": "projects/deeplearning-platform-release/global/images/common-cu129-ubuntu-2404-nvidia-580-v20261208",
}


def timestamp(value):
    """Convert a Compute Engine timestamp to Unix seconds."""
    return int(dt.datetime.fromisoformat(value).timestamp())


def deadline(vm):
    """Read the provider cutoff or derive it from the current boot."""
    schedule = vm.get("scheduling", {})
    cutoff = (
        vm.get("resourceStatus", {}).get("scheduling", {}).get("terminationTimestamp")
        or schedule.get("terminationTime")
        or vm.get("terminationTimestamp")
    )
    if cutoff:
        return timestamp(cutoff)
    return timestamp(vm["lastStartTimestamp"]) + int(
        schedule["maxRunDuration"]["seconds"]
    )


def path_for(name, owner):
    """Return a lease path only for a generated Allocate worker name."""
    role(name)
    if not re.fullmatch("[0-9a-f]{32}", owner):
        raise ValueError("Invalid lease owner")
    return STATE / owner / (name + ".json")


def save(record):
    """Atomically persist ownership, placement and runtime information."""
    path = path_for(record["name"], record["owner"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n")
    os.replace(tmp, path)


def insert_body(
    req,
    name,
    lease,
    zone,
    subnet,
    *,
    service_account,
    owner,
    repository_id=None,
    queue_seconds=0,
):
    """Build a bounded private VM with an auto-deleted boot disk."""
    scheduling = {
        "provisioningModel": req.model,
        "automaticRestart": False,
        "instanceTerminationAction": "DELETE",
        "maxRunDuration": {"seconds": str(req.seconds)},
    }
    if req.model == "SPOT":
        scheduling["preemptionNoticeDuration"] = {"seconds": str(NOTICE_SECONDS)}
    if req.model != "STANDARD" or req.kind == "gpu":
        scheduling["onHostMaintenance"] = "TERMINATE"
    body = {
        "name": name,
        "tags": {"items": [network.SSH_TAG]},
        "machineType": f"zones/{zone}/machineTypes/{req.machine}",
        "labels": {
            "workload": PREFIX[req.kind],
            "allocate-lease": lease,
            "allocate-owner": owner,
        },
        "metadata": {"items": [{"key": "allocate-owner", "value": owner}]},
        "disks": [
            {
                "boot": True,
                "autoDelete": True,
                "initializeParams": {
                    "diskName": name,
                    "diskSizeGb": str(req.disk),
                    "sourceImage": req.image or IMAGES[req.kind],
                    "diskType": f"zones/{zone}/diskTypes/pd-balanced",
                },
            }
        ],
        "networkInterfaces": [{"subnetwork": subnet}],
        "serviceAccounts": [
            {
                "email": service_account,
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"],
            }
        ],
        "scheduling": scheduling,
    }
    if repository_id:
        body["metadata"]["items"].append(
            {"key": "allocate-repository", "value": repository_id}
        )
    # The parent holds the only local lease for a nested worker.
    parent = socket.gethostname().split(".")[0]
    try:
        role(parent)
    except ValueError:
        pass
    else:
        body["labels"]["allocate-parent"] = parent
    if req.build_source or req.test_image:
        # Setup machines only need public packages. Give them no cloud identity.
        del body["serviceAccounts"]
    elif not service_account:
        raise ValueError("Configure a worker service account before provisioning.")
    if req.build_source:
        body["disks"].append(
            {
                "boot": False,
                "deviceName": "image-target",
                "autoDelete": True,
                "initializeParams": {
                    **body["disks"][0]["initializeParams"],
                    "diskName": name + "-target",
                    "sourceImage": req.build_source,
                },
            }
        )
    if req.kind == "gpu":
        body["guestAccelerators"] = [
            {
                "acceleratorType": f"zones/{zone}/acceleratorTypes/nvidia-l4",
                "acceleratorCount": 1,
            }
        ]
        body["metadata"]["items"].append(
            {"key": "install-nvidia-driver", "value": "True"}
        )
    if req.model == "FLEX_START":
        body["params"] = {"requestValidForDuration": {"seconds": str(queue_seconds)}}
        body["reservationAffinity"] = {"consumeReservationType": "NO_RESERVATION"}
    return body


def resources(cloud, scope, name):
    """Fetch the VM and matching boot disk in one project and zone."""
    return (
        cloud.call(f"{scope}/instances/{name}", missing=True),
        cloud.call(f"{scope}/disks/{name}", missing=True),
    )


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip(" \t\n\r\v\f"))


def check_lease(record, name, *, project, owner):
    """Reject foreign records before using their zone or contacting a worker."""
    if (
        not isinstance(record, dict)
        or record.get("name") != name
        or not _nonblank(project)
        or record.get("project") != project
        or record.get("owner") != owner
    ):
        raise RuntimeError("Wrong lease for this project and account")


def _matches(resource, name, expected_id):
    """Compute resource IDs are decimal strings, including on the stored lease."""
    return (
        isinstance(resource, dict)
        and isinstance(expected_id, str)
        and expected_id.isascii()
        and expected_id.isdecimal()
        and resource.get("name") == name
        and resource.get("id") == expected_id
    )


def _attached(attachment, source, *, boot):
    """Compute can omit boot on a secondary disk. Auto-delete must be explicit."""
    return (
        isinstance(attachment, dict)
        and attachment.get("boot", False) is boot
        and attachment.get("autoDelete") is True
        and attachment.get("source") == source
    )


def verify(record, vm, disk, *, project, owner):
    """Require the expected project, worker label, lease and disk identities."""
    name = record["name"]
    check_lease(record, name, project=project, owner=owner)
    if not _matches(vm, name, record.get("id")) or not _matches(
        disk, name, record.get("disk_id")
    ):
        raise RuntimeError("Instance or disk identity changed, refusing to act")

    labels = vm.get("labels")
    attachments = vm.get("disks")
    link = disk.get("selfLink")
    if (
        not isinstance(labels, dict)
        or not owns(vm, owner)
        or attribute(vm, "allocate-repository") != record.get("repository_id")
        or labels.get("workload") != PREFIX[role(name)]
        or not isinstance(record.get("lease"), str)
        or not re.fullmatch("[0-9a-f]{32}", record["lease"])
        or labels.get("allocate-lease") != record["lease"]
        or not _nonblank(link)
        or not isinstance(attachments, list)
        or len(attachments) != (2 if record.get("build_source") else 1)
        or not _attached(attachments[0], link, boot=True)
    ):
        raise RuntimeError("Instance or disk identity changed, refusing to act")
    if record.get("build_source"):
        extra = attachments[1]
        if (
            not _attached(extra, link + "-target", boot=False)
            or extra.get("deviceName") != "image-target"
        ):
            raise RuntimeError("Image target changed, refusing to act")


def release(cloud, name):
    """Delete a verified worker and confirm removal of its attached disks."""
    progress.stage("Checking VM and disk ownership")
    owner = owner_id(cloud)
    path = path_for(name, owner)
    if not path.is_file():
        raise RuntimeError("No local lease for this project and account.")
    record = json.loads(path.read_text())
    check_lease(record, name, project=cloud.project, owner=owner)
    scope = "/zones/" + record["zone"]
    vm, disk = resources(cloud, scope, name)
    if vm:
        verify(record, vm, disk, project=cloud.project, owner=owner)
        if record.get("build_source"):
            target = cloud.call(f"{scope}/disks/{name}-target")
            if not _matches(target, name + "-target", record.get("target_id")):
                raise RuntimeError("Image target disk was replaced")
        kind = role(name).upper()
        progress.stage(f"Deleting {kind} in {record['zone']}")
        op = cloud.call(f"{scope}/instances/{name}", "DELETE")
        result = cloud.wait(scope, op)
        if result.get("error"):
            raise RuntimeError(error_message(result["error"]))
    elif record["status"] == "requesting":
        raise RuntimeError(f"Create outcome still unknown. Inspect {path}")
    progress.stage("Verifying VM and disk removal")
    for _ in range(30):
        vm, disk = resources(cloud, scope, name)
        if vm:
            progress.stage("Waiting for VM removal")
        elif disk:
            progress.stage("Waiting for boot disk removal")
        elif record.get("build_source") and cloud.call(
            f"{scope}/disks/{name}-target", missing=True
        ):
            progress.stage("Waiting for image disk removal")
        else:
            record["status"] = "released"
            save(record)
            return {
                "name": name,
                "status": "released",
                "network": record.get("network"),
                "region": record["zone"].rsplit("-", 1)[0],
            }
        time.sleep(2)
    raise RuntimeError(f"VM or disk still present. Inspect {path}")


def admit(cloud, req, report, *, check_cancel=None):
    """Attempt ranked placements, retrying only verified capacity rejections."""
    lease = uuid.uuid4().hex
    if report.get("project") != cloud.project:
        raise RuntimeError("Placement belongs to a different project.")
    if not (req.build_source or req.test_image or cloud.service_account):
        raise ValueError("Configure a worker service account before provisioning.")
    prefix = PREFIX[req.kind]
    name = f"{prefix}-{int(time.time())}-{secrets.randbits(48)}"
    record = {
        "project": cloud.project,
        "owner": owner_id(cloud),
        "name": name,
        "lease": lease,
        "attempts": [],
        "model": req.model,
        "seconds": req.seconds,
        "machine": req.machine,
        "image": req.image or IMAGES[req.kind],
        "build_source": req.build_source,
        "nat": req.nat,
    }
    for field in ("code_project", "branch", "revision", "repository_id"):
        if field in report:
            record[field] = report[field]
    if req.model == "SPOT":
        record["preemption_notice_seconds"] = NOTICE_SECONDS
    tried = set()
    # Try available zones first. A wait budget is shared by the entire launch.
    queue_budget = req.flex_wait if req.model == "FLEX_START" else 0
    refreshes = 0
    while True:
        if check_cancel:
            check_cancel()
        candidate = next((x for x in report["ranked"] if x["zone"] not in tried), None)
        if len(tried) >= 9:
            if not queue_budget:
                raise RuntimeError("Allocation attempt limit reached")
            candidate = None
        queue_seconds = 0
        if queue_budget and not candidate and tried:
            # Reuse only a zone with a definitive, verified capacity rejection.
            candidate = next((x for x in report["ranked"] if x["zone"] in tried), None)
            queue_seconds = queue_budget
        if not candidate:
            reasons = [f"{r} · {why}" for r, why in report["excluded"].items()]
            if tried:
                reasons.append("Tried " + ", ".join(sorted(tried)))
            raise RuntimeError("\n".join(["No eligible placements remain.", *reasons]))
        zone = candidate["zone"]
        scope = "/zones/" + zone
        region = candidate["region"]
        gateway = network.ensure(cloud, region, req.nat)
        if any(resources(cloud, scope, name)):
            raise RuntimeError("Unexpected existing VM or boot disk")
        if time.time() - candidate["checked_at"] >= advisor.ADVICE_TTL:
            refreshes += 1
            if refreshes > 3:
                raise RuntimeError("Capacity advice kept expiring before allocation")
            report = advisor.plan(cloud, req)
            continue
        if queue_seconds:
            print(
                f"Flex-start: waiting up to {queue_seconds}s for {zone}",
                file=sys.stderr,
            )
            queue_budget = 0
        if check_cancel:
            check_cancel()
        tried.add(zone)
        attempt = {
            "placement": candidate,
            "network": gateway,
            "queue_seconds": queue_seconds,
            "request_id": str(uuid.uuid4()),
            "status": "requesting",
        }
        record["attempts"].append(attempt)
        record.update(zone=zone, status="requesting", network=gateway)
        save(record)
        body = insert_body(
            req,
            name,
            lease,
            zone,
            gateway["subnet"],
            service_account=cloud.service_account,
            owner=record["owner"],
            repository_id=record.get("repository_id"),
            queue_seconds=queue_seconds,
        )
        progress.stage(f"Creating {req.kind.upper()} in {zone}")
        op = cloud.call(
            f"{scope}/instances?requestId={attempt['request_id']}", "POST", body
        )
        attempt["operation"] = op["name"]
        save(record)
        terminal = cloud.wait(scope, op, queue_seconds=queue_seconds)
        if terminal.get("error"):
            attempt.update(status="failed", error=terminal["error"])
            record["status"] = "failed"
            save(record)
            errors = terminal["error"].get("errors", [])
            if not errors or not all(
                "RESOURCE_POOL_EXHAUSTED" in item.get("code", "") for item in errors
            ):
                raise RuntimeError(error_message(terminal["error"]))
            if any(resources(cloud, scope, name)):
                raise RuntimeError(f"Partial allocation for {name}. No fallback.")
            if queue_seconds:
                raise RuntimeError(
                    f"Flex scheduler exhausted the single {queue_seconds}s queue budget in {zone}."
                )
            continue
        progress.stage(f"Verifying {req.kind.upper()} and boot disk in {zone}")
        vm, disk = resources(cloud, scope, name)
        if not vm:
            raise RuntimeError("VM disappeared during allocation")
        if not disk:
            raise RuntimeError("Boot disk disappeared during allocation")
        record.update(id=vm["id"], disk_id=disk["id"])
        verify(record, vm, disk, project=cloud.project, owner=record["owner"])
        if req.build_source:
            record["target_id"] = cloud.call(f"{scope}/disks/{name}-target")["id"]
        record["status"] = "allocated"
        attempt["status"] = "allocated"
        save(record)
        try:
            if (
                vm["scheduling"].get("instanceTerminationAction") != "DELETE"
                or vm["scheduling"]["provisioningModel"] != req.model
                or int(vm["scheduling"]["maxRunDuration"]["seconds"]) != req.seconds
                or (
                    req.model == "SPOT"
                    and int(
                        vm["scheduling"]
                        .get("preemptionNoticeDuration", {})
                        .get("seconds", 0)
                    )
                    != NOTICE_SECONDS
                )
                or vm["networkInterfaces"][0].get("accessConfigs")
                or vm["networkInterfaces"][0]["subnetwork"] != gateway["subnet"]
                or vm["machineType"].rsplit("/", 1)[-1] != req.machine
                or (
                    req.image
                    and "/family/" not in req.image
                    and disk.get("sourceImage", "").split("/projects/")[-1]
                    != req.image.split("/projects/")[-1]
                )
            ):
                raise RuntimeError("Granted instance differs from request")
            if req.kind == "gpu" and not any(
                a["acceleratorType"].endswith("/nvidia-l4")
                and a["acceleratorCount"] == 1
                for a in vm.get("guestAccelerators", [])
            ):
                raise RuntimeError("Expected one L4")
            record["boot"] = timestamp(vm["lastStartTimestamp"])
            record["deadline"] = deadline(vm)
            # Recheck in case a previous gateway retired while this VM was starting.
            record["network"] = network.ensure(cloud, region, req.nat)
            save(record)
        except Exception:
            release(cloud, name)
            raise
        return record
