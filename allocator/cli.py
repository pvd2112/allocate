#!/usr/bin/env python3
"""Allocate one disposable private CPU or L4, with independent project and image selection."""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

# A worker runs this file directly from an unpacked runtime.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from allocator import (
    __version__,
    config,
    iap,
    images,
    lifecycle,
    network,
    onboarding,
    progress,
    receipt,
    restore,
    worker,
)
from allocator.capacity_advisor import Request, plan
from allocator.cloud import Cloud
from allocator.examples import AllocateParser, help_rows
from allocator.leases import IMAGES, admit, path_for, release


def region_name(value):
    """Validate a Google Cloud region."""
    if not re.fullmatch("[a-z]+-[a-z]+[0-9]+", value):
        raise argparse.ArgumentTypeError("Supply a region such as asia-east1")
    return value


def duration(value):
    """Parse a bounded worker lifetime."""
    if not value.endswith(("m", "h", "d")):
        raise argparse.ArgumentTypeError("Use 30m, 4h, 8h or 1d")
    seconds = interval(value)
    if not 600 <= seconds <= 604800:
        raise argparse.ArgumentTypeError("Choose 10m to 7d")
    return seconds


def interval(value):
    """Convert an interval to seconds."""
    match = re.fullmatch(r"([1-9][0-9]{0,9})(s|m|h|d)", value)
    if not match:
        raise argparse.ArgumentTypeError(
            "Use a positive interval such as 30s, 5m, 2h or 1d"
        )
    return int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def flex_wait(value):
    """Parse the optional Flex-start queue budget."""
    match = re.fullmatch(r"([0-9]{1,5})(s|m|h)", value)
    if match:
        seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
        if seconds == 0 or 90 <= seconds <= 7200:
            return seconds
    raise argparse.ArgumentTypeError("Use 0s or a wait between 90s and 2h")


def show_plan(report):
    """Explain placement and image choices before admission."""
    model = report["model"].replace("_", "-").capitalize()
    print(
        f"{report['machine']}  ·  {model}  ·  {lifecycle.clock(report['seconds'])}  ·  {report['project']}"
    )
    if report.get("code_project"):
        print(
            f"{report['code_project']}  ·  {report['branch']}  {report.get('revision', '')[:12]}".rstrip()
        )
    if saved := report.get("restore"):
        print(f"Restore  {receipt.saved_work(saved)}")
    print(f"Image  {report['image'].rsplit('/', 1)[-1]}")
    if selection := report.get("image_selection"):
        receipt.show_selection(selection)
    if report.get("flex_wait_seconds"):
        print(f"Queue limit  {lifecycle.clock(report['flex_wait_seconds'])}")
    if report.get("dirty"):
        print("Local changes excluded · using the selected commit as the base.")
    if report["ranked"]:
        print("\nRanked zones")
    else:
        print("\nNo eligible zones.")
    for i, row in enumerate(report["ranked"], 1):
        details = []
        if row["obtainability"] is not None:
            details.append(f"{row['obtainability']:.0%} obtainability")
        if row["estimated_spot_seconds"] is not None:
            details.append(
                f"{lifecycle.clock(int(row['estimated_spot_seconds']))} forecast"
            )
        if row["source"].startswith("Flex advice"):
            details.append("Flex forecast unavailable")
        details.append(network.summary(row["network"]))
        print(f"  {i:>2}  {row['zone']:<23} " + "  ·  ".join(details))
    if report["excluded"]:
        print("\nExcluded regions")
        for region, reason in report["excluded"].items():
            print(f"  {region:<23} {reason}")


