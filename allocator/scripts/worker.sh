#!/usr/bin/env bash
# Install a new worker from the bundle streamed over IAP.
set -euo pipefail
umask 077
infra=$PWD
scripts=$infra/allocator/scripts
trap 'rm -f -- "$infra/source.bundle" "$infra/recovery.tar.gz"' EXIT
settings=$1 model=$2 seed=$3
shift 3
project=${1:-}
mkdir -p "$HOME/.local/bin" "$HOME/.config/allocate"
printf '%s\n' "$settings" > "$HOME/.config/allocate/config.toml"
chmod 700 "$infra/allocator/cli.py"
ln -s "$infra/allocator/cli.py" "$HOME/.local/bin/allocate"
cat >> "$HOME/.bashrc" <<'PATHS'

# Allocate and project tools for interactive shells and remote editors.
case ":$PATH:" in
    *":$HOME/.local/bin:"*) ;;
    *) export PATH="$HOME/.local/bin:$PATH" ;;
esac
PATHS
# SSH commands can skip .bashrc and the user's login PATH.
if ! command -v allocate >/dev/null && [[ ! -e /usr/local/bin/allocate && ! -L /usr/local/bin/allocate ]]; then
    printf '%s\n' '#!/bin/sh' 'exec "$HOME/.local/bin/allocate" "$@"' > allocate-wrapper
    sudo -n install -m 755 allocate-wrapper /usr/local/bin/allocate
    rm allocate-wrapper
fi
export PATH="$HOME/.local/bin:$PATH"
[[ -z $project || $project =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$ ]]
printf '%s\n' "$project" > "$infra/launch-project"
if [[ $model == SPOT ]]; then
    # The watcher runs as the login user under the VM's attached identity.
    user=$(id -un)
    [[ $user =~ ^[a-z_][a-z0-9_-]*$ && $HOME == "/home/$user" ]]
    sudo -n tee /etc/systemd/system/allocate-preemption.service >/dev/null <<UNIT
[Unit]
Description=Allocate Spot preemption notice
After=network-online.target
[Service]
User=$user
Environment=HOME=$HOME
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/snap/bin
ExecStart=/usr/bin/python3 -IBu $infra/allocator/preempt.py $project
Restart=on-failure
RestartSec=3
UMask=0077
[Install]
WantedBy=multi-user.target
UNIT
    sudo -n systemctl daemon-reload
    sudo -n systemctl enable --now --quiet allocate-preemption.service
fi
if [[ $seed == 1 ]]; then
    test -d /opt/allocate-seed
    bash "$scripts/claim_image.sh"
fi
if [[ -z $project ]]; then exit 0; fi

branch=$2 revision=$3 origin=$4 user_name=$5 user_email=$6 match=$7
packages=()
for command in git curl; do
    command -v "$command" >/dev/null || packages+=("$command")
done
if (( ${#packages[@]} )); then
    sudo -n apt-get -o DPkg::Lock::Timeout=120 update -qq
    sudo -n env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y "${packages[@]}"
fi

workspace="$HOME/projects/$project"
mkdir -p "$HOME/projects"
[[ ! -e $workspace && ! -L $workspace ]]
git clone --single-branch --branch "$branch" -- "$infra/source.bundle" "$workspace"
cd "$workspace"
if [[ $(git rev-parse HEAD) != "$revision" ]]; then
    echo 'Git checkout differs from the selected launch revision.' >&2
    exit 1
fi
if [[ -n $origin ]]; then git remote set-url origin "$origin"; else git remote remove origin; fi
if [[ -n $user_name ]]; then git config --local user.name "$user_name"; fi
if [[ -n $user_email ]]; then git config --local user.email "$user_email"; fi
if [[ -f $infra/recovery.tar.gz ]]; then
    python3 -IB "$infra/allocator/recovery.py" "$infra/recovery.tar.gz" "$revision"
fi
# The Spot watcher can save the checkout once its original base is recorded.
printf '%s\n' "$branch" > "$infra/launch-branch"
printf '%s\n' "$revision" > "$infra/launch-revision"
if [[ -f uv.lock && -f pyproject.toml ]]; then
    if ! command -v uv >/dev/null; then
        bash "$scripts/install_uv.sh" "$HOME/.local/bin/uv"
    fi
    bash "$scripts/sync_environment.sh" "$match" uv sync --locked
else
    python3 -IB "$infra/allocator/environment.py"
fi
