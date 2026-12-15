"""Examples for the launch computer and the copy of allocate on each worker."""

import argparse
import shutil
from textwrap import fill

# Keep the command separate from the explanation so it can be copied on its own.
EXAMPLES = {
    "": [
        ("init", "Set up the current repository"),
        ("doctor", "Check whether this checkout is ready"),
        ("cpu --spot --duration 8h", "Launch a Spot CPU from this checkout"),
        ("cpu --bare", "Launch a CPU without a checkout"),
        ("image inspect .", "Explain the CPU image choice"),
        ("spot gpu", "Compare L4 prices and availability"),
        ("gpu --duration 4h --plan", "Preview GPU placement and networking"),
        ("gpu --spot --duration 4h", "Launch a Spot L4 for up to four hours"),
        ("status", "Find VM names and local leases"),
        ("ssh gpu", "Refresh the GPU alias on this computer"),
        ("time gpu", "Check the remaining GPU runtime"),
        ("cost --duration 2h", "Check costs over the last two hours"),
        ("save gpu --dry-run", "Preview what a save would include"),
        ("release gpu", "Save, then delete the VM and boot disk"),
        ("restore --list", "Find saves for this branch"),
        ("cpu --restore", "Resume saved work on a new CPU"),
        ("nat inspect us-east4", "Check gateway cleanup in us-east4"),
    ],
    "init": [
        ("init", "Use the active gcloud project"),
        ("init --plan", "Preview the proposed changes"),
        ("init --gcp-project research-lab", "Choose a Google Cloud project"),
        ("init --admin --plan", "Preview shared infrastructure"),
        ("init --viper", "Set up VIPER artifact storage"),
        ("init --push", "Check GitHub push access"),
        ("init --non-interactive --json", "Run unattended and return JSON"),
    ],
    "doctor": [
        ("doctor", "Run all read-only checks"),
        (
            "doctor gcp --gcp-project research-lab",
            "Check a Google Cloud project",
        ),
        ("doctor git --push", "Verify GitHub push access"),
        ("doctor viper", "Check VIPER storage"),
        ("doctor network", "Check IAP and Cloud NAT"),
        ("doctor image", "Check the CPU image"),
        ("doctor --json", "Read all checks as JSON"),
    ],
    "cpu": [
        ("cpu", "Use the current Git checkout or start bare outside Git"),
        ("cpu --restore", "Resume the latest compatible save on a new CPU"),
        (
            "cpu . --restore SAVE_ID --plan",
            "Preview a specific save from allocate restore --list",
        ),
        ("cpu --plan", "Preview placement and the CPU image choice"),
        (
            "cpu --machine e2-standard-8 --spot --duration 8h",
            "Run a Spot VM with eight vCPUs",
        ),
        (
            "cpu --project . --branch main --duration 2h",
            "Launch the committed main branch",
        ),
        ("cpu --bare --image ubuntu --standard", "Start a clean Ubuntu CPU"),
        ("cpu . ubuntu --verbose", "Show installation logs with Ubuntu"),
        (
            "cpu --gcp-project research-lab --plan",
            "Preview a different Google Cloud project",
        ),
        (
            "cpu --region us-west4 --nat existing --plan --json",
            "Get a JSON plan requiring existing NAT",
        ),
    ],
    "gpu": [
        ("gpu --duration 4h --plan", "Preview GPU placement without launching"),
        ("gpu --spot --duration 4h", "Launch a Spot L4 from this checkout"),
        ("gpu --restore --duration 4h", "Resume saved work on a new GPU"),
        (
            "gpu --project . --branch main --spot --duration 2h",
            "Use the committed main branch on Spot",
        ),
        (
            "gpu --bare --gpu l4 --image cuda --duration 1h",
            "Launch an L4 with the pinned CUDA image",
        ),
        (
            "gpu --duration 1h --nat existing --plan --json",
            "Get a JSON plan requiring existing NAT",
        ),
        ("gpu --duration 2h --region asia-east1", "Limit placement to Taiwan"),
        (
            "gpu --duration 1h --gcp-project research-lab --plan",
            "Preview a different Google Cloud project",
        ),
        (
            "gpu . --standard --duration 30m --verbose",
            "Show installation logs for a short Standard session",
        ),
        (
            "gpu --flex --flex-wait 10m --duration 4h",
            "Allow one ten-minute capacity wait",
        ),
    ],
    "spot": [
        ("spot gpu", "Compare L4s across the selected regions"),
        ("spot gpu --region us", "Compare L4s across US regions"),
        ("spot cpu --region us-east4 --refresh", "Fetch fresh CPU prices for us-east4"),
        ("spot gpu --region asia-east1 --json", "Get zone details and hourly rates"),
    ],
    "status": [
        ("status", "List VMs, zones and local leases"),
        ("status cpu", "List CPU workers only"),
        ("status VM_NAME", "Look up a specific VM by full name"),
    ],
    "time": [
        ("time", "Check remaining runtime on all workers"),
        ("time gpu", "Check the GPU deadline or paused budget"),
        ("time cpu gpu", "Compare both runtime limits"),
    ],
    "cost": [
        ("cost", "Show costs for each current session"),
        ("cost gpu", "Show GPU sessions only"),
        ("cost gpu --duration 30m", "Look back up to 30 minutes"),
        ("cost cpu gpu --duration 2h", "Compare workers over the same window"),
        ("cost --duration 1d", "Look back a day across restarts"),
        ("cost VM_NAME", "Use a full name from allocate status"),
    ],
    "ssh": [
        ("ssh gpu", "Refresh the alias before running ssh gpu"),
        ("ssh cpu", "Repair this computer’s CPU shortcut"),
        ("ssh gpu VM_NAME", "Choose one GPU from allocate status"),
    ],
    "save": [
        ("save --dry-run", "Preview the default save without uploading"),
        ("save gpu --dry-run", "Preview a GPU save without uploading"),
        ("save gpu", "Save the GPU project and keep it running"),
        ("save cpu gpu", "Save both worker types"),
    ],
    "restore": [
        ("restore --list", "Find save IDs for this branch"),
        ("restore --plan", "Check the latest compatible save"),
        ("restore", "Resume work in this checkout"),
        ("restore SAVE_ID", "Choose a save from allocate restore --list"),
        (
            "restore --list --gcp-project research-lab --json",
            "Read another project's saves as JSON",
        ),
        ("cpu --restore", "Resume on a new CPU and leave this checkout alone"),
        ("gpu --restore SAVE_ID --duration 4h", "Use a specific save on a new GPU"),
    ],
    "stop": [
        ("stop gpu", "Pause the GPU and retain its disks"),
        ("stop VM_NAME", "Choose one VM from allocate status"),
    ],
    "start": [
        ("start gpu", "Resume the GPU with its remaining time"),
        ("start VM_NAME", "Restart a specific stopped worker"),
    ],
    "release": [
        ("save gpu --dry-run", "Preview the save before release"),
        ("release gpu", "Save, then delete the GPU and boot disk"),
        ("release VM_NAME", "Release one worker by full name"),
        ("release VM_NAME --no-save", "Delete without saving local work"),
    ],
    "image": [
        ("image", "List managed CPU images"),
        ("image --json", "Get the inventory as JSON"),
        ("image inspect .", "Explain which image this branch would use"),
        ("image build . --plan", "Preview a build without creating VMs"),
        ("image prune", "Preview older images eligible for deletion"),
    ],
    "image list": [
        ("image list", "Show image names and verification status"),
        ("image list --json", "Read the full image inventory as JSON"),
    ],
    "image inspect": [
        ("image inspect .", "Check compatibility with this checkout"),
        ("image inspect . --branch main", "Compare against committed main"),
        (
            "image inspect IMAGE_NAME --json",
            "Get metadata by name from allocate image list",
        ),
    ],
    "image build": [
        ("image build . --plan", "Check if a verified build already exists"),
        ("image build . --region us-west4", "Build and verify using temporary VMs"),
        ("image update . --branch main", "Refresh the cache for main"),
    ],
    "image delete": [
        ("image delete IMAGE_NAME", "Preview removal by exact image name"),
        ("image delete IMAGE_NAME --apply", "Permanently delete the named image"),
    ],
    "image prune": [
        ("image prune", "Preview older verified images"),
        (
            "image prune --apply",
            "Delete older builds, keeping the newest verified image per family",
        ),
    ],
    "nat": [
        ("nat", "List gateways and private VM counts"),
        ("nat --json", "Get the gateway inventory as JSON"),
        ("nat inspect asia-east1", "See which VMs keep the gateway alive"),
        ("cpu --plan", "Preview temporary NAT placement"),
        ("nat setup --plan", "Check the cleanup workflow"),
    ],
    "nat list": [
        ("nat list", "Check shared gateways and cleanup"),
        ("nat list --json", "Include private VM names and states"),
    ],
    "nat inspect": [
        ("nat inspect asia-east1", "Check coverage before a Taiwan launch"),
        ("nat inspect us-east4 --json", "Read the gateway and worker details"),
    ],
    "nat setup": [
        ("nat setup --plan", "Check whether automatic cleanup is ready"),
        ("nat setup --plan --json", "Read the workflow and proposed action as JSON"),
        ("nat setup", "Deploy the cleanup workflow for this project"),
    ],
}


class AllocateParser(argparse.ArgumentParser):
    """Argparse also uses this class for nested commands."""

    def format_help(self):
        """Keep commands copyable even when explanations need to wrap."""
        page = super().format_help()
        topic = self.prog.partition(" ")[2]
        rows = EXAMPLES.get(topic, ())
        if not rows:
            return page
        width = max(32, shutil.get_terminal_size().columns - 2)
        commands = [("  allocate " + cmd, note) for cmd, note in rows]
        column = max(len(cmd) for cmd, _ in commands) + 2
        lines = ["Examples"]
        for cmd, note in commands:
            if width - column < 28:
                lines.append(cmd)
                prefix = "      "
            else:
                prefix = cmd.ljust(column)
            lines.append(
                fill(
                    note,
                    width,
                    initial_indent=prefix,
                    subsequent_indent=" " * len(prefix),
                )
            )
        return page + "\n" + "\n".join(lines) + "\n"