def parse_cli(argv):
    """Parse actions and expand help before loading any configured accounts."""
    cli = AllocateParser(
        prog="allocate",
        usage="%(prog)s COMMAND [ARGS] [OPTIONS]",
        description="Launch and manage CPU and GPU workers on Google Cloud.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
        add_help=False,
    )
    cli.add_argument("-h", "--help", action="help", help=argparse.SUPPRESS)
    cli.add_argument("--version", action="version", version=f"allocate {__version__}")
    sub = cli.add_subparsers(
        prog=cli.prog,
        dest="kind",
        required=True,
        metavar="COMMAND",
        help=argparse.SUPPRESS,
    )
    summaries = {}

    def command(name, *, help, description=None):
        summaries[name] = help
        return sub.add_parser(
            name, help=help, description=description or help, allow_abbrev=False
        )

    for name, description in (
        ("init", "Set up a project using the active Google Cloud and Git settings"),
        ("doctor", "Check configuration and access without making changes"),
    ):
        p = command(name, help=description)
        p.add_argument(
            "--gcp-project", metavar="ID", help="Use this Google Cloud project"
        )
        p.add_argument(
            "--json", action="store_true", help="Print checks and actions as JSON"
        )
        p.add_argument(
            "--push",
            action="store_true",
            help="Check GitHub write access without pushing",
        )
        if name == "doctor":
            p.add_argument(
                "section",
                nargs="?",
                choices=("gcp", "git", "network", "viper", "image"),
                help="Check just one area",
            )
        else:
            p.add_argument(
                "--plan",
                action="store_true",
                help="Show required setup without making changes",
            )
            p.add_argument(
                "--admin",
                action="store_true",
                help="Prepare shared project infrastructure with administrator privileges",
            )
            p.add_argument(
                "--viper",
                action="store_true",
                help="Initialize private VIPER storage for this checkout",
            )
            p.add_argument(
                "--non-interactive",
                action="store_true",
                help="Use available settings and skip prompts",
            )
    images.parser(
        command("image", help="Manage verified CPU images"), region_name=region_name
    )
    nat = command("nat", help="Inspect worker gateways and automatic cleanup")
    actions = nat.add_subparsers(dest="action", metavar="COMMAND", required=True)
    for action, help_text in (
        ("list", "List gateways covering worker subnets"),
        ("inspect", "Check one region and its private VMs"),
        ("setup", "Deploy the cleanup workflow once"),
    ):
        parser = actions.add_parser(
            action, help=help_text, description=help_text, allow_abbrev=False
        )
        if action == "inspect":
            parser.add_argument(
                "region",
                type=region_name,
                metavar="REGION",
                help="For example, asia-east1",
            )
        if action == "setup":
            parser.add_argument(
                "--plan",
                action="store_true",
                help="Check the workflow without deployment",
            )
        parser.add_argument("--json", action="store_true", help="Print JSON")

    for kind in ("cpu", "gpu"):
        p = command(
            kind,
            help="Launch a CPU worker"
            if kind == "cpu"
            else "Launch an NVIDIA L4 GPU worker",
        )
        p.add_argument(
            "project_arg",
            metavar="PROJECT",
            nargs="?",
            help="Git checkout name or path. Use . for the current checkout.",
        )
        p.add_argument(
            "image_arg", metavar="IMAGE", nargs="?", help="Optional boot image"
        )
        p.add_argument("--project", help="Git checkout name, path or remote URL")
        p.add_argument(
            "--image",
            help="auto, ubuntu or a verified project image"
            if kind == "cpu"
            else "auto, cuda or a named Google CUDA image",
        )
        p.add_argument("--branch", help="Committed branch of the selected project")
        source = p.add_mutually_exclusive_group()
        source.add_argument(
            "--bare",
            action="store_true",
            help="Skip repository inference and launch without a checkout",
        )
        source.add_argument(
            "--restore",
            nargs="?",
            const="latest",
            metavar="ID",
            help="Resume the latest compatible save or a specific ID on the worker",
        )
        p.add_argument(
            "--json",
            action="store_true",
            help="Print the plan or worker receipt as JSON",
        )
        p.add_argument(
            "--gcp-project",
            metavar="ID",
            help="Override the active Google Cloud project",
        )
        p.add_argument(
            "--verbose",
            action="store_true",
            help="Show worker installation logs on stderr",
        )
        p.add_argument(
            "--nat",
            choices=("ephemeral", "existing"),
            metavar="MODE",
            help="Use ephemeral (default) for automatic cleanup or existing to require a gateway already in place.",
        )
        p.add_argument(
            "--region",
            type=region_name,
            help="Limit placement to one region (default: us-east4)"
            if kind == "cpu"
            else "Limit placement to one region (default: East Asia)",
        )
        p.add_argument(
            "--duration",
            type=duration,
            help="Runtime limit, e.g. 4h. CPU defaults to 4h. GPU requires a limit. Spot requires at least 1h.",
        )
        modes = p.add_mutually_exclusive_group()
        for flag, model, explanation in [
            (
                "spot",
                "SPOT",
                "Use interruptible Spot capacity"
                + (" (default)" if kind == "gpu" else ""),
            ),
            (
                "standard",
                "STANDARD",
                "Use standard capacity" + (" (default)" if kind == "cpu" else ""),
            ),
            ("flex", "FLEX_START", "Request Flex-start scheduling"),
        ]:
            if kind == "cpu" and flag == "flex":
                explanation = argparse.SUPPRESS
            modes.add_argument(
                "--" + flag,
                action="store_const",
                const=model,
                dest="model",
                help=explanation,
            )

        p.add_argument(
            "--plan",
            action="store_true",
            help="Preview placement, image and networking without creating resources",
        )
        if kind == "gpu":
            p.add_argument(
                "--gpu",
                choices=["l4"],
                default="l4",
                metavar="MODEL",
                help="GPU model (l4)",
            )
            p.add_argument(
                "--flex-wait",
                type=flex_wait,
                help="After confirmed stockouts, queue once for up to 90s–2h (default 0s)",
            )
        else:
            p.add_argument("--machine", help="CPU machine type, e.g. e2-standard-4")
    p = command(
        "spot",
        help="Compare Spot prices and live capacity without allocating",
    )
    p.add_argument(
        "resource", choices=("cpu", "gpu"), metavar="RESOURCE", help="cpu or gpu"
    )
    p.add_argument(
        "--region",
        type=lambda value: value if value == "us" else region_name(value),
        help="One region or us. Defaults to US for CPU and East Asia for GPU",
    )
    p.add_argument(
        "--refresh", action="store_true", help="Bypass the one-hour public price cache"
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print zone details and hourly USD rates as JSON",
    )
    for action, description in (
        ("save", "Save tracked changes and VIPER pointers while the VM runs"),
        ("status", "Show VM state and remaining runtime"),
        ("time", "Show time left on each VM"),
        ("cost", "Estimate compute and boot disk cost in USD"),
    ):
        p = command(
            action,
            help=description,
            description=(
                "Compute and boot disk costs in USD for VMs that still exist. "
                "Use the launch computer for windows spanning restarts. "
                "Network and separate storage charges are excluded."
                if action == "cost"
                else description
            ),
        )
        p.add_argument(
            "targets",
            nargs="*",
            metavar="TARGET",
            help=(
                "cpu, gpu or full VM names (default: this VM, or all running VMs on a launch computer)"
                if action == "save"
                else "cpu, gpu or full VM names (default: all allocator VMs)"
            ),
        )
        if action == "save":
            p.add_argument(
                "--plan",
                action="store_true",
                help="Preview changes without uploading or retrying publications",
            )
            p.add_argument("--instance-id", help=argparse.SUPPRESS)
        else:
            p.add_argument(
                "--json", action="store_true", help="Print one JSON array of workers"
            )
        if action == "cost":
            p.add_argument(
                "--duration",
                type=interval,
                metavar="TIME",
                help="Look back from now, capped at VM creation. Use s, m, h or d (default: current session)",
            )
    p = command(
        "restore",
        help="Restore saved work in the current checkout",
        description=(
            "Restore commits, tracked edits and VIPER pointers in a clean checkout. "
            "Use allocate cpu --restore or allocate gpu --restore --duration 4h to resume on a new worker."
        ),
    )
    p.add_argument(
        "selector",
        nargs="?",
        metavar="ID",
        help="Save ID from --list (default: latest compatible save)",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--list", action="store_true", help="List saves for the current branch"
    )
    mode.add_argument(
        "--plan",
        action="store_true",
        help="Check the save without changing this checkout",
    )
    p.add_argument("--gcp-project", metavar="ID", help="Use this Google Cloud project")
    p.add_argument("--json", action="store_true", help="Print JSON")
    p = command(
        "ssh",
        help="Set up or repair an SSH alias",
        description="Update the SSH alias on this computer. For a local IDE, run this in a local terminal. Stale aliases are cleared when the VM is gone.",
    )
    p.add_argument(
        "target",
        choices=tuple(lifecycle.WORKLOAD),
        metavar="TARGET",
        help="cpu or gpu",
    )
    p.add_argument(
        "name", nargs="?", metavar="VM_NAME", help="Select one VM if several match"
    )
    for action, help_text in (
        ("stop", "Stop a VM and keep its disks and remaining runtime"),
        ("start", "Restart a stopped VM and restore its connections"),
        ("release", "Save the project, then delete the VM and boot disk"),
    ):
        p = command(
            action,
            help=help_text,
            description=help_text + ". Run on the launch computer.",
        )
        if action == "release":
            p.add_argument(
                "--no-save",
                action="store_true",
                help="Delete even if the project has not been saved",
            )
        p.add_argument("target", metavar="TARGET", help="cpu, gpu or the full VM name")
    sections = [
        ("Setup", ("init", "doctor")),
        ("Launch", ("cpu", "gpu", "spot")),
        ("Monitor", ("status", "time", "cost")),
        ("Manage", ("ssh", "save", "restore", "stop", "start", "release")),
        ("Infrastructure", ("image", "nat")),
    ]
    lines = []
    for heading, names in sections:
        lines.append(heading)
        lines.extend(help_rows([(name, summaries[name]) for name in names], column=18))
        lines.append("")
    lines.append("Help")
    lines.extend(
        help_rows(
            [
                ("allocate help COMMAND", "Show options and examples"),
                ("allocate help cost", "Explore cost windows and targets"),
                ("allocate help image inspect", "Get help for a nested command"),
            ]
        )
    )
    cli.epilog = "\n".join(lines)

    # Expand help before parsing required arguments or starting cloud work.
    if not argv or argv == ["help"]:
        argv = ["--help"]
    elif (
        argv[0] == "help"
        or argv[1:2] == ["help"]
        or (argv[-1] == "help" and all(not word.startswith("-") for word in argv[:-1]))
    ):
        words = [a for a in argv if a != "help"]
        depth = 2 if words[:1] in (["image"], ["nat"]) else 1
        argv = [*words[:depth], "--help"]
    if argv[0] in ("nat", "image") and (len(argv) == 1 or argv[1] == "--json"):
        argv.insert(1, "list")
    if argv[0] not in sub.choices and not argv[0].startswith("-"):
        cli.error(f"Unknown command {argv[0]!r}. Run 'allocate help' to list commands.")
    return cli, cli.parse_args(argv)


