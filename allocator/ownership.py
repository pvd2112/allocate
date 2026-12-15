"""Scope workers and recovery to a Google Cloud project and launch principal."""

import hashlib
import re

from . import metadata


def owner_id(cloud):
    """Inherit the launch principal only on a verified, attached Allocate worker."""
    if not cloud.project or not cloud.account:
        raise ValueError("Configure a Google Cloud project and account")
    account = cloud.account.lower()
    if account != cloud.service_account:
        key = f"{cloud.project}\0{account}".encode()
        return hashlib.sha256(key).hexdigest()[:32]

    # Different users may share a service account. Never use that account itself
    # as the owner, or a value supplied by a checkout on the worker.
    try:
        metadata.worker_project_number(cloud)
        owner, _ = metadata.read("instance/attributes/allocate-owner")
    except OSError as error:
        raise RuntimeError("Cannot verify this worker's launch owner.") from error
    if not re.fullmatch("[0-9a-f]{32}", owner):
        raise RuntimeError("Invalid Allocate worker owner.")
    return owner
