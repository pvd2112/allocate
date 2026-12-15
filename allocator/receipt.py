"""Present one worker launch consistently for humans and scripts."""

import json
from datetime import datetime

from . import lifecycle


def show_selection(selection, *, indent=7, limit=None):
    """Explain a planned or actual image choice, keeping the receipt concise."""
    prefix = " " * indent
    print(f"{prefix}{selection['match'].capitalize()} · {selection['reason']}")
    changes = selection.get("changes") or []
    for change in changes[:limit]:
        print(f"{prefix}{change}")
    if limit is not None and len(changes) > limit:
        print(f"{prefix}… and {len(changes) - limit} more")


def saved_work(saved):
    """Show the save ID and any commits made after launch."""
    if saved["head"] != saved["base"]:
        return f"{saved['id']} · HEAD {saved['head'][:12]}"
    return saved["id"]


def emit(kind, lease, direct, *, as_json=False):
    """Emit a single receipt after setup, before opening any interactive session."""
    if as_json:
        print(json.dumps({**lease, "connect": direct}, indent=2), flush=True)
        return

    def when(epoch):
        return (
            datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        )

    def field(key, value):
        print(f"  {key:<15} {value}")

    def show_network(net):
        field("Subnet", net["subnet"])
        field("Router", net.get("router", "—"))
        field("Router ID", net.get("id", "—"))
        field("Cloud NAT", net.get("nat", "create temporary gateway"))
        if net.get("managed"):
            field("Cleanup", "automatic after the last private VM")
            field("Execution", net["execution"])
        elif not net["create"]:
            field("Cleanup", "external")

    print(f"\n{kind.upper()} worker")
    field("Instance", lease["name"])
    field("GCP project", lease["project"])
    field("Zone", lease["zone"])
    field("Machine", lease["machine"] + (" · NVIDIA L4" if kind == "gpu" else ""))
    field("Model", lease["model"].replace("_", "-").capitalize())
    field("Status", lease["status"])
    field("Runtime limit", lifecycle.clock(lease["seconds"]))
    field("Deadline", when(lease["deadline"]))
    field("Image", lease["image"])
    if selection := lease.get("image_selection"):
        show_selection(selection, indent=18, limit=5)
    if lease.get("code_project"):
        field("Project", lease["code_project"])
        field("Branch", lease["branch"])
        if lease.get("revision"):
            field(
                "Launch commit" if lease.get("restore") else "Commit", lease["revision"]
            )
        if saved := lease.get("restore"):
            field("Restored", saved_work(saved))
    if lease.get("preemption_notice_seconds"):
        field("Spot notice", f"{lease['preemption_notice_seconds']}s")
    if lease.get("build_source"):
        field("Build source", lease["build_source"])
    field("Instance ID", lease["id"])
    field("Boot disk ID", lease["disk_id"])
    field("Lease ID", lease["lease"])

    if lease.get("setup"):
        print("\nSetup")
        for message in lease["setup"]:
            label, _, value = message.partition(" · ")
            if label == "VIPER bucket":
                field(label, value)
            elif label == "Libraries":
                # Keep a distribution and its version on the same line.
                line = ""
                for item in value.split(" · "):
                    if line and len(line) + 3 + len(item) > 70:
                        field(label, line)
                        label, line = "", ""
                    line = f"{line} · {item}" if line else item
                field(label, line)
            else:
                print(f"  {message}")

    for number, attempt in enumerate(lease["attempts"], 1):
        place = attempt["placement"]
        print(f"\nPlacement {number} · {attempt['status']}")
        field("Location", f"{place['region']} · {place['zone']}")
        field("Source", place["source"])
        field("Checked", when(place["checked_at"]))
        if place.get("obtainability") is not None:
            field("Obtainability", place["obtainability"])
        if place.get("estimated_spot_seconds") is not None:
            field(
                "Spot forecast", lifecycle.clock(int(place["estimated_spot_seconds"]))
            )
        field("Queue limit", lifecycle.clock(attempt["queue_seconds"]))
        field("Request ID", attempt["request_id"])
        field("Operation", attempt["operation"])
        for error in attempt.get("error", {}).get("errors", []):
            field(
                "Error", f"{error.get('code', '')} {error.get('message', '')}".strip()
            )
        if attempt["network"] != lease["network"]:
            show_network(attempt["network"])

    print("\nNetwork")
    show_network(lease["network"])
    print(f"\nDirect SSH\n{direct}\n", flush=True)
