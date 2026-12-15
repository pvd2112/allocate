"""Project prerequisites for Allocate. IAM grants and network setup live elsewhere.

Service Usage and Resource Manager must be accessible. The administrator can
enable the Cloud Billing API to inspect billing, but only a project with active
billing may receive further changes. Inspection never changes cloud resources.
"""

import re
import time

from . import network
from .capacity_advisor import placement_regions
from .cloud import ApiError

SERVICES = (
    "compute.googleapis.com",
    "iam.googleapis.com",
    "storage.googleapis.com",
    "iap.googleapis.com",
    "workflows.googleapis.com",
    "workflowexecutions.googleapis.com",
    "cloudbilling.googleapis.com",
    "cloudresourcemanager.googleapis.com",
)
# Check common launch and teardown operations. Conditional grants on a specific
# resource can differ from this project-level result.
_COMPUTE = (
    "compute.disks.create",
    "compute.disks.get",
    "compute.instances.create",
    "compute.instances.delete",
    "compute.instances.get",
    "compute.instances.list",
    "compute.instances.setLabels",
    "compute.instances.setMetadata",
    "compute.instances.setServiceAccount",
    "compute.instances.setTags",
    "compute.routers.list",
    "compute.subnetworks.get",
    "compute.subnetworks.use",
    "compute.zoneOperations.get",
)


def inspect(cloud):
    """Return read-only findings with name, status, detail and suggested fix."""
    return initialize(cloud)


def _access(cloud, project_url, worker_url):
    """Test the caller's permissions. Google exposes these read-only probes via POST."""
    missing = []
    for resource, permissions in (
        (project_url, _COMPUTE),
        (worker_url, ("iam.serviceAccounts.actAs",)),
    ):
        granted = cloud.call(
            resource + ":testIamPermissions", "POST", {"permissions": list(permissions)}
        )
        missing.extend(sorted(set(permissions) - set(granted.get("permissions", []))))
    if missing:
        return "warning", f"Unverified for {cloud.account} · " + ", ".join(missing)
    detail = f"Compute and worker attachment checks passed for {cloud.account}"
    if cloud.account != cloud.service_account:
        detail += ". For nested launches run allocate doctor gcp on the worker."
    return "ok", detail


