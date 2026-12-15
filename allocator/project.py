"""Provision private VIPER storage and a tested, project-specific CPU image."""

import hashlib
import io
import json
import re
import subprocess
import tarfile
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

from . import metadata, progress
from .capacity_advisor import Request, plan
from .cloud import ApiError, error_message
from .environment import valid_bucket_name
from .leases import IMAGES, admit, release

SCRIPTS = Path(__file__).resolve().with_name("scripts")
STORAGE = "https://storage.googleapis.com/storage/v1/b"
RECOVERY_PERMISSIONS = (
    "storage.buckets.get",
    "storage.objects.get",
    "storage.objects.create",
    "storage.objects.list",
)
DEBIAN = "projects/debian-cloud/global/images/family/debian-12"
MANIFESTS = ("pyproject.toml", "uv.lock", ".python-version")
RECIPE = ("build_image.sh", "claim_image.sh", "install_uv.sh", "check_image.sh")
SLUG = r"[a-z][a-z0-9-]{0,27}"
IMAGE_NAME = re.compile(rf"(?P<family>allocate-(?P<slug>{SLUG})-cpu)-[0-9a-f]{{16}}")


class ProjectIdentityError(RuntimeError):
    """The selected project's number could not be established."""


def project_number(cloud):
    """Use verified VM identity on workers and Resource Manager elsewhere."""
    worker = cloud.service_account and cloud.account == cloud.service_account
    try:
        if worker:
            return metadata.worker_project_number(cloud)
        info = cloud.call(
            f"https://cloudresourcemanager.googleapis.com/v1/projects/{cloud.project}"
        )
        number = str(info["projectNumber"])
        if not number.isascii() or not number.isdecimal():
            raise ValueError("Invalid project number")
        return number
    except (OSError, RuntimeError, KeyError, TypeError, ValueError) as error:
        source = "VM metadata" if worker else "Cloud Resource Manager"
        raise ProjectIdentityError(
            f"Could not verify project {cloud.project} through {source}. {error}"
        ) from error


def bucket(cloud, name):
    """Create a missing private VIPER bucket and verify its ownership and policy."""
    if not valid_bucket_name(name):
        raise ValueError("Expected a GCS bucket name in viper.toml")
    owner = project_number(cloud)
    url = f"{STORAGE}/{name}"
    info = cloud.call(url, missing=True)
    if info is None:
        try:
            cloud.call(
                f"{STORAGE}?project={cloud.project}",
                "POST",
                {
                    "name": name,
                    "location": "US",
                    "storageClass": "STANDARD",
                    "iamConfiguration": {
                        "uniformBucketLevelAccess": {"enabled": True},
                        "publicAccessPrevention": "enforced",
                    },
                    "softDeletePolicy": {"retentionDurationSeconds": "604800"},
                },
            )
        except ApiError as error:
            if error.status != 409:
                raise
        info = cloud.call(url)
    verify_bucket(name, info, owner)
    return info


def verify_bucket(name, info, owner):
    """Reject foreign buckets and destinations without enforced public access prevention."""
    policy = info.get("iamConfiguration", {})
    if (
        not valid_bucket_name(name)
        or not owner
        or str(info.get("projectNumber")) != str(owner)
        or info.get("name") != name
        or not policy.get("uniformBucketLevelAccess", {}).get("enabled")
        or policy.get("publicAccessPrevention") != "enforced"
    ):
        raise ValueError(
            f"Unsafe or foreign bucket gs://{name}. Check ownership and access settings."
        )


def project_slug(files):
    """Normalize the committed project name for a CPU image family."""
    missing = [key for key in MANIFESTS if key not in files]
    if missing:
        raise ValueError("CPU images require committed files: " + ", ".join(missing))
    metadata = tomllib.loads(files["pyproject.toml"].decode()).get("project")
    name = metadata.get("name") if isinstance(metadata, dict) else None
    if not name or not isinstance(name, str):
        raise ValueError("Set project.name in pyproject.toml to build a CPU image")
    slug = re.sub("[-_.]+", "-", name.lower())
    if not re.fullmatch(SLUG, slug):
        raise ValueError("Unsupported project name for image family")
    return slug


