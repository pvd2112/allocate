"""Examples for the launch computer and the copy of allocate on each worker."""

import argparse
import shutil
from textwrap import fill

# Keep the command separate from the explanation so it can be copied on its own.
EXAMPLES = {
    "": [
        ("init", "Set up this Git checkout"),
        ("doctor", "Check access and project settings"),
        ("cpu --spot --duration 8h", "Start a CPU, then connect with ssh cpu"),
        ("gpu --duration 4h --plan", "Check GPU placement before launch"),
        ("gpu --spot --duration 4h", "Start a GPU, then connect with ssh gpu"),
        ("status", "Find your workers and remaining time"),
        ("cost gpu --duration 2h", "Check the last two hours of GPU costs"),
        ("save gpu --plan", "Check what a save would include"),
        ("release gpu", "Save work and delete the GPU and disk"),
        ("release cpu", "Save work and delete the CPU and disk"),
        ("restore --list", "Find saves for this branch"),
        ("cpu --restore", "Resume the latest compatible save"),
        ("--version", "Show the installed version"),
    ],
    "init": [
        ("init", "Use your current checkout and gcloud settings"),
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
        ("cpu", "Launch from this checkout or start bare outside Git"),
        ("cpu --bare", "Skip the checkout even inside a repository"),
        ("cpu --restore", "Resume the latest compatible save on a new CPU"),
        (
            "cpu . --restore SAVE_ID --plan",
            "Preview a specific save from allocate restore --list",
        ),
        ("cpu --plan", "Preview placement and the CPU image choice"),
        ("cpu --spot --duration 8h", "Launch for up to eight hours"),
        ("cpu --json", "Launch and print the worker receipt as JSON"),
        (
            "cpu --machine e2-standard-8 --spot",
            "Run a Spot VM with eight vCPUs",
        ),
        (
            "cpu --project . --branch main",
            "Launch the committed main branch",
        ),
        ("cpu --bare --image ubuntu --standard", "Start a clean Ubuntu CPU"),
        ("cpu . ubuntu --verbose", "Show installation logs with Ubuntu"),
        (
            "cpu --gcp-project research-lab --plan",
            "Preview a different Google Cloud project",
        ),
        ("cpu --region us-west4 --plan", "Preview CPU placement in us-west4"),
        (
            "cpu --nat existing --plan --json",
            "Check for existing NAT and print the plan as JSON",
        ),
    ],
    "gpu": [
        ("gpu --duration 4h --plan", "Preview GPU placement without launching"),
        ("gpu --spot --duration 4h", "Launch a Spot L4 from this checkout"),
        ("gpu --restore --duration 4h", "Resume saved work on a new GPU"),
        ("gpu --duration 1h --json", "Launch and print the GPU receipt as JSON"),
        (
            "gpu --project . --branch main --duration 2h",
            "Launch the committed main branch",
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
            "gpu --duration 1h --gcp-project model-lab --plan",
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
        ("status --json", "Read the worker inventory as JSON"),
    ],
    "time": [
        ("time", "Check remaining runtime on all workers"),
        ("time gpu", "Check the GPU deadline or paused budget"),
        ("time cpu gpu", "Compare both runtime limits"),
        ("time VM_NAME --json", "Read one worker’s remaining time as JSON"),
    ],
    "cost": [
        ("cost", "Show costs for each current session"),
        ("cost gpu", "Show GPU sessions only"),
        ("cost gpu --duration 30m", "Look back up to 30 minutes"),
        ("cost cpu gpu --duration 2h", "Compare workers over the same window"),
        ("cost --duration 1d", "Look back a day across restarts"),
        ("cost VM_NAME", "Use a full name from allocate status"),
        ("cost gpu --duration 2h --json", "Read two hours of GPU costs as JSON"),
    ],
    "ssh": [
        ("ssh gpu", "Refresh the alias before running ssh gpu"),
        ("ssh cpu", "Repair this computer’s CPU shortcut"),
        ("ssh gpu VM_NAME", "Choose one GPU from allocate status"),
    ],
    "save": [
        ("save", "Save this worker or all running workers from the launch computer"),
        ("save --plan", "Check what would be saved without uploading"),
        ("save gpu --plan", "Preview a GPU save"),
        ("save gpu", "Save the GPU project and keep it running"),
        ("save cpu gpu", "Save both worker types"),
    ],
    "restore": [
        ("restore --list", "Find save IDs for this branch"),
        ("restore --plan", "Check the latest compatible save"),
        ("restore", "Resume work in this checkout"),
        ("restore SAVE_ID", "Choose a save from allocate restore --list"),
        ("restore --list --json", "Read save IDs and revisions as JSON"),
        (
            "restore --gcp-project research-lab --plan",
            "Check a save in another project",
        ),
        ("cpu --restore", "Resume on a new CPU and keep this checkout unchanged"),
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
        ("save gpu --plan", "Preview the save before release"),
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
        ("image inspect . --json", "Read the image choice for this checkout as JSON"),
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
        ("nat setup", "Install automatic cleanup once as an administrator"),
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
        commands = [("allocate " + cmd, note) for cmd, note in rows]
        return page + "\nExamples\n" + "\n".join(help_rows(commands)) + "\n"


def help_rows(rows, *, column=0):
    """Align descriptions or put them below the command in narrow terminals."""
    width = max(32, shutil.get_terminal_size().columns - 2)
    column = column or max(len(cmd) for cmd, _ in rows) + 4
    for command, note in rows:
        prefix = "  " + command
        if width - column < 28:
            yield prefix
            prefix = "      "
        else:
            prefix = prefix.ljust(column)
        yield fill(
            note, width, initial_indent=prefix, subsequent_indent=" " * len(prefix)
        )