def main():
    """Start the command with private files and one elapsed clock."""
    os.umask(0o077)
    cli, args = parse_cli(sys.argv[1:])
    # The launcher and every setup subprocess must find the same SDK.
    sdk = str(Path.home() / "google-cloud-sdk/bin")
    path = os.environ.get("PATH", os.defpath)
    if sdk not in path.split(os.pathsep) and Path(sdk).is_dir():
        os.environ["PATH"] = os.pathsep.join((path, sdk))
    with progress.reporting("Checking Google Cloud access"):
        return dispatch(cli, args)


def dispatch(cli, args):
    """Resolve one project and account for the entire command."""
    launching = args.kind in ("cpu", "gpu")
    if launching:
        if args.project_arg and args.project or args.image_arg and args.image:
            cli.error("Specify the project and image once each")
        args.project = args.project or args.project_arg
        args.image = args.image or args.image_arg
        if args.bare and (args.project or args.branch):
            cli.error("--bare excludes a project and branch")
        if args.kind == "cpu" and args.model == "FLEX_START":
            cli.error("Use --standard or --spot for a CPU.")
        if getattr(args, "flex_wait", None) is not None and args.model != "FLEX_START":
            cli.error("--flex-wait requires --flex")
        if args.model == "SPOT" and args.duration is not None and args.duration < 3600:
            cli.error("Spot leases require a duration of at least 1h")
    if args.kind == "save":
        if args.instance_id and args.targets:
            cli.error("Cannot combine a local instance ID with remote targets")
        if args.instance_id or (not args.targets and lifecycle.local_name()):
            return lifecycle.save(
                args.targets, dry_run=args.plan, instance_id=args.instance_id
            )
    if (
        args.kind in ("start", "stop", "release")
        and args.target not in lifecycle.WORKLOAD
        and not re.fullmatch(r"allocate-(?:gpu|cpu)-[0-9]+-[0-9]+", args.target)
    ):
        cli.error("Use cpu, gpu or a full VM name")
    project = getattr(args, "project", None)
    if (
        args.kind == "image"
        and args.action == "inspect"
        and images.is_image_name(project)
    ):
        project = None
    repo = None if getattr(args, "bare", False) else onboarding.repository(project)
    if args.kind == "restore":
        if args.list and args.selector is not None:
            cli.error("Use --list to find a save, then run allocate restore ID")
        if repo is None:
            cli.error("Run allocate restore inside a Git checkout")
        if args.selector is None:
            args.selector = "latest"
    if launching and args.restore is not None and not (project or repo):
        cli.error("--restore requires a Git checkout or an explicit --project")
    if args.kind == "doctor" and args.push and args.section not in (None, "git"):
        cli.error("Use allocate doctor git --push to check GitHub write access")
    try:
        settings = config.resolve(
            gcp_project=getattr(args, "gcp_project", None),
            repository=repo,
            discover=getattr(args, "section", None) != "git",
        )
    except (ValueError, TypeError, OSError) as error:
        if args.kind in ("init", "doctor") or isinstance(error, config.ContextError):
            return onboarding.configuration_error(error, getattr(args, "json", False))
        raise ValueError(str(error)) from error
    if args.kind in ("init", "doctor"):
        return onboarding.run(args, settings, repo)
    if launching:
        if not args.project and repo:
            args.project = str(repo)
        if args.branch and not args.project:
            cli.error("--branch requires a project")
        options = getattr(settings, args.kind)
        if args.duration is None:
            limit = options.get("duration", "4h" if args.kind == "cpu" else None)
            if limit is None:
                cli.error("Set --duration for a GPU or configure gpu.duration")
            try:
                args.duration = duration(limit)
            except argparse.ArgumentTypeError as exc:
                cli.error(str(exc))
        args.model = args.model or (
            "SPOT" if options.get("spot", args.kind == "gpu") else "STANDARD"
        )
        if args.model == "SPOT" and args.duration < 3600:
            cli.error("Spot leases require a duration of at least 1h")
        args.nat = args.nat or settings.nat
        args.image = args.image or settings.image
        args.machine = getattr(args, "machine", None) or options.get("machine")
    try:
        cloud = Cloud(settings)
    except subprocess.TimeoutExpired as error:
        return onboarding.configuration_error(error, getattr(args, "json", False))
    if launching:
        with tempfile.TemporaryDirectory() as directory:
            return launch(args, cloud, Path(directory))
    if args.kind == "image":
        return images.run(cloud, args)
    if args.kind == "restore":
        return restore.run(cloud, repo, args)
    if args.kind == "save":
        return lifecycle.save(args.targets, dry_run=args.plan, cloud=cloud)
    if args.kind in ("status", "time", "cost"):
        options = {"as_json": True} if args.json else {}
        if args.kind == "cost":
            return lifecycle.cost(cloud, args.targets, args.duration, **options)
        report = lifecycle.status if args.kind == "status" else lifecycle.time_left
        return report(cloud, args.targets, **options)
    if args.kind == "ssh":
        return lifecycle.refresh(cloud, args.target, args.name)
    if args.kind in ("start", "stop", "release"):
        return lifecycle.manage(
            cloud, args.kind, args.target, no_save=getattr(args, "no_save", False)
        )
    if args.kind == "spot":
        from allocator.pricing import compare, table

        report = compare(cloud, args.resource, args.region, args.refresh)
        print(json.dumps(report, indent=2) if args.json else table(report))
        if "pricing_error" in report:
            sys.exit("Price lookup failed. " + report["pricing_error"])
        return
    if args.kind == "nat":
        if args.action != "setup":
            return network.show(cloud, getattr(args, "region", None), args.json)
        if args.plan:
            action = "Ready" if network.ready(cloud) else "Would configure"
        else:
            action = "Configured" if network.setup(cloud) else "Ready"
        print(
            json.dumps({"workflow": cloud.workflow, "action": action})
            if args.json
            else f"{action} · {cloud.workflow}"
        )


