# Allocate

Start a private CPU or GPU worker on Google Cloud from a Git checkout. Allocate sends the selected commit over SSH, sets up the Python environment and prints a connection command. A time limit bounds each lease.

This is an alpha preview for macOS and Linux. Start with a private development project and a trusted storage bucket. The [release contract](docs/contract.md) describes the remaining acceptance tests.

## Quick start

Install [uv](https://docs.astral.sh/uv/), Git, OpenSSH and the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install). From the root of this preview checkout, install Allocate as an isolated tool. It requires Python 3.11 or later.

```sh
uv tool install .
allocate --version
```

If your shell cannot find `allocate`, run `uv tool update-shell` and open a new terminal. You can now work outside this checkout. To install a wheel instead, pass its path to `uv tool install`.

Change to the Git project you want to run. Allocate infers the repository, active gcloud account and cloud project. If you already have access to a prepared project, start with `allocate doctor`. Otherwise, run `allocate init` first.

```sh
allocate doctor
allocate cpu --spot --duration 8h --plan
```

A plan creates no resources. Drop the plan flag to start billable compute. Check the receipt for the selected zone, boot image, revision and SSH command.

```sh
allocate cpu --spot --duration 8h
ssh cpu
```

For a GPU, choose a time limit or supply one in your project configuration. The current GPU shape uses one L4.

```sh
allocate gpu --spot --duration 4h
ssh gpu
```

The SSH shortcut lives on the computer that ran Allocate. To connect from another computer, run `allocate ssh cpu` or `allocate ssh gpu` there. For multiple matching workers, supply the full name shown by `allocate status`.

## Check your workers

```sh
allocate status
allocate cost gpu --duration 2h
allocate time --json
allocate help cost
```

Run `allocate help` for the command list. Every command has examples. For nested commands, try `allocate help image inspect`. See [command output](docs/distribution.md#command-output) for scripting and exit codes.

## What gets copied

- Allocate bundles one committed branch. Local edits and untracked files stay on the launching machine. Use `--branch NAME` to choose another committed branch. A shallow clone needs `git fetch --unshallow`.
- A local repository can have no remote. For a private repository, clone it where you already have access. The bundle includes the branch history. The worker receives the Git author identity and a credential-free origin when available. Credentials stay off the worker. Set up a separate, appropriately scoped credential if you need remote writes there.
- `allocate doctor git --push` checks GitHub push permission for the configured account via the GitHub CLI. It sends no commits. GitHub authentication is optional for a local bundle.
- A committed `pyproject.toml` and `uv.lock` enable locked installation. An exact CPU cache match tries offline installation first. A compatible image synchronizes changed dependencies directly. Automatic selection falls back to Ubuntu if there is no suitable CPU image. The plan explains the choice. Use `allocate image inspect .` for details.
- `allocate cpu --bare` skips repository inference. To work from elsewhere, specify a checkout path, such as `allocate cpu ~/projects/model --plan`.

## Onboarding and permissions

Use `allocate init --gcp-project PROJECT_ID` to select a project explicitly. If the selection differs from gcloud and both configuration files are absent, init can save the selection in your user configuration. It leaves existing files alone. For unattended use, supply an authenticated identity and run `allocate init --non-interactive --json`. Use `allocate doctor gcp`, `git`, `network`, `image` or `viper` for individual checks. A warning identifies something the current identity could not verify.

An administrator can preview shared setup with `allocate init --admin --plan` and apply it with `allocate init --admin`. Review the selected project first. Billing must already be linked. Allow time for API activation and rerun setup after propagation. Organization policies, initial access to the project and permissions to launch or attach service accounts remain administrator responsibilities.

The normal launch path uses the default network and its regional subnets, private addresses and SSH through IAP. Administrator setup prepares the worker service account, tagged TCP 22 ingress from IAP and a port-restricted tunnel grant for the worker. The existing ephemeral NAT mechanism uses a separate cleanup identity and a Google Cloud Workflow. Allocate reuses managed infrastructure. A gateway can serve multiple workers until the last dependent private VM is gone. With `nat = "existing"`, Allocate requires a covering gateway and leaves its lifecycle to its owner.

## Optional configuration

Use `~/.config/allocate/config.toml` for personal defaults. The following sample selects a region and the default network policy.

```toml
[gcp]
regions = ["us-east4"]

[network]
nat = "ephemeral"
```

In a repository, an optional `allocate.toml` can choose worker settings.

```toml
[cpu]
machine = "e2-standard-8"
duration = "8h"
spot = true

[gpu]
accelerator = "L4"
duration = "4h"
spot = true

[environment]
image = "auto"
```

Explicit arguments take precedence over repository settings, then user settings, the active gcloud context and built-in defaults. The worker keeps its attached identity. Keep personal account names in user configuration or your existing CLI profiles.

## Pick up where you left off

Use `allocate init --viper --plan` to preview private storage setup. Run `allocate init --viper` to create missing storage and configuration. Existing `viper.toml` settings remain authoritative. Review and commit the file before launching. Run `allocate doctor viper` on the worker to check its effective permissions.

From the same checkout on your laptop, release today's worker and resume on a fresh one tomorrow. Release saves first. Preview a snapshot with `allocate save cpu --plan`. To take an extra snapshot while you work, run `allocate save cpu` from the laptop or `allocate save` on the worker.

```sh
allocate release cpu
allocate cpu --restore --spot --duration 8h
ssh cpu
```

`--restore` picks the newest save for your cloud account, project, repository, branch and launch commit. It also works on a GPU. To bring the changes back to a clean local checkout, run `allocate restore`. Preview the result or select a particular save with its ID.

```sh
allocate restore --list
allocate restore --plan
allocate restore
```

Recovery keeps unpublished commits on the launch branch, staged and unstaged edits, and VIPER pointers. **Stage new files you want to keep** with `git add`. Ordinary saves and release stop for untracked files. Git-ignored files stay on the worker and disappear with it. A Spot notice triggers a best-effort save of tracked work and valid pointers. Save important progress regularly.

If a release stops, the worker can still incur charges. Resolve the reported problem and retry. Use `--no-save` only after preserving your work elsewhere. Read the [recovery checklist](docs/recovery.md) for limits, storage permissions and troubleshooting.

## Verification

Run the following from a clean checkout with Python 3.11 or newer, Git, Bash, uv, Ruff and Pyrefly.

```sh
python3 -B -m unittest discover -s tests
ruff check allocator tests tools
pyrefly check allocator tools
uv build
python3 -B tools/check_install.py dist/*.whl
```

The tests use disposable Git checkouts and simulated cloud responses. The [installation check](docs/distribution.md) installs the wheel offline and exercises the worker payload outside the checkout.

The [release checker](docs/release-checker.md) compares attempted deletions with a Lean specification during development. It runs separately from the installed CLI.

## License

[MIT](LICENSE)
