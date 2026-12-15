"""Inspect and manage private CPU cache images."""

import json
import tempfile
from pathlib import Path

from . import project, worker
from .cloud import error_message


def parser(group, *, region_name):
    """Register CPU image lifecycle commands under the Allocate CLI."""
    actions = group.add_subparsers(dest="action", metavar="COMMAND")

    def command(name, help, **kwargs):
        return actions.add_parser(
            name, help=help, description=help, allow_abbrev=False, **kwargs
        )

    listing = command("list", "List managed CPU images")
    inspect = command(
        "inspect", "Show the boot choice for a project or inspect an image by name"
    )
    build = command("build", "Build or refresh a CPU image", aliases=["update"])
    for sub in (listing, inspect):
        sub.add_argument("--json", action="store_true", help="Print JSON")
    for sub in (inspect, build):
        sub.add_argument(
            "project",
            metavar="PROJECT",
            help="Git checkout name, path or repository URL",
        )
        sub.add_argument("--branch", help="Use a committed branch")
    build.add_argument(
        "--region",
        type=region_name,
        help="Build and test region (defaults to the first configured region or us-west4)",
    )
    build.add_argument(
        "--plan", action="store_true", help="Preview without creating resources"
    )
    prune = command(
        "prune",
        "Preview older verified CPU images",
    )
    delete = command("delete", "Preview removal by exact CPU image name")
    delete.add_argument("name", metavar="NAME")
    for sub in (prune, delete):
        sub.add_argument(
            "--apply", action="store_true", help="Permanently delete the listed images"
        )


def eligible(image):
    """Only current verified images count toward retention."""
    return bool(project.matches(image) and image["labels"].get("verified") == "yes")


def removals(images, name=None):
    """Allow exact managed names or retain the newest verified image in each family."""
    if name is not None:
        for image in images:
            if (
                project.managed(image)
                and image["name"] == name
                and image["status"] == "READY"
            ):
                return [image]
        raise ValueError(f"Expected a ready, managed CPU image: {name}")
    keep = {}
    targets = []
    for image in images:
        if (
            eligible(image)
            and keep.setdefault(image["family"], image["id"]) != image["id"]
        ):
            targets.append(image)
    return targets


def _from_checkout(cloud, args):
    with tempfile.TemporaryDirectory() as directory:
        source = worker.prepare(
            args.project, args.branch, Path(directory), bundle=False
        )
        if args.action in ("build", "update"):
            slug = project.project_slug(source.manifests)
            region = args.region or next(iter(cloud.settings.regions), "us-west4")
            return project.build(
                cloud,
                slug,
                source.manifests,
                source.revision,
                region,
                preview=args.plan,
            )
        _, _, result = worker.select_image(cloud, "cpu", "auto", source)
    if args.json:
        print(json.dumps(result))
    else:
        print(
            f"{result['project']}  {result['revision'][:12]}\n"
            f"{result['image']}  ({result['match']})\n{result['reason']}"
        )
        for line in result.get("changes") or []:
            print("  " + line)


def is_image_name(value):
    """Distinguish a managed image from a project path before resolving a checkout."""
    return project.IMAGE_NAME.fullmatch(value) is not None


def run(cloud, args):
    """Dispatch one operation and recheck the identity of each deletion target."""
    if args.action in ("build", "update"):
        return _from_checkout(cloud, args)
    if args.action == "inspect":
        if not is_image_name(args.project):
            return _from_checkout(cloud, args)
        if args.branch:
            raise ValueError("Use --branch with a Git project")
    images = project.inventory(cloud)
    if args.action in ("delete", "prune"):
        name = getattr(args, "name", None)
        targets = removals(images, name)
        if not targets:
            print("No older verified images.")
        for item in targets:
            if not args.apply:
                print(f"Would delete {item['name']}")
                continue
            current = removals(project.inventory(cloud), name)
            if item not in current:
                raise RuntimeError("Image inventory changed. Preview again.")
            op = cloud.call("/global/images/" + item["name"], "DELETE")
            result = cloud.wait("/global", op)
            if "error" in result:
                raise RuntimeError(error_message(result["error"]))
            print(f"Deleted {item['name']}")
        if targets and not args.apply:
            print("Use --apply to delete.")
    elif args.action == "inspect":
        image = next((i for i in images if i["name"] == args.project), None)
        if not image:
            raise ValueError(f"Unknown managed image: {args.project}")
        if args.json:
            print(json.dumps(image))
        else:
            for key in (
                "name",
                "family",
                "status",
                "creationTimestamp",
                "diskSizeGb",
                "architecture",
                "id",
            ):
                print(f"{key:<20} {image.get(key, '—')}")
            for key, value in sorted(image["labels"].items()):
                print(f"{key:<20} {value}")
    elif args.json:
        print(json.dumps(images))
    elif images:
        width = max(len(i["name"]) for i in images)
        print(f"{'IMAGE':<{width}}  CREATED      GB  STATUS")
        for i in images:
            status = (
                "verified"
                if eligible(i)
                else "deprecated"
                if i.get("deprecated")
                else "unverified"
                if i["status"] == "READY"
                else i["status"].lower()
            )
            print(
                f"{i['name']:<{width}}  {i['creationTimestamp'][:10]}  {i.get('diskSizeGb', '—'):>3}  {status}"
            )
    else:
        print("No managed images.")