def launch(args, cloud, directory):
    """Share one pipeline from source selection through SSH for every worker."""
    if cloud.account == cloud.service_account and not args.plan:
        iap.verify(cloud)
    req = Request(
        args.kind,
        args.model,
        args.duration,
        args.region,
        flex_wait=getattr(args, "flex_wait", None) or 0,
        nat=args.nat,
        machine_type=args.machine,
    )

    def inputs():
        source = (
            worker.prepare(args.project, args.branch, directory)
            if args.project
            else None
        )
        saved = None
        if source and args.restore is not None:
            source, saved = restore.prepare(cloud, source, directory, args.restore)
        image, revision, selection = worker.select_image(
            cloud, args.kind, args.image, source
        )
        return source, image, revision, selection, saved

    # Source and image checks are independent of machine and zone availability.
    with ThreadPoolExecutor(max_workers=1) as pool:
        ready = pool.submit(inputs)
        report = plan(cloud, req)
        progress.stage(
            "Checking project and image" if args.project else "Checking the VM image"
        )
        source, image, revision, selection, saved = ready.result()
    req = replace(req, image=image)
    report["image"] = image or IMAGES[args.kind]
    details = {}
    if saved:
        details["restore"] = saved
    if source:
        details.update(
            code_project=source.name, branch=source.branch, revision=source.revision
        )
        if getattr(source, "dirty", False):
            details["dirty"] = True
            if not args.plan:
                print(
                    "Local changes excluded · using the selected commit as the base.",
                    file=sys.stderr,
                )
    if not selection:
        if args.image and args.image != "auto":
            selection = {
                "match": "explicit",
                "reason": "Selected with the image argument.",
            }
        else:
            selection = {
                "match": "default",
                "reason": "Default GPU image."
                if args.kind == "gpu"
                else "No project selected.",
            }
    details["image_selection"] = selection
    if args.model == "SPOT":
        from allocator.leases import NOTICE_SECONDS

        details["preemption_notice_seconds"] = NOTICE_SECONDS
    report.update(details)
    if args.plan:
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            show_plan(report)
        if not report["ranked"]:
            raise SystemExit(1)
        return
    if any(x["source"].startswith("Flex advice") for x in report["ranked"]):
        print(
            "Flex forecasts unavailable for some regions. Using the Flex scheduler for those zones.",
            file=sys.stderr,
        )
    if source:
        report["repository_id"] = restore.repository_id(
            source.origin, source.name, source.branch
        )
    archive = worker.package(directory, source)
    match = selection["match"]
    if match not in ("exact", "compatible"):
        match = "fallback"
    with setup_lease(cloud, req, report) as lease:
        name, zone = lease["name"], lease["zone"]
        direct = (
            f"gcloud compute ssh {name} --tunnel-through-iap --project={cloud.project} "
            f"--zone={zone} --account={cloud.account}"
        )
        if not args.json:
            print(
                f"Lease {path_for(name, lease['owner'])}\nRetire early with allocate release {name}",
                file=sys.stderr,
            )
        host = lifecycle.connection(cloud, lease)
        messages = worker.install(
            host,
            archive,
            source,
            cloud=cloud,
            seed=args.kind == "cpu"
            and bool(revision or image and "/projects/" + cloud.project + "/" in image),
            match=match,
            verbose=args.verbose,
        )
        if messages:
            details["setup"] = messages
        receipt.emit(args.kind, {**lease, **details}, direct, as_json=args.json)
    short = args.kind
    try:
        lifecycle.connect(cloud, lease, ready=True, announce=not args.json)
    except lifecycle.ERRORS as error:
        print(
            f"{args.kind.upper()} allocated. SSH alias unchanged. {error}\n"
            f"Use the printed connect command or retry with allocate ssh {short} {name}",
            file=sys.stderr,
        )


@contextmanager
def setup_lease(cloud, req, report):
    """Own rollback from admission through the launch receipt."""
    lease = None
    previous = {}
    cancelled = None
    finished = False

    def check_cancel():
        if cancelled is not None:
            raise SystemExit(128 + cancelled)

    def cancel(signum, frame):
        nonlocal cancelled
        if cancelled is None and not finished:
            cancelled = signum
            # Let an outstanding create resolve before releasing its exact VM.
            if lease is not None:
                check_cancel()

    try:
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous[sig] = signal.signal(sig, cancel)
        try:
            lease = admit(cloud, req, report, check_cancel=check_cancel)
            check_cancel()
            yield lease
        finally:
            # Close cancellation inside the protected block. A signal arriving
            # here still reaches rollback, and later signals cannot interrupt it.
            finished = True
    except BaseException:
        if lease is None:
            raise
        release(cloud, lease["name"])
        raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def entrypoint():
    """Run the same command from the installed launcher or worker."""
    try:
        result = main()
        if isinstance(result, int) and result:
            sys.exit(result)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        if "--json" in sys.argv[1:]:
            print(json.dumps({"error": str(error)}))
            sys.exit(1)
        sys.exit(str(error))


if __name__ == "__main__":
    entrypoint()