def _family(slug):
    if not re.fullmatch(SLUG, slug):
        raise ValueError("Invalid image project")
    return f"allocate-{slug}-cpu"


def payload(files):
    """Build the tar archive used both for content hashing and for transfer."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for path, content in files.items():
            item = tarfile.TarInfo(path)
            item.size = len(content)
            archive.addfile(item, io.BytesIO(content))
    return stream.getvalue()


@contextmanager
def machine(cloud, region, *, base=None, image=None):
    """Release each temporary builder or verifier even if SSH or setup fails."""
    req = Request(
        "cpu",
        "STANDARD",
        1800,
        region,
        image=DEBIAN if base else image,
        build_source=base,
        test_image=image is not None,
        nat=cloud.settings.nat,
    )
    vm = admit(cloud, req, plan(cloud, req))
    try:
        print(f"Temporary {vm['name']} in {vm['zone']}", flush=True)
        yield connection(cloud, vm)
    finally:
        release(cloud, vm["name"])
        print(f"Released {vm['name']} and its disks", flush=True)


def ssh_route(cloud, vm):
    """Build the IAP route for the resolved account, project and VM."""
    ssh = [
        "gcloud",
        "compute",
        "ssh",
        vm["name"],
        "--quiet",
        "--tunnel-through-iap",
        f"--project={cloud.project}",
        f"--account={cloud.account}",
        f"--zone={vm['zone']}",
    ]
    flags = ["--", "-a", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    return ssh, flags


def connection(cloud, vm):
    """Wait for IAP SSH readiness and return the worker command components."""
    ssh, flags = ssh_route(cloud, vm)
    progress.stage("Waiting for SSH through IAP")
    for attempt in range(1, 13):
        progress.detail(f"attempt {attempt}/12")
        test = subprocess.run(
            [*ssh, "--command=true", *flags],
            check=False,
            capture_output=True,
            timeout=60,
        )
        if not test.returncode:
            break
        if b"4033" in test.stderr:
            raise RuntimeError(
                f"IAP denied SSH for {cloud.account} in {cloud.project}."
            )
        time.sleep(3)
    else:
        raise RuntimeError(test.stderr.decode(errors="replace")[-800:])
    return vm, ssh, flags


def run_remote(host, files, script):
    """Stream the declared payload to a dedicated image worker over IAP."""
    progress.stage(
        "Building the CPU image"
        if script == "build_image.sh"
        else "Testing the CPU image"
    )
    vm, ssh, flags = host
    command = (
        f'set -eu; test "$(hostname -s)" = {vm["name"]}; '
        'work=$(mktemp -d); cd "$work"; tar -xf -; bash ' + script
    )
    subprocess.run(
        [*ssh, "--command=" + command, *flags],
        input=payload(files),
        check=True,
        timeout=1200,
    )


def operation(cloud, url, body):
    """Wait for a global image write and surface provider errors."""
    progress.stage(
        "Marking the image verified"
        if url.endswith("/setLabels")
        else "Creating the CPU image"
    )
    result = cloud.wait("/global", cloud.call(url, "POST", body))
    if "error" in result:
        raise RuntimeError(error_message(result["error"]))


def create(cloud, region, base, files, name, family):
    """Publish the verified source disk as an image pending a fresh boot check."""
    with machine(cloud, region, base=base["selfLink"]) as host:
        vm = host[0]
        run_remote(host, files, "build_image.sh")
        disk = cloud.call(f"/zones/{vm['zone']}/disks/{vm['name']}-target")
        if (
            disk["id"] != vm["target_id"]
            or disk["sourceImageId"] != base["id"]
            or len(disk["users"]) != 1
            or not disk["users"][0].endswith("/instances/" + vm["name"])
        ):
            raise RuntimeError("Unexpected image source")
        print(f"Creating {name} from unmounted Ubuntu disk", flush=True)
        operation(
            cloud,
            "/global/images?forceCreate=true",
            {
                "sourceDisk": disk["selfLink"],
                "name": name,
                "family": family,
                "labels": {"managed-by": "allocate", "verified": "no"},
                "guestOsFeatures": base["guestOsFeatures"],
            },
        )


def managed(image):
    """Check ownership and ensure the managed image name agrees with its family."""
    name = IMAGE_NAME.fullmatch(image.get("name", ""))
    return bool(
        name
        and image.get("family") == name["family"]
        and image.get("labels", {}).get("managed-by") == "allocate"
    )


def matches(image, family=None):
    """Check that an image belongs to the expected managed family and is usable."""
    return (
        image is not None
        and managed(image)
        and (family is None or image.get("family") == family)
        and image.get("status") == "READY"
        and image.get("architecture", "X86_64") == "X86_64"
        and not image.get("deprecated")
    )


def selected(cloud, slug, *, name=None):
    """Resolve a verified family or exact managed image without a Git checkout."""
    family = _family(slug)
    if name is not None:
        match = IMAGE_NAME.fullmatch(name)
        if not match or match["family"] != family:
            raise ValueError("Expected an exact image name in this family")
    path = name or "family/" + family
    image = cloud.call("/global/images/" + path, missing=True)
    if (
        matches(image, family)
        and (name is None or image["name"] == name)
        and image["labels"].get("verified") == "yes"
    ):
        return image["selfLink"]
    return None


def image_spec(cloud, slug, manifests):
    """Read only the ordered, immutable inputs used to create a CPU image."""
    family = _family(slug)
    try:
        files = {key: manifests[key] for key in MANIFESTS}
    except KeyError as error:
        raise ValueError(f"Missing committed image input {error.args[0]}") from None
    files.update({path: (SCRIPTS / path).read_bytes() for path in RECIPE})
    base = cloud.call("https://compute.googleapis.com/compute/v1/" + IMAGES["cpu"])
    return f"{family}-{digest(base, files)}", base, files


def digest(base, files):
    """Derive a short image identifier from the base image and recipe archive."""
    return hashlib.sha256(base["id"].encode() + payload(files)).hexdigest()[:16]


def runtime_key(base, files):
    """Identify images whose base, interpreter and build recipe match."""
    return digest(base, {k: files[k] for k in (".python-version", *RECIPE)})


def inventory(cloud):
    """Read all managed images in the active project, newest first."""
    params = {
        "fields": "nextPageToken,items(id,name,family,labels,status,architecture,deprecated,creationTimestamp,diskSizeGb,selfLink)"
    }
    images = []
    while True:
        page = cloud.call("/global/images?" + urlencode(params))
        images.extend(i for i in page.get("items", []) if managed(i))
        if not page.get("nextPageToken"):
            return sorted(images, key=lambda i: i["creationTimestamp"], reverse=True)
        params["pageToken"] = page["nextPageToken"]


def history(repo, revision):
    """Read up to 32 committed manifest changes, ignoring working tree edits."""

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", repo, *args], stderr=subprocess.DEVNULL
        )

    if (
        not isinstance(repo, Path)
        or not repo.is_dir()
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
    ):
        return
    try:
        commits = git("log", "-32", "--format=%H", revision, "--", *MANIFESTS)
        for commit in commits.decode().splitlines():
            try:
                yield {key: git("show", f"{commit}:{key}") for key in MANIFESTS}
            except subprocess.CalledProcessError:
                continue
    except subprocess.CalledProcessError:
        return


def resolve(cloud, slug, manifests, revision, repo=None, choice="auto"):
    """Return the best verified image, its expected name, seed inputs and reason."""
    name, base, files = image_spec(cloud, slug, manifests)
    family = _family(slug)
    candidates = {
        i["name"]: i
        for i in inventory(cloud)
        if matches(i, family)
        and i["labels"].get("verified") == "yes"
        and choice in ("auto", slug, i["name"])
    }
    if not candidates:
        return None, name, None, f"No verified CPU image available for {slug}."
    if name in candidates:
        return candidates[name], name, manifests, "Runtime and dependency files match."
    runtime = runtime_key(base, files)
    compatible = "Ubuntu, Python and build recipe match. Launch syncs the current lock and fetches missing packages."
    for image in candidates.values():
        if image["labels"].get("runtime") == runtime:
            commit = image["labels"].get("revision", "")
            if re.fullmatch("[0-9a-f]{40}", commit):
                old = next(history(repo, commit), None)
                if (
                    old
                    and image["name"] == f"{family}-{digest(base, {**files, **old})}"
                ):
                    return image, name, old, compatible
            return image, name, None, compatible
    # Older images lack runtime labels. Reproduce the original full digest
    # with the current base and recipe before trusting any historical cache.
    legacy = {k: i for k, i in candidates.items() if "runtime" not in i["labels"]}
    if legacy:
        for old in history(repo, revision):
            if old[".python-version"] == manifests[".python-version"]:
                key = digest(base, {**files, **old})
                if image := legacy.get(f"{family}-{key}"):
                    return image, name, old, compatible
        return (
            None,
            name,
            None,
            "No older CPU image matched the available Git history and build recipe.",
        )
    return (
        None,
        name,
        None,
        "Verified images differ in Ubuntu base, Python or build recipe.",
    )


def changes(old, new):
    """Summarize changed versions and sources without printing dependency URLs."""

    def packages(files):
        result = {}
        for pkg in tomllib.loads(files["uv.lock"].decode()).get("package", []):
            result.setdefault(pkg["name"], set()).add(
                (pkg.get("version", ""), json.dumps(pkg.get("source"), sort_keys=True))
            )
        return result

    def versions(entries):
        return ", ".join(sorted({v or "local" for v, _ in entries})) or "absent"

    before, after = packages(old), packages(new)
    lines = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key, set()), after.get(key, set())
        if a != b:
            delta = (
                f"{versions(a)} → {versions(b)}"
                if versions(a) != versions(b)
                else "source changed"
            )
            lines.append(f"{key}  {delta}")
    return lines


def selection(cloud, slug, files, revision, repo=None, choice="auto"):
    """Report the selected boot image and pin the requested checkout on fallback."""
    image, expected, old, reason = resolve(cloud, slug, files, revision, repo, choice)
    details = {
        "project": slug,
        "revision": revision,
        "expected": expected,
        "link": image["selfLink"] if image else None,
        "reason": reason,
    }
    if not image:
        return dict(details, image="Ubuntu 24.04", match="fallback")
    if image["name"] == expected:
        return dict(details, image=expected, match="exact")

    return dict(
        details,
        image=image["name"],
        match="compatible",
        changes=changes(old, files) if old else None,
    )


def build(cloud, slug, manifests, revision, region, *, preview=False):
    """Create or reuse a CPU image and mark it verified after a clean offline boot."""
    progress.stage("Checking for a matching CPU image")
    name, base, files = image_spec(cloud, slug, manifests)
    family = _family(slug)
    path = "/global/images/" + name
    image = cloud.call(path, missing=True)
    if image is None:
        if preview:
            print(f"Build and verify {name}")
            return
        create(cloud, region, base, files, name, family)
        image = cloud.call(path)
    if not matches(image, family) or image.get("name") != name:
        raise RuntimeError(f"Unexpected image {name}")
    labels = image["labels"]
    verified = labels.get("verified") == "yes"
    # The exact digest proves the inputs for verified images that predate
    # compatibility labels. Preserve valid provenance on a no-op rebuild.
    runtime = runtime_key(base, files)
    complete = labels.get("runtime") == runtime and re.fullmatch(
        "[0-9a-f]{40}", labels.get("revision", "")
    )
    if preview:
        action = "Verify"
        if verified:
            action = "Reuse" if complete else "Refresh metadata for"
        print(f"{action} {name}")
        return
    if not verified:
        with machine(cloud, region, image=image["selfLink"]) as host:
            run_remote(host, files, "check_image.sh")
    if not verified or not complete:
        operation(
            cloud,
            path + "/setLabels",
            {
                "labels": {
                    **labels,
                    "verified": "yes",
                    "runtime": runtime,
                    "revision": revision,
                },
                "labelFingerprint": image["labelFingerprint"],
            },
        )
    print(f"Verified CPU image {name}", flush=True)