def initialize(cloud, *, apply=False):
    """Inspect the selected project and optionally enable APIs and create its worker.

    Only explicit administrator setup may write. A pending service activation
    blocks dependent setup until a subsequent check confirms readiness.
    """
    results = []
    admin = apply is True

    def check(name, fix, probe, *args):
        try:
            status, detail = probe(*args)
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
            # Users can launch in a prepared project without administrative visibility.
            limited = (
                name != "project"
                and not admin
                and isinstance(exc, ApiError)
                and exc.status == 403
            )
            status = "warning" if limited else "error"
            detail = ("Unverified · " if limited else "") + " ".join(str(exc).split())[
                :500
            ]
        results.append(
            {
                "name": name,
                "status": status,
                "detail": detail,
                "fix": "" if status == "ok" else fix,
            }
        )
        return status == "ok"

    project = cloud.project
    project_url = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project}"
    number = None

    def project_info():
        nonlocal number
        if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project or ""):
            return "error", "Expected a Google Cloud project ID"
        try:
            info = cloud.call(project_url)
        except ApiError as exc:
            if exc.status != 403:
                raise
            # An unused project can expose Service Usage before Resource Manager.
            # The Compute resource ID is not the project number.
            api = "cloudresourcemanager.googleapis.com"
            service_info = cloud.call(
                f"https://serviceusage.googleapis.com/v1/projects/{project}/services/{api}"
            )
            parent = service_info.get("parent", "")
            if (
                service_info.get("state") != "DISABLED"
                or not re.fullmatch(r"projects/[0-9]+", parent)
                or service_info.get("name") != f"{parent}/services/{api}"
            ):
                raise
            number = parent.split("/")[1]
            return "ok", f"{project} · project number verified by Service Usage"
        if info["projectId"] != project or info["lifecycleState"] != "ACTIVE":
            return "error", f"Expected active project {project}"
        number = str(info["projectNumber"])
        if not number.isdigit():
            return "error", "Invalid project number"
        return "ok", project

    if not check(
        "project",
        "Verify the project ID, Resource Manager API and project read access.",
        project_info,
    ):
        return results

    email = cloud.service_account or ""
    suffix = f"@{project}.iam.gserviceaccount.com"
    account_id = email.removesuffix(suffix)
    cleanup = "allocate-cleanup" + suffix
    if (
        not email.endswith(suffix)
        or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", account_id)
        or email in (cleanup, getattr(cloud.settings, "cleanup_service_account", None))
        or admin
        and (not cloud.account or cloud.account in (email, cleanup))
    ):
        results.append(
            {
                "name": "worker",
                "status": "error",
                "detail": "Expected separate worker, cleanup and administrator identities.",
                "fix": "Choose a dedicated worker service account in this project and run setup as an administrator.",
            }
        )
        return results

    def service(api, enable):
        url = f"https://serviceusage.googleapis.com/v1/projects/{number}/services/{api}"
        state = cloud.call(url)["state"]
        if state == "ENABLED":
            return "ok", state
        if state != "DISABLED" or not enable:
            return "error", state
        operation = cloud.call(url + ":enable", "POST", {})
        # Activation is asynchronous. Poll only the returned operation and
        # confirm service state before account, firewall or workflow writes.
        for _ in range(4):
            if (
                operation.get("done")
                or operation.get("error")
                or not operation.get("name")
            ):
                break
            time.sleep(2)
            operation = cloud.call(
                "https://serviceusage.googleapis.com/v1/" + operation["name"]
            )
        if operation.get("error"):
            return "error", operation["error"]["message"]
        if cloud.call(url)["state"] == "ENABLED":
            return "ok", "ENABLED"
        return (
            "error",
            f"Activation pending for {api}. Retry allocate init --admin after propagation.",
        )

    def billing():
        url = f"https://cloudbilling.googleapis.com/v1/projects/{project}/billingInfo"
        try:
            info = cloud.call(url)
        except ApiError as exc:
            if not admin or exc.status != 403:
                raise
            # On first use Google may require this API before it reveals billing.
            status, detail = service("cloudbilling.googleapis.com", True)
            if status != "ok":
                return status, detail
            info = cloud.call(url)
        if info.get("billingEnabled") is True:
            return "ok", "Billing enabled"
        return "error", "Billing disabled or unconfirmed"

    billed = check(
        "billing",
        "Verify billing and allow the Cloud Billing and Service Usage APIs.",
        billing,
    )
    write = admin and billed
    services_ready = True
    for api in SERVICES:
        if getattr(cloud.settings, "nat", "ephemeral") == "existing" and api.startswith(
            "workflow"
        ):
            continue
        ok = check(
            api,
            f"Ask an administrator to run allocate init --admin --gcp-project {project} and allow service reads.",
            service,
            api,
            write,
        )
        services_ready = services_ready and ok

    base = f"{network.IAM}/projects/{project}/serviceAccounts"
    worker_url = f"{base}/{email}"

    def worker():
        account = cloud.call(worker_url, missing=True)
        if account is None and write and services_ready:
            try:
                cloud.call(
                    base,
                    "POST",
                    {
                        "accountId": account_id,
                        "serviceAccount": {"displayName": "Allocate worker"},
                    },
                )
            except ApiError as exc:
                if exc.status != 409:
                    raise
            account = cloud.call(worker_url, missing=True)
        if account is None:
            return "error", f"Missing worker {email}"
        if account["email"] != email or account.get("disabled"):
            return "error", f"Expected active worker {email}"
        return "ok", email

    check(
        "worker",
        "Have an administrator provision a separate active worker and allow IAM reads.",
        worker,
    )
    nested = cloud.account == email
    check(
        "nested compute" if nested else "compute access",
        f"Ask an administrator to check the listed Compute permissions in {project} "
        f"and iam.serviceAccounts.actAs on {email} for {cloud.account}.",
        _access,
        cloud,
        project_url,
        worker_url,
    )
    regions = placement_regions(cloud.settings, "cpu")
    for region in dict.fromkeys(("", *regions)):
        check(
            f"quota/{region or 'global'}",
            "Check Compute quota visibility, release capacity or request a quota increase.",
            _quota,
            cloud,
            region,
        )
    return results


def _quota(cloud, region):
    """Report CPU and GPU headroom. Launch planning checks exact shapes."""
    if region and not re.fullmatch(r"[a-z]+-[a-z]+[0-9]+", region):
        return "error", "Invalid region"
    info = cloud.call(f"/regions/{region}" if region else "")
    metrics = (
        {
            "CPUS",
            "E2_CPUS",
            "NVIDIA_L4_GPUS",
            "PREEMPTIBLE_CPUS",
            "PREEMPTIBLE_NVIDIA_L4_GPUS",
        }
        if region
        else {"CPUS_ALL_REGIONS", "GPUS_ALL_REGIONS"}
    )
    remaining = {}
    for quota in info["quotas"]:
        metric = quota["metric"]
        if metric in metrics:
            remaining[metric] = quota["limit"] - quota["usage"]
    if not remaining:
        return "warning", "CPU and GPU quota unavailable"
    detail = ", ".join(f"{key} free {value:g}" for key, value in remaining.items())
    if region and "CPUS" not in remaining:
        return "warning", detail + ", CPU quota unavailable"
    return ("warning" if min(remaining.values()) <= 0 else "ok"), detail
