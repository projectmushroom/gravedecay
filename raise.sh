#!/usr/bin/env bash
# raise.sh — the gravedecay ritual. Idempotent bootstrap: run as your normal
# administrator (sudo is used where needed); choose the appliance owner once.
#
#   ./raise.sh [--profile <profile>] [--root <dir>] [--user grave|current|<name>]
#              [--storage <mounted-volume> [--tools-only]]
#   ./raise.sh --storage-init   (standalone Btrfs maintenance after setup)
#
# Designed to be agent-supervised: it does the deterministic 90 %, prints
# clearly what it skipped, and leaves distro oddities to you/your agent.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Standalone maintenance mode on an already installed host. Use the
# administrator's trusted checkout, with no new unattended sudoers grant.
if [[ "${1:-}" == --storage-init && $# == 1 ]]; then
  [[ -z "${TMUX:-}" ]] || { echo "Use independent SSH outside tmux" >&2; exit 1; }
  for interpreter in /usr/bin/python3 /usr/bin/python3.11 /usr/bin/python3.12; do
    if "$interpreter" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
      exec sudo "$interpreter" -I "$REPO_DIR/libexec/btrfs-init.py" init
    fi
  done
  echo "Storage initialization requires system Python 3.8+" >&2
  exit 1
fi
GRAVE_ROOT="/srv/dev"
STORAGE_VOLUME=""
STORAGE_TOOLS_ONLY=0
PROFILE=""
OWNER_REQUEST=""
T3_PORT=4711
DASH_PORT=4712
TERM_PORT=4713
NET_PORT=4714

while [[ $# -gt 0 ]]; do
  case "$1" in
    --storage) STORAGE_VOLUME="${2:?--storage requires a mounted volume}"; shift 2 ;;
    --tools-only) STORAGE_TOOLS_ONLY=1; shift ;;
    --profile) PROFILE="$2"; shift 2 ;;
    --root)    GRAVE_ROOT="$2"; shift 2 ;;
    --user)    OWNER_REQUEST="${2:?--user requires grave, current, or a username}"; shift 2 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1"; exit 1 ;;
  esac
done

if (( STORAGE_TOOLS_ONLY )) && [[ -z "$STORAGE_VOLUME" ]]; then
  echo "--tools-only requires --storage" >&2; exit 1
fi

# Decide identity before package installs, service rendering, or tree claims.
# Existing appliances retain their owner even when an administrator reruns us.
source "$REPO_DIR/libexec/install-owner.sh"
INSTALL_CALLER=$(id -un)
OWNER_IMMUTABLE=0
if { command -v steamos-readonly >/dev/null 2>&1 && steamos-readonly status 2>/dev/null | grep -qx enabled; } \
   || findmnt -no OPTIONS / | grep -qw ro; then
  OWNER_IMMUTABLE=1
  [[ "$GRAVE_ROOT" != /srv/dev ]] || GRAVE_ROOT="$HOME/gravedecay"
fi
EXISTING_OWNER=$(owner_existing "$GRAVE_ROOT")
owner_choose "$OWNER_REQUEST" "$INSTALL_CALLER" "$EXISTING_OWNER" "$OWNER_IMMUTABLE"
RUN_USER="$OWNER_SELECTED"
printf 'Appliance owner: %s%s\n' "$RUN_USER" "$([[ -n "$EXISTING_OWNER" ]] && echo ' (existing installation)' || true)"
if [[ "$RUN_USER" != "$INSTALL_CALLER" ]]; then
  command -v sudo >/dev/null || { owner_error "install sudo before provisioning the appliance owner"; exit 1; }
  owner_repo="$REPO_DIR"
  if [[ -z "$EXISTING_OWNER" ]]; then
    if [[ $EUID == 0 ]]; then
      bash "$REPO_DIR/libexec/install-owner.sh" prepare "$RUN_USER" "$GRAVE_ROOT" "$REPO_DIR"
    else
      sudo bash "$REPO_DIR/libexec/install-owner.sh" prepare "$RUN_USER" "$GRAVE_ROOT" "$REPO_DIR"
    fi
    owner_repo="$GRAVE_ROOT/repos/gravedecay"
  fi
  sudo -u "$RUN_USER" test -r "$owner_repo/raise.sh" || {
    owner_error "$RUN_USER cannot read this checkout; rerun from that owner's checkout"; exit 1;
  }
  owner_args=(--root "$GRAVE_ROOT" --user "$RUN_USER")
  [[ -z "$STORAGE_VOLUME" ]] || owner_args+=(--storage "$STORAGE_VOLUME")
  (( ! STORAGE_TOOLS_ONLY )) || owner_args+=(--tools-only)
  [[ -z "$PROFILE" ]] || owner_args+=(--profile "$PROFILE")
  # sudo's login mode selects the account's real HOME and normal PATH. Do not
  # carry the administrator's provider tokens, GitHub config, or XDG paths in.
  exec sudo -iu "$RUN_USER" env -u SUDO_USER -u SUDO_UID -u SUDO_GID \
    bash "$owner_repo/raise.sh" "${owner_args[@]}"
fi
HOME_DIR=$(getent passwd "$RUN_USER" | cut -d: -f6)
RUN_GROUP=$(id -gn "$RUN_USER")
[[ "$HOME" == "$HOME_DIR" ]] || { owner_error "HOME does not match $RUN_USER; start a login shell for the appliance owner"; exit 1; }

GRN=$'\e[32m'; YLW=$'\e[33m'; BLD=$'\e[1m'; RST=$'\e[0m'
step() { printf '\n%b🪦 %s%b\n' "$BLD" "$*" "$RST"; }
ok()   { printf '  %b✓%b %s\n' "$GRN" "$RST" "$*"; }
skip() { printf '  %b–%b %s\n' "$YLW" "$RST" "$*"; }
enable_restart() {
  # `enable --now` starts an inactive unit but deliberately leaves an active
  # process untouched. Raise has just replaced scripts and unit files, so an
  # explicit restart is required for the running appliance to match disk.
  sudo systemctl enable "$@" >/dev/null
  # --no-block avoids a hang on some distros (Amazon Linux 2023) where systemd
  # waits for the restarted unit's notification. For HTTP services wait_http
  # polls the endpoint right after, so readiness is still verified without
  # blocking on systemd; timer/oneshot units are NOT polled — their next
  # scheduled run (or a manual `grave backup` etc.) is the real check.
  sudo systemctl restart --no-block "$@"
}
wait_http() {
  # wait_http <url> <label> — poll a freshly (re)started service for readiness,
  # then report ok/skip. NEVER aborts: `systemctl restart` on a Type=simple unit
  # returns before the socket is bound, so a bare `curl && ok` races the bind and
  # (with `set -e`) a failed top-level AND-list would kill the whole ritual.
  # --max-time is not optional: a curl that connects while the service is
  # mid-start can hang on a never-arriving response, and without a bound the
  # poll loop itself hangs forever (seen on AL2023, t3code restart).
  local url="$1" label="$2" i
  for i in 1 2 3 4 5; do
    curl -sf --max-time 5 -o /dev/null "$url" && { ok "$label"; return 0; }
    sleep 1
  done
  skip "$label — not answering yet (check: grave logs)"
}
# A steady-state re-raise IS the upgrade path: gravedecay-upgrade.service runs
# this script headless, where any sudo outside the scoped NOPASSWD set dies at
# a password prompt it can't answer (#89). Compare-first guards avoid writes
# when nothing changed. Changed CLIs use the installed grave root helper;
# services use the existing systemctl / tee grants. Fresh installs and older
# CLIs without the helper need an interactive bootstrap once.
same_file() { # both readable and byte-identical. sha256sum is coreutils —
  # guaranteed — while cmp is diffutils, which Arch's `base` meta-package
  # does NOT include: a swallowed `cmp: command not found` read as "differs"
  # and re-ran the privileged install on every raise (#85 smoke, phase 3).
  [[ -r "$1" && -r "$2" ]] && [[ "$(sha256sum <"$1")" == "$(sha256sum <"$2")" ]]
}
install_unit() { # install_unit <path under /etc/systemd/system>  (rendered file on stdin)
  local dest="/etc/systemd/system/$1" tmp
  tmp=$(mktemp)
  cat >"$tmp"
  if same_file "$tmp" "$dest"; then
    rm -f "$tmp"; return 0        # unchanged — no privileged write
  fi
  sudo tee "$dest" <"$tmp" >/dev/null
  rm -f "$tmp"
}
install_cli() { # install_cli <src> <dest> — changed CLIs must work headless too
  same_file "$1" "$2" && return 0
  if [[ "$IMMUTABLE" == 1 ]]; then
    install -m 755 "$1" "$2"      # ~/.local/bin — user-owned, no sudo
  elif sudo -n "$GRAVE_BIN" __install-cli --check >/dev/null 2>&1; then
    [[ "$2" == /usr/local/bin/grave || "$2" == /usr/local/bin/grave-workspaces ]] || {
      echo "unsupported privileged CLI destination: $2"; return 1;
    }
    sudo -n "$GRAVE_BIN" __install-cli "${2##*/}" <"$1"
  else
    if [[ ! -t 0 ]] && ! sudo -n true >/dev/null 2>&1; then
      echo "Headless CLI updates need a one-time interactive repair."
      echo "In a terminal as $RUN_USER, run: sudo -v && bash $REPO_DIR/raise.sh"
      return 1
    fi
    sudo install -m 755 "$1" "$2"
  fi
}
provision_agent_hooks() { # provision_agent_hooks <home> <helper>
  local home="$1" helper="$2" claude_dir codex_dir settings tmp codex_conf
  claude_dir="$home/.claude"; codex_dir="$home/.codex"
  mkdir -p "$claude_dir" "$codex_dir"
  settings="$claude_dir/settings.json"
  tmp=$(mktemp)
  if [[ -s "$settings" ]]; then
    if ! jq --arg cmd "$helper claude" '
      def hascmd($cmd): any(.[]?; any(.hooks[]?; .command == $cmd));
      .hooks = (.hooks // {})
      | .hooks.Stop = ((.hooks.Stop // []) as $a
          | if ($a | hascmd($cmd)) then $a
            else $a + [{"matcher":"","hooks":[{"type":"command","command":$cmd}]}] end)
      | .hooks.Notification = ((.hooks.Notification // []) as $a
          | if ($a | hascmd($cmd)) then $a
            else $a + [{"matcher":"","hooks":[{"type":"command","command":$cmd}]}] end)
    ' "$settings" >"$tmp"; then
      rm -f "$tmp"; tmp=""; skip "Claude settings.json is not valid JSON — agent hooks not changed"
    fi
  else
    jq --arg cmd "$helper claude" -n \
      '{hooks:{Stop:[{matcher:"",hooks:[{type:"command",command:$cmd}]}],Notification:[{matcher:"",hooks:[{type:"command",command:$cmd}]}]}}' >"$tmp"
  fi
  if [[ -n "$tmp" ]]; then
    mv "$tmp" "$settings"; chmod 600 "$settings"
  fi

  codex_conf="$codex_dir/config.toml"
  touch "$codex_conf"; chmod 600 "$codex_conf"
  if grep -q 'grave-agent-notify' "$codex_conf"; then
    :
  elif grep -qE '^[[:space:]]*notify[[:space:]]*=' "$codex_conf"; then
    skip "Codex notify already set — leaving $codex_conf unchanged"
  else
    printf '\nnotify = ["%s", "codex"]\n' "$helper" >>"$codex_conf"
  fi
}

[[ $EUID -eq 0 ]] && { echo "Run as your normal user, not root (sudo is used internally)."; exit 1; }
sudo -n systemctl --version >/dev/null 2>&1 || sudo -v || { echo "sudo access required"; exit 1; }

# ----------------------------------------------- 0. environment detection ----
# Immutable rootfs (stock SteamOS, Silverblue, …): /usr is read-only and an OS
# update REPLACES it, so we must never install into it — the toolchain lives
# under $HOME via Homebrew + rootless Docker, and GRAVE_ROOT moves off /srv
# (which rides the root image) onto persistent $HOME. See docs/STEAMOS.md.
IMMUTABLE=0
if command -v steamos-readonly >/dev/null 2>&1 && steamos-readonly status 2>/dev/null | grep -qx enabled; then
  IMMUTABLE=1
elif findmnt -no OPTIONS / 2>/dev/null | grep -qw ro; then
  IMMUTABLE=1
fi

# Gamewatch is a preference, not an immutable-host invariant. Positively detect
# stock SteamOS for its first-raise default; Silverblue and other immutable/dev
# boxes still get the watcher capability, but leave it off unless requested.
OS_ID="$(. /etc/os-release 2>/dev/null; printf '%s' "${ID:-}")"
STEAMOS=0
[[ "$OS_ID" == steamos ]] && STEAMOS=1

BREW_PREFIX=""
for p in /home/linuxbrew/.linuxbrew "$HOME_DIR/.linuxbrew"; do
  [[ -x "$p/bin/brew" ]] && { BREW_PREFIX="$p"; break; }
done
[[ -n "$BREW_PREFIX" ]] && eval "$("$BREW_PREFIX/bin/brew" shellenv bash)" 2>/dev/null || true

# A "managed toolchain" host keeps its dev tools under $HOME (Homebrew), not in
# the system package manager. Immutable rootfs implies it; a present Homebrew
# opts in explicitly.
MANAGED_TOOLCHAIN=0
[[ "$IMMUTABLE" == 1 || -n "$BREW_PREFIX" ]] && MANAGED_TOOLCHAIN=1

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

# Relocate GRAVE_ROOT off an immutable root image onto persistent $HOME.
if [[ "$IMMUTABLE" == 1 && "$GRAVE_ROOT" == "/srv/dev" ]]; then
  GRAVE_ROOT="$HOME_DIR/gravedecay"
fi

# Capture this before the layout step creates config/. It lets the preference
# migration distinguish a genuinely fresh raise from an older install where an
# absent gamewatch flag may be the operator's explicit opt-out.
GRAVE_CONFIG_EXISTED=0
[[ -d "$GRAVE_ROOT/config" ]] && GRAVE_CONFIG_EXISTED=1

# Tool binaries + an extra PATH so systemd services (and raise's own lookups)
# find the durable toolchain that lives under $HOME.
TOOLPATH=""
if [[ "$MANAGED_TOOLCHAIN" == 1 && -n "$BREW_PREFIX" ]]; then
  # native addons (t3's node-pty) are built against a pinned Node LTS keg —
  # prefer it so `env node` in the services resolves to the matching ABI
  T3_NODE_DIR="$(ls -d "$BREW_PREFIX"/opt/node@*/bin 2>/dev/null | sort -V | tail -1)"
  [[ -z "${T3_NODE_DIR:-}" ]] && T3_NODE_DIR="$(dirname "$(command -v node 2>/dev/null || echo /usr/bin/node)")"
  # ~/.local/bin holds the durable CLIs (grave, t3, gh) on an immutable rootfs.
  # grave is threaded in absolutely (GRAVEDECAY_GRAVE), but the dashboard looks
  # up t3/gh by name, so this dir MUST be on the services' PATH too — omitting
  # it 404'd the T3 token button and the GitHub panel.
  TOOLPATH="$T3_NODE_DIR:$BREW_PREFIX/bin:$HOME_DIR/bin:$HOME_DIR/.local/bin:"
fi
export PATH="$HOME_DIR/.local/bin:$TOOLPATH$PATH"

TTYD_BIN="$(command -v ttyd 2>/dev/null || echo /usr/bin/ttyd)"
T3_BIN="$(command -v t3 2>/dev/null || echo /usr/bin/t3)"
DOCKER_BIN="$(command -v docker 2>/dev/null || echo /usr/bin/docker)"
# The interpreter that runs the dashboard/gateway units AND receives the Web
# Push crypto dependency — one resolution for both, or they drift (#92: probe
# said cryptography present in brew python while the unit ran /usr/bin/python3,
# leaving the 🔔 enable button dead). Resolved through TOOLPATH, so managed-
# toolchain hosts get the DURABLE brew python: /usr/bin/python3 rides the
# immutable image (no pip, no ensurepip) and its user site is version-bumped
# away by every OS update.
PYTHON_BIN="$(command -v python3 2>/dev/null || echo /usr/bin/python3)"

# The grave CLI normally installs to /usr/local/bin, but on an immutable rootfs
# that is read-only — install into the user's ~/.local/bin (durable, on PATH)
# instead, and thread the path through the dashboard + sudoers.
if [[ "$IMMUTABLE" == 1 ]]; then
  GRAVE_BIN="$HOME_DIR/.local/bin/grave"
else
  GRAVE_BIN="/usr/local/bin/grave"
fi
GRAVE_AGENT_NOTIFY="$GRAVE_ROOT/scripts/grave-agent-notify"

# Who may press the dashboard's action buttons (mode flips, reboot, T3 pairing
# token). Tailnet viewers not in this list are read-only. Default to the box
# owner's Tailscale login once logged in, so the operator isn't locked out of
# their own box; override with GRAVEDECAY_ALLOWED_USERS (comma-separated). This
# populates on the re-raise after `tailscale up`.
ALLOWED_USERS="${GRAVEDECAY_ALLOWED_USERS:-}"
if [[ -z "$ALLOWED_USERS" ]] && command -v tailscale >/dev/null 2>&1 \
   && command -v jq >/dev/null 2>&1 && tailscale status --peers=false >/dev/null 2>&1; then
  ALLOWED_USERS="$(tailscale status --json 2>/dev/null | jq -r '.User[(.Self.UserID|tostring)].LoginName // empty')"
fi

# Rootless Docker? (per-user daemon, no sudo — the durable choice on SteamOS)
DOCKER_ROOTLESS=0
DOCKER_HOSTV=""
if docker context inspect rootless >/dev/null 2>&1 || [[ -S "/run/user/$(id -u)/docker.sock" ]]; then
  DOCKER_ROOTLESS=1
  DOCKER_HOSTV="unix:///run/user/$(id -u)/docker.sock"
  export DOCKER_HOST="$DOCKER_HOSTV"
fi

# The OpenSSH server unit is `sshd` on Arch/Fedora but `ssh` on Debian/Ubuntu.
# Detect it so the dashboard's unit list and doctor don't report a healthy box's
# ssh as missing.
SSHD_UNIT=sshd
systemctl list-unit-files ssh.service >/dev/null 2>&1 \
  && ! systemctl list-unit-files sshd.service >/dev/null 2>&1 && SSHD_UNIT=ssh
# System units the dashboard reports. Rootless docker is a --user unit, so it's
# dropped from the system list (the Docker panel still shows it via `docker ps`).
if [[ "$DOCKER_ROOTLESS" == 1 ]]; then
  UNITS="t3code,gravedecay,gravedecay-term,gravedecay-net,tailscaled,$SSHD_UNIT"
else
  UNITS="t3code,gravedecay,gravedecay-term,gravedecay-net,tailscaled,$SSHD_UNIT,docker"
fi

# ------------------------------------------------------------ 1. packages ----
step "Packages"
if [[ "$MANAGED_TOOLCHAIN" == 1 ]]; then
  # Immutable / Homebrew host: the toolchain lives under $HOME and must NOT be
  # installed into read-only /usr (an OS update would erase it). Verify the
  # durable tools are present — bootstrap them first per docs/STEAMOS.md.
  missing=()
  for t in git tmux curl jq python3 node npm docker ttyd t3; do
    command -v "$t" >/dev/null 2>&1 || missing+=("$t")
  done
  if ((${#missing[@]})); then
    skip "durable toolchain incomplete — missing: ${missing[*]}"
    echo "  Bootstrap it under \$HOME first (Homebrew + rootless Docker):"
    echo "  see docs/STEAMOS.md, then rerun ./raise.sh --profile steam-machine"
    exit 1
  fi
  ok "durable toolchain present (Homebrew + rootless Docker, under \$HOME)"
  # Web Push needs python 'cryptography' (VAPID/RFC 8291 — see
  # docs/NOTIFICATIONS.md). Best-effort here: without it the dashboard still
  # runs and ntfy notifications are unaffected, so this never blocks a raise.
  if ! "$PYTHON_BIN" -c 'import cryptography' 2>/dev/null; then
    "$PYTHON_BIN" -m pip install --quiet --user cryptography 2>/dev/null \
      || "$PYTHON_BIN" -m pip install --quiet --user --break-system-packages cryptography 2>/dev/null \
      || skip "python 'cryptography' unavailable — Web Push disabled (ntfy unaffected)"
  fi
elif command -v pacman >/dev/null; then
  # Probe first (pacman -T is an unprivileged query): a steady-state re-raise
  # — the headless upgrade path (#89) — must not run sudo pacman, which is
  # outside the scoped NOPASSWD grant and dies at a password prompt there.
  PACMAN_PKGS=(git tmux curl jq python docker docker-compose nodejs npm ufw nftables
    lm_sensors python-pillow python-cryptography ttyd openssh tailscale)
  [[ -z "$STORAGE_VOLUME" ]] || PACMAN_PKGS+=(rsync)
  if pacman -T "${PACMAN_PKGS[@]}" >/dev/null; then
    skip "packages already installed — no privileged install"
  else
    sudo pacman -S --needed --noconfirm "${PACMAN_PKGS[@]}"
  fi
  ok "packages present"
elif command -v zypper >/dev/null; then
  # openSUSE Leap 15.x: /usr/bin/python3 is still 3.6 (grave needs 3.8+) and
  # plain `nodejs` is too old for T3 Code, so pull the versioned packages and
  # point PYTHON_BIN at the 3.11 interpreter below. ttyd is fetched after.
  # Check zypper before apt-get: older Leap releases can ship an apt-get
  # compatibility frontend which is not Debian's package manager.
  ZYPPER_PKGS=(git tmux curl jq docker nftables sensors)
  [[ -z "$STORAGE_VOLUME" ]] || ZYPPER_PKGS+=(rsync)
  if [[ -f "$GRAVE_ROOT/config/leap42-compat" ]]; then
    # The explicit legacy bootstrap supplies these runtimes; Leap 42.3 has
    # no python311/nodejs22 packages. Do not undo its pinned toolchain.
    skip "using opt-in Leap 42.3 compatibility runtime"
  else
    ZYPPER_PKGS+=(python311 python311-Pillow python311-cryptography docker-compose nodejs22 npm22)
  fi
  sudo zypper --non-interactive install --no-recommends "${ZYPPER_PKGS[@]}" \
    || skip "some packages failed — fix names for your distro and rerun"
  ok "packages present"
elif command -v apt-get >/dev/null; then
  # non-fatal: headless re-raise (#89) has no password for out-of-scope sudo,
  # and the install below already tolerates failure the same way
  sudo apt-get update -qq || skip "apt-get update failed (headless re-raise?) — continuing"
  sudo apt-get install -y ${STORAGE_VOLUME:+rsync} git tmux curl jq python3 docker.io docker-compose-v2 \
    nodejs npm ufw nftables lm-sensors python3-pil python3-cryptography ttyd || skip "some packages failed — fix names for your distro and rerun"
  ok "packages present"
elif command -v dnf >/dev/null; then
  # Amazon Linux 2023 (ID=amzn) is dnf-based but not Fedora: no `docker-compose`
  # package at all, the default `nodejs` is v18 (T3 Code needs 22+), and the
  # base AMI ships no C++ toolchain for node-pty's native build. Plain Fedora
  # doesn't have these particular gaps, so scope the extra packages to amzn.
  AMZN_LINUX=0
  grep -qE '^ID="?amzn"?$' /etc/os-release 2>/dev/null && AMZN_LINUX=1
  DNF_PKGS=(git tmux curl jq python3 docker nftables lm_sensors python3-pillow python3-cryptography)
  [[ -z "$STORAGE_VOLUME" ]] || DNF_PKGS+=(rsync)
  DNF_FLAGS=()
  if [[ "$AMZN_LINUX" == 1 ]]; then
    DNF_PKGS+=(nodejs22 nodejs22-npm gcc-c++ make firewalld)
    # AL2023's base AMI ships curl-minimal, which dnf treats as conflicting
    # with the full curl package — without --allowerasing the whole install
    # transaction fails and nothing gets installed.
    DNF_FLAGS+=(--allowerasing)
  else
    DNF_PKGS+=(docker-compose nodejs npm)
  fi
  sudo dnf install -y "${DNF_FLAGS[@]}" "${DNF_PKGS[@]}" \
    || skip "some packages failed — fix names for your distro and rerun"
  if [[ "$AMZN_LINUX" == 1 ]]; then
    sudo alternatives --set node /usr/bin/node-22 >/dev/null 2>&1 || true
    # `|| true` above swallows a failed alternatives switch — and T3 Code hard
    # requires node ^22.16 || ^23.11 || >=24.10, so verify the ACTIVE node
    # rather than trusting the command ran.
    node_major=$(node -v 2>/dev/null | sed -E 's/^v([0-9]+).*/\1/')
    [[ "${node_major:-0}" -ge 22 ]] || skip "node 22 not active (node -v: $(node -v 2>/dev/null || echo missing)) — run: sudo alternatives --set node /usr/bin/node-22"
  fi

  # docker-compose isn't a real dnf package on Amazon Linux 2023 (and dnf's
  # partial-failure behavior means the install above silently drops it) —
  # fetch the official Compose plugin binary instead, pinned by sha256: a
  # root-owned binary pulled straight off the network must be verified
  # (hashes from the release's checksums.txt). Download unprivileged to a
  # temp file and sudo-install only after the checksum passes.
  if ! docker compose version >/dev/null 2>&1; then
    case "$(uname -m)" in
      x86_64)  compose_asset=docker-compose-linux-x86_64
               compose_sha=fbb4853d3f2148b0f2f0916f8971c9e500784e4e4949324934fc0b7dc2ed5016 ;;
      aarch64) compose_asset=docker-compose-linux-aarch64
               compose_sha=8fed7b79b8bd1cb0624142f7d723c3cc67ba747c77ed69abbdefdc77a6d416d1 ;;
      *)       compose_asset="" ;;
    esac
    if [[ -z "$compose_asset" ]]; then
      skip "docker compose: no prebuilt binary for $(uname -m) — install the plugin manually"
    else
      compose_tmp=$(mktemp)
      if curl -fsSL "https://github.com/docker/compose/releases/download/v2.30.3/$compose_asset" -o "$compose_tmp" \
          && [[ "$(sha256sum <"$compose_tmp" | cut -d' ' -f1)" == "$compose_sha" ]] \
          && sudo mkdir -p /usr/libexec/docker/cli-plugins \
          && sudo install -m 755 "$compose_tmp" /usr/libexec/docker/cli-plugins/docker-compose; then
        ok "docker compose plugin installed (no dnf package on this distro)"
      else
        skip "docker compose plugin fetch/verify failed — install it manually"
      fi
      rm -f "$compose_tmp"
    fi
  fi

  ok "packages present"
else
  skip "unknown package manager — install git tmux curl jq python3 docker nodejs npm manually"
fi

# Prefer the newest python3.x on PATH when the distro's `python3` is too old
# for the grave CLI (walrus operator, 3.8+): openSUSE Leap pins python3 to 3.6.
if ! "$PYTHON_BIN" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
  newer="$(compgen -c python3. | grep -E '^python3\.[0-9]+$' | sort -t. -k2 -n | tail -1)"
  if [[ -n "$newer" ]]; then
    PYTHON_BIN="$(command -v "$newer")"
    ok "python3 too old — units will run $PYTHON_BIN"
  else
    skip "python3 is $("$PYTHON_BIN" --version 2>&1) — grave needs 3.8+; install a newer python3 and rerun"
  fi
fi

if ! command -v ttyd >/dev/null; then
  # ttyd isn't packaged for Fedora-family dnf repos (Amazon Linux included)
  # or openSUSE; fetch the static release binary instead of skipping the
  # web terminal. Runs after every package-manager branch, so any distro
  # whose repo lacks ttyd gets the same pinned binary.
  # sha256-pinned like compose above (hashes from the release's SHA256SUMS).
  case "$(uname -m)" in
    x86_64)  ttyd_asset=ttyd.x86_64
             ttyd_sha=8a217c968aba172e0dbf3f34447218dc015bc4d5e59bf51db2f2cd12b7be4f55 ;;
    aarch64) ttyd_asset=ttyd.aarch64
             ttyd_sha=b38acadd89d1d396a0f5649aa52c539edbad07f4bc7348b27b4f4b7219dd4165 ;;
    *)       ttyd_asset="" ;;
  esac
  if [[ -z "$ttyd_asset" ]]; then
    skip "ttyd: no prebuilt binary for $(uname -m) — install it manually for the web terminal"
  else
    ttyd_tmp=$(mktemp)
    if curl -fsSL "https://github.com/tsl0922/ttyd/releases/download/1.7.7/$ttyd_asset" -o "$ttyd_tmp" \
        && [[ "$(sha256sum <"$ttyd_tmp" | cut -d' ' -f1)" == "$ttyd_sha" ]] \
        && sudo install -m 755 "$ttyd_tmp" /usr/local/bin/ttyd; then
      ok "ttyd installed from upstream release (not in this distro's repos)"
    else
      skip "ttyd not in repos and release fetch/verify failed — install it manually for the web terminal"
    fi
    rm -f "$ttyd_tmp"
  fi
fi
# Re-resolve: on a first raise the binary did not exist when TTYD_BIN was
# captured above, and a fetched ttyd lands in /usr/local/bin, not /usr/bin.
TTYD_BIN="$(command -v ttyd 2>/dev/null || echo "$TTYD_BIN")"

storage_helper="$REPO_DIR/libexec/storage-layout.py"
if [[ "$IMMUTABLE" == 0 ]]; then
  if grep -qx '# BEGIN gravedecay storage' /etc/fstab; then
    "$PYTHON_BIN" "$storage_helper" check
  elif [[ -z "$STORAGE_VOLUME" && ! -f /etc/gravedecay/grave.conf ]]; then
    "$PYTHON_BIN" "$storage_helper" plan --root "$GRAVE_ROOT" || skip "could not inspect storage"
  fi
fi

# -------------------------------------------------------------- 2. layout ----
step "Layout at $GRAVE_ROOT"
# mkdir/chown/find are NOT in the scoped sudoers — skip the privileged claim
# entirely when the tree already exists and is owned (#89: the headless
# upgrade died right here on its first out-of-scope sudo).
layout_ok=1
for d in repos agents docker config/secrets logs scripts backups docs; do
  [[ -d "$GRAVE_ROOT/$d" ]] || layout_ok=0
done
[[ "$(stat -c %U "$GRAVE_ROOT" 2>/dev/null)" == "$RUN_USER" ]] || layout_ok=0
if [[ "$layout_ok" == 1 ]]; then
  skip "tree present and owned by $RUN_USER — no privileged changes"
else
  sudo mkdir -p "$GRAVE_ROOT"/{repos,agents,docker,config/secrets,logs,scripts,backups,docs}
  # Claim the owner-managed tree, but NEVER recurse into the multi-user subtrees:
  # workspaces/<slug> is owned by grave-<slug> (collaborators' creds live there) and
  # config/workspace-services/*.env must stay root-owned (grave-workspaces refuses a
  # non-root env, and the @-units run as grave-%i). A blanket `chown -R $GRAVE_ROOT`
  # on re-raise stole both and crash-looped every workspace. On a fresh/single-user
  # box these paths don't exist yet, so the prune is a no-op.
  sudo chown "$RUN_USER:$RUN_GROUP" "$GRAVE_ROOT"
  sudo find "$GRAVE_ROOT" -mindepth 1 \
    \( -path "$GRAVE_ROOT/workspaces" -o -path "$GRAVE_ROOT/config/workspace-services" \) -prune \
    -o -exec chown "$RUN_USER:$RUN_GROUP" {} +
fi
chmod 700 "$GRAVE_ROOT/config/secrets"
printf '%s\n' "$RUN_USER" >"$GRAVE_ROOT/config/owner"
chmod 644 "$GRAVE_ROOT/config/owner"
if [[ -n "$STORAGE_VOLUME" ]]; then
  [[ "$IMMUTABLE" == 0 && "$PYTHON_BIN" == /usr/bin/* ]] || {
    echo "Storage migration requires a mutable host and system Python" >&2; exit 1;
  }
  storage_args=(migrate "$STORAGE_VOLUME" --root "$GRAVE_ROOT")
  (( ! STORAGE_TOOLS_ONLY )) || storage_args+=(--tools-only)
  sudo "$PYTHON_BIN" -I "$storage_helper" "${storage_args[@]}"
fi
install -m 644 "$storage_helper" "$GRAVE_ROOT/scripts/storage-layout.py"
install -m 644 "$REPO_DIR/libexec/btrfs-init.py" "$GRAVE_ROOT/scripts/btrfs-init.py"
if [[ ! -e "$HOME_DIR/Projects" ]]; then
  ln -s "$GRAVE_ROOT/repos" "$HOME_DIR/Projects"
  ok "~/Projects → $GRAVE_ROOT/repos"
else
  skip "~/Projects already exists"
fi
# grave.conf + selfheal reference the canonical $GRAVE_ROOT/repos/gravedecay for
# post-/etc-reset recovery, but raise.sh may be run from any checkout (e.g.
# ~/dev/gravedecay). Link the canonical path to this checkout so the recovery
# one-liner always finds raise.sh — the link lives under $GRAVE_ROOT, so it
# survives a SteamOS OS update that wipes /etc.
CANON_REPO="$GRAVE_ROOT/repos/gravedecay"
if [[ "$REPO_DIR" != "$CANON_REPO" && ! -e "$CANON_REPO" ]]; then
  ln -sfn "$REPO_DIR" "$CANON_REPO"
  ok "canonical repo path $CANON_REPO → $REPO_DIR"
fi
cp -n "$REPO_DIR/config/tmux.conf" "$GRAVE_ROOT/config/tmux.conf" 2>/dev/null || true
# Gravekeeper instructions: owner-editable like tmux.conf. The provider CLIs
# read them as CLAUDE.md / AGENTS.md from the Keeper's working directory.
cp -n "$REPO_DIR/config/GRAVEKEEPER.md" "$GRAVE_ROOT/config/GRAVEKEEPER.md" 2>/dev/null || true
mkdir -p "$GRAVE_ROOT/config/keeper"
ln -sfn ../GRAVEKEEPER.md "$GRAVE_ROOT/config/keeper/CLAUDE.md"
ln -sfn ../GRAVEKEEPER.md "$GRAVE_ROOT/config/keeper/AGENTS.md"
cp "$REPO_DIR/docs/"*.md "$GRAVE_ROOT/docs/" 2>/dev/null || true
ok "layout ready"

# ------------------------------------------------------- 3. grave CLI+conf ----
step "grave CLI"
[[ "$IMMUTABLE" == 1 ]] && mkdir -p "$(dirname "$GRAVE_BIN")"   # /usr/local is read-only here
install_cli "$REPO_DIR/bin/grave" "$GRAVE_BIN"
install_cli "$REPO_DIR/bin/grave-workspaces" "$(dirname "$GRAVE_BIN")/grave-workspaces"
# Fixed-logic firewall wrappers — the ONLY firewall-cmd surface the sudoers
# grants. Install before the sudoers step below so the granted paths exist by
# the time the rule is written. Skipped on immutable hosts: /usr is read-only
# there, and the steam-machine profile never runs the firewalld path.
if [[ "$IMMUTABLE" != 1 ]]; then
  for wrapper in firewall-harden firewall-status; do
    if ! same_file "$REPO_DIR/libexec/$wrapper" "/usr/libexec/gravedecay/$wrapper"; then
      [[ -d /usr/libexec/gravedecay ]] || sudo mkdir -p /usr/libexec/gravedecay
      sudo install -m 755 "$REPO_DIR/libexec/$wrapper" "/usr/libexec/gravedecay/$wrapper"
    fi
  done
fi
install -m 755 "$REPO_DIR/bin/grave-agent-notify" "$GRAVE_AGENT_NOTIFY"
if [[ -f "$GRAVE_ROOT/config/leap42-compat" ]]; then
  install -m 755 "$REPO_DIR/compat/leap42/check.sh" "$GRAVE_ROOT/scripts/leap42-check"
fi
provision_agent_hooks "$HOME_DIR" "$GRAVE_AGENT_NOTIFY"
[[ -d /etc/gravedecay ]] || sudo mkdir -p /etc/gravedecay
if [[ ! -f /etc/gravedecay/grave.conf ]]; then
  sed -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
      -e "s|@DOCKER_ROOTLESS@|$DOCKER_ROOTLESS|g" \
      -e "s|@DOCKER_HOST@|$DOCKER_HOSTV|g" \
      -e "s|@TOOL_PATH@|$TOOLPATH|g" \
      "$REPO_DIR/config/grave.conf.example" \
    | sudo tee /etc/gravedecay/grave.conf >/dev/null
  ok "installed /etc/gravedecay/grave.conf"
else
  skip "/etc/gravedecay/grave.conf exists — not overwritten"
fi

# The multi-user front door below is gated on MULTI_USER, which lives ONLY in
# grave.conf (`grave multiuser enable` sets it there, then re-runs this script).
# raise.sh never receives it as an env var — sudo scrubs the environment — so we
# must read it back from the installed conf, or the multi-user branch is dead and
# the migration silently leaves the box on single-user ports. Read in a subshell
# so the conf can't clobber the GRAVE_ROOT/ports raise.sh has already computed
# (e.g. a relocated GRAVE_ROOT on immutable hosts).
if [[ -f /etc/gravedecay/grave.conf ]]; then
  MULTI_USER=$(. /etc/gravedecay/grave.conf >/dev/null 2>&1; printf '%s' "${MULTI_USER:-0}")
  GATEWAY_PORT=$(. /etc/gravedecay/grave.conf >/dev/null 2>&1; printf '%s' "${GATEWAY_PORT:-4710}")
  NET_PORT=$(. /etc/gravedecay/grave.conf >/dev/null 2>&1; printf '%s' "${NET_PORT:-4714}")
fi

# In multi-user mode loopback is a shared network.  Establish this root-owned
# nftables boundary before starting the owner dashboard, then make every
# gateway/backend unit require it at boot.  No nft/kernel support is a hard
# failure: starting private workspace services without this guard is unsafe.
if [[ "${MULTI_USER:-0}" == 1 ]]; then
  sudo -n "$GRAVE_BIN" __users owner-privacy
  command -v nft >/dev/null || { echo "multi-user mode requires nftables; install it and rerun" >&2; exit 1; }
  for token_file in "$GRAVE_ROOT/config/secrets/gateway-token" "$GRAVE_ROOT/config/secrets/admin-dashboard.env"; do
    if [[ ! -s "$token_file" ]]; then
      if [[ "$token_file" == *admin-dashboard.env ]]; then
        (umask 077; printf 'GRAVEDECAY_BACKEND_TOKEN=%s\n' "$(python3 -c 'import secrets; print(secrets.token_hex(32))')" >"$token_file")
      else
        (umask 077; python3 -c 'import secrets; print(secrets.token_hex(32))' >"$token_file")
      fi
    fi
    [[ "$(stat -c '%U %a' "$token_file")" == "root 600" ]] || { sudo chown root:root "$token_file"; sudo chmod 600 "$token_file"; }
  done
  sed -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-boundary.service.tmpl" | install_unit gravedecay-boundary.service
  sudo -n "$GRAVE_BIN" __multiuser-prepare
  sed -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" "$REPO_DIR/systemd/gravedecay-multiuser-boundary.conf.tmpl" \
    | install_unit gravedecay.service.d/multiuser-boundary.conf
  install_unit gravedecay-net.service.d/multiuser-boundary.conf <"$REPO_DIR/systemd/gravedecay-net-boundary.conf.tmpl"
  sudo systemctl daemon-reload
  sudo systemctl enable gravedecay-boundary.service >/dev/null
  sudo systemctl restart gravedecay-boundary.service
  ok "multi-user loopback boundary active"
else
  # A migration rollback re-runs raise.sh with MULTI_USER=0.  Remove every
  # privileged multi-user residue before starting legacy owner services.
  sudo -n "$GRAVE_BIN" __multiuser-cleanup
  ok "single-user boundary residue removed"
fi

# ------------------------------------------------------------- 4. sudoers ----
step "Scoped passwordless sudo (see docs/SECURITY.md)"
# sudo is last-match-wins across /etc/sudoers.d in lexicographic order. SteamOS
# ships /etc/sudoers.d/wheel (%wheel ALL=(ALL) ALL — password required) which
# sorts AFTER 50-gravedecay and would cancel our NOPASSWD, breaking the headless
# dashboard's mode-flip/reboot buttons and agent freeze. Name our file to sort
# last on such hosts so the scoped NOPASSWD wins.
sudoers_stamp="$GRAVE_ROOT/config/.sudoers.stamp"   # line 1: installed path, line 2: content hash
# Which drop-in name? Prefer what the last install recorded: /etc/sudoers.d
# is 0750 on stock Arch — unreadable (even unstat-able) for the owner, so a
# plain ls silently misses the wheel file and 50-gravedecay gets cancelled by
# the very wheel rule it must outrank (found by the #85 smoke, phase 3).
# Live detection needs privileges and is reserved for runs that may rewrite:
# plain ls covers 0755 hosts (SteamOS), sudo -n ls covers first raises whose
# credential line 54 just cached (and bootstrap/blanket-NOPASSWD setups).
SUDOERS_FILE=""
if [[ -r "$sudoers_stamp" ]]; then
  SUDOERS_FILE=$(head -1 "$sudoers_stamp")
  [[ "$SUDOERS_FILE" == /etc/sudoers.d/* ]] || SUDOERS_FILE=""
fi
if [[ -z "$SUDOERS_FILE" ]]; then
  SUDOERS_FILE=/etc/sudoers.d/50-gravedecay
  if { ls /etc/sudoers.d/ 2>/dev/null; sudo -n ls /etc/sudoers.d/ 2>/dev/null; } | grep -qxE 'wheel|wheel-.*'; then
    SUDOERS_FILE=/etc/sudoers.d/zz-gravedecay
  fi
fi
sudoers_content="# gravedecay: let $RUN_USER (and gravedecay action buttons) drive the platform
$RUN_USER ALL=(root) NOPASSWD: /usr/bin/systemctl, /usr/bin/docker, $DOCKER_BIN, $GRAVE_BIN, /usr/bin/journalctl, /usr/bin/ufw, /usr/sbin/ufw, /usr/libexec/gravedecay/firewall-harden, /usr/libexec/gravedecay/firewall-status, /usr/bin/snapper, /usr/sbin/sshd -T, /usr/bin/sshd -T, /usr/sbin/sshd -t, /usr/bin/sshd -t, /usr/bin/ssh-keygen -A, /usr/bin/tee /etc/ssh/sshd_config.d/50-gravedecay.conf, /usr/bin/tee /etc/systemd/system/*, /usr/bin/tee /sys/fs/cgroup/grave-torpor/*, /usr/bin/mkdir -p /sys/fs/cgroup/grave-torpor, /usr/bin/npm update -g *"
# /etc/sudoers.d entries are 440 — unreadable to us — so the unchanged-skip
# (#89: headless upgrades must not need out-of-scope sudo) compares against a
# user-side stamp of what the last successful install wrote instead.
sudoers_hash=$(printf '%s\n%s\n' "$SUDOERS_FILE" "$sudoers_content" | sha256sum | cut -d' ' -f1)
if [[ -r "$sudoers_stamp" && "$(sed -n 2p "$sudoers_stamp")" == "$sudoers_hash" ]]; then
  skip "sudoers unchanged ($SUDOERS_FILE)"
elif ! sudo -n true 2>/dev/null && [[ ! -t 0 ]] && sudo -n systemctl --version >/dev/null 2>&1; then
  # Headless (no TTY — the self-upgrade unit) with ONLY the scoped grant
  # working and no/stale stamp: boxes raised before the stamp existed land
  # here on their first button-upgrade. The rewrite below needs sudo outside
  # the NOPASSWD scope (mktemp/visudo/install) and would die at a password
  # prompt no one can answer, while the installed grant demonstrably works
  # (the scoped systemctl probe just used it) — so defer the refresh to the
  # next interactive raise. The `sudo -n true` probe keeps this branch
  # UNREACHABLE when unscoped sudo works without a password (blanket-NOPASSWD
  # cloud images, `curl | bash` installs — stdin is a pipe there too): the
  # #85 smoke caught a fresh box skipping its very first sudoers install.
  # NOTE `sudo -l <cmd>` cannot make either call: it answers "allowed at all"
  # (yes, via a password-requiring wheel rule), not "allowed passwordless".
  skip "sudoers present but not refreshable without a terminal — run ./raise.sh interactively to update it"
else
  [[ "$SUDOERS_FILE" == /etc/sudoers.d/zz-gravedecay ]] && sudo rm -f /etc/sudoers.d/50-gravedecay
  # Validate on a temp file BEFORE installing into /etc/sudoers.d — a syntactically
  # invalid drop-in (exotic $RUN_USER, metachars in $GRAVE_BIN) makes sudo refuse to
  # run at all, and validating after install can't protect anything: the next sudo
  # in this very script would already be broken with no rollback but a recovery boot.
  # root must own the temp file: with fs.protected_regular (SteamOS/Arch
  # hardening) the kernel refuses root's O_CREAT open of ANOTHER user's file in
  # sticky /tmp, so a user-created mktemp makes the sudo tee below EACCES.
  sudoers_tmp=$(sudo mktemp)
  printf '%s\n' "$sudoers_content" | sudo tee "$sudoers_tmp" >/dev/null
  sudo chown root:root "$sudoers_tmp"; sudo chmod 440 "$sudoers_tmp"
  if sudo visudo -c -f "$sudoers_tmp" >/dev/null; then
    sudo install -m 440 -o root -g root "$sudoers_tmp" "$SUDOERS_FILE"
    printf '%s\n%s\n' "$SUDOERS_FILE" "$sudoers_hash" >"$sudoers_stamp"
    ok "sudoers valid ($SUDOERS_FILE)"
  else
    sudo rm -f "$sudoers_tmp"
    echo "refusing to install an invalid sudoers file ($SUDOERS_FILE) — aborting"; exit 1
  fi
  sudo rm -f "$sudoers_tmp"
fi

# ----------------------------------------------------------- 5. gravedecay ----
step "gravedecay"
install -m 755 "$REPO_DIR/dashboard/gravedecay.py" "$GRAVE_ROOT/scripts/gravedecay.py"
install -m 644 "$REPO_DIR/dashboard/activity_renewal.py" "$GRAVE_ROOT/scripts/activity_renewal.py"
install -m 755 "$REPO_DIR/dashboard/benchmark.py" "$GRAVE_ROOT/scripts/benchmark.py"
install -m 644 "$REPO_DIR/dashboard/operations.py" "$GRAVE_ROOT/scripts/operations.py"
install -m 644 "$REPO_DIR/dashboard/api_contract.py" "$GRAVE_ROOT/scripts/api_contract.py"
install -m 755 "$REPO_DIR/dashboard/keeper.py" "$GRAVE_ROOT/scripts/keeper.py"
install -m 755 "$REPO_DIR/libexec/workspace-env.py" "$GRAVE_ROOT/scripts/workspace-env.py"
install -m 644 "$REPO_DIR/libexec/storage-health.py" "$GRAVE_ROOT/scripts/storage-health.py"
install -m 755 "$REPO_DIR/libexec/backup-integrity.py" "$GRAVE_ROOT/scripts/backup-integrity.py"
install -m 755 "$REPO_DIR/libexec/backup-remote.py" "$GRAVE_ROOT/scripts/backup-remote.py"
install -m 755 "$REPO_DIR/libexec/agent-task.py" "$GRAVE_ROOT/scripts/agent-task.py"
install -m 755 "$REPO_DIR/libexec/agent-jobs.py" "$GRAVE_ROOT/scripts/agent-jobs.py"
install -m 644 "$REPO_DIR/libexec/providers.py" "$GRAVE_ROOT/scripts/providers.py"
install -m 755 "$REPO_DIR/libexec/diggers.py" "$GRAVE_ROOT/scripts/diggers.py"
install -m 644 "$REPO_DIR/libexec/digger-slack.py" "$GRAVE_ROOT/scripts/digger-slack.py"
install -m 755 "$REPO_DIR/libexec/t3-discord.py" "$GRAVE_ROOT/scripts/t3-discord.py"
install -m 755 "$REPO_DIR/dashboard/gateway.py" "$GRAVE_ROOT/scripts/gateway.py"
install -m 755 "$REPO_DIR/libexec/t3-connect-diagnose.py" "$GRAVE_ROOT/scripts/t3-connect-diagnose.py"
install -d -m 755 "$GRAVE_ROOT/scripts/dashboard-static"
install -m 644 "$REPO_DIR/dashboard/static/"* "$GRAVE_ROOT/scripts/dashboard-static/"
install -m 644 "$REPO_DIR/assets/gravedecay.png" "$GRAVE_ROOT/config/gravedecay.png"
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@DASH_PORT@|$DASH_PORT|g" -e "s|@ALLOWED_USERS@|$ALLOWED_USERS|g" \
    -e "s|@HOME@|$HOME_DIR|g" \
    -e "s|@TOOLPATH@|$TOOLPATH|g" -e "s|@DOCKER_HOST@|$DOCKER_HOSTV|g" \
    -e "s|@UNITS@|$UNITS|g" -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" \
    -e "s|@PYTHON@|$PYTHON_BIN|g" -e "s|@T3@|$T3_BIN|g" \
    "$REPO_DIR/systemd/gravedecay.service.tmpl" \
  | grep -v '^Environment=DOCKER_HOST=$' | install_unit gravedecay.service
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@TOOLPATH@|$TOOLPATH|g" -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-upgrade.service.tmpl" \
    | install_unit gravedecay-upgrade.service
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@TOOLPATH@|$TOOLPATH|g" -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-upgrade@.service.tmpl" \
    | install_unit gravedecay-upgrade@.service
# Failure notifier: every platform unit references it via OnFailure=, so it
# must exist on every box (it sends nothing until notify.env is configured —
# see docs/NOTIFICATIONS.md).
sed -e "s|@USER@|$RUN_USER|g" -e "s|@HOME@|$HOME_DIR|g" \
    -e "s|@TOOLPATH@|$TOOLPATH|g" -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-notify@.service.tmpl" \
    | install_unit gravedecay-notify@.service
[[ -n "$ALLOWED_USERS" ]] && ok "dashboard actions allowed for: $ALLOWED_USERS" \
  || skip "dashboard is read-only until GRAVEDECAY_ALLOWED_USERS is set (auto-fills after tailscale login on re-raise)"
sudo systemctl daemon-reload
enable_restart gravedecay
if [[ "${MULTI_USER:-0}" == 1 ]]; then
  # The owner service is intentionally unreachable from this non-root raise
  # process once the output boundary is active.  Root's maintenance probe is
  # the explicit gateway/maintenance trust boundary.
  dashboard_ready=0
  for _ in $(seq 1 10); do
    sudo -n "$GRAVE_BIN" __dashboard-health && { dashboard_ready=1; break; }
    sleep 1
  done
  if (( dashboard_ready )); then ok "gravedecay maintenance health on :$DASH_PORT"; else
    echo "gravedecay maintenance health failed; refusing multi-user raise" >&2; exit 1
  fi
else
  wait_http "http://127.0.0.1:$DASH_PORT/healthz" "gravedecay answering on :$DASH_PORT"
fi

# Multi-user front door is installed only when explicitly enabled in grave.conf.
if [[ "${MULTI_USER:-0}" == 1 ]]; then
  sed -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" -e "s|@PYTHON@|$PYTHON_BIN|g" \
      -e "s|@NET_PORT@|$NET_PORT|g" -e "s|@GATEWAY_PORT@|$GATEWAY_PORT|g" \
      "$REPO_DIR/systemd/gravedecay-gateway.service.tmpl" \
    | install_unit gravedecay-gateway.service
  for template in gravedecay-t3@ gravedecay-term@ gravedecay-dashboard@; do
    sed -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" -e "s|@PYTHON@|$PYTHON_BIN|g" \
        "$REPO_DIR/systemd/$template.service.tmpl" \
      | install_unit "$template.service"
  done
  sudo systemctl daemon-reload
  # Provision the workspace units + registry BEFORE starting the gateway. The
  # gateway reads config/workspaces.json, which `__users reapply` creates; if it
  # started first every request would fail until the file appeared.
  sudo -n "$GRAVE_BIN" __users reapply --t3-bin "$T3_BIN" --ttyd-bin "$TTYD_BIN" \
    --tool-path "$TOOLPATH" --grave-bin "$GRAVE_BIN"
  enable_restart gravedecay-gateway
  while IFS= read -r slug; do
    enable_restart "gravedecay-t3@$slug" "gravedecay-term@$slug" "gravedecay-dashboard@$slug"
  done < <(jq -r '.workspaces[] | select(.enabled) | .slug' "$GRAVE_ROOT/config/workspaces.json" 2>/dev/null)
  # Root probe: the boundary rejects non-root dials to the gateway port too.
  gateway_ready=0
  for _ in $(seq 1 5); do
    sudo -n "$GRAVE_BIN" __gateway-health && { gateway_ready=1; break; }
    sleep 1
  done
  if (( gateway_ready )); then ok "identity gateway answering"; else skip "identity gateway — not answering yet (check: grave logs)"; fi
fi

# --------------------------------------------------------- 5b. web terminal ----
step "Web terminal (ttyd → tmux agents socket)"
if command -v ttyd >/dev/null; then
  install -m 755 "$REPO_DIR/bin/webterm" "$GRAVE_ROOT/scripts/webterm"
  # Custom single-file frontend (ttyd -I): the packaged ttyd 1.7.7 drops
  # OSC 52, so mouse-copy out of tmux never reaches the clipboard — see
  # docs/TERMINAL.md. Built here (pure splice, no network) so the served
  # page always matches the repo; doctor greps for the marker.
  install -d "$GRAVE_ROOT/web/term"
  python3 - "$REPO_DIR/web/term" "$GRAVE_ROOT/web/term/index.html" <<'PY'
import os, sys
src, out = sys.argv[1], sys.argv[2]
html = open(os.path.join(src, "index.tmpl.html")).read()
for marker, fname in [("/*@XTERM_CSS@*/", "vendor/xterm-5.5.0.css"),
                      ("/*@XTERM_JS@*/",  "vendor/xterm-5.5.0.min.js"),
                      ("/*@FIT_JS@*/",    "vendor/xterm-addon-fit-0.10.0.min.js"),
                      ("/*@APP_JS@*/",    "app.js")]:
    html = html.replace(marker, open(os.path.join(src, fname)).read())
assert "/*@" not in html, "unspliced marker left in term index"
tmp = out + ".tmp"
open(tmp, "w").write(html)
os.replace(tmp, out)
PY
  ok "term frontend built → $GRAVE_ROOT/web/term/index.html"
  sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
      -e "s|@TERM_PORT@|$TERM_PORT|g" -e "s|@HOME@|$HOME_DIR|g" \
      -e "s|@TTYD@|$TTYD_BIN|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
      -e "s|@DOCKER_HOST@|$DOCKER_HOSTV|g" \
      "$REPO_DIR/systemd/gravedecay-term.service.tmpl" \
    | grep -v '^Environment=DOCKER_HOST=$' | install_unit gravedecay-term.service
  sudo systemctl daemon-reload
  if [[ "${MULTI_USER:-0}" == 1 ]]; then
    sudo systemctl disable --now gravedecay-term
    ! systemctl is-enabled --quiet gravedecay-term && ! systemctl is-active --quiet gravedecay-term \
      || { echo "legacy terminal remains enabled or active; refusing multi-user raise" >&2; exit 1; }
    skip "legacy web terminal disabled in multi-user mode"
  else
    enable_restart gravedecay-term
    wait_http "http://127.0.0.1:$TERM_PORT/" "web terminal answering on :$TERM_PORT"
  fi
else
  skip "ttyd missing — web terminal not installed"
fi

# ------------------------------------------------------------- 6. T3 Code ----
step "T3 Code"
# On a managed-toolchain host t3 is already installed under $HOME (with a
# native node-pty built against the pinned Node LTS — see docs/STEAMOS.md); the
# plain `npm install -g t3` fallback only applies to package-manager hosts.
if ! command -v t3 >/dev/null; then
  if [[ "$MANAGED_TOOLCHAIN" == 1 ]]; then
    skip "t3 not found under \$HOME — install it per docs/STEAMOS.md and rerun"; exit 1
  fi
  # npm 11+ blocks dependency lifecycle scripts unless explicitly allowed.
  # T3 needs node-pty's install script to provide its native pty.node module;
  # without it the service enters a restart loop immediately after install.
  sudo npm install -g --allow-scripts=msgpackr-extract,node-pty t3
fi
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@T3_PORT@|$T3_PORT|g" -e "s|@HOME@|$HOME_DIR|g" \
    -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" -e "s|@T3@|$T3_BIN|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
    "$REPO_DIR/systemd/t3code.service.tmpl" | install_unit t3code.service
sudo systemctl daemon-reload
if [[ "${MULTI_USER:-0}" == 1 ]]; then
  sudo systemctl disable --now t3code
  ! systemctl is-enabled --quiet t3code && ! systemctl is-active --quiet t3code \
    || { echo "legacy T3 remains enabled or active; refusing multi-user raise" >&2; exit 1; }
  skip "legacy T3 Code disabled in multi-user mode"
else
  enable_restart t3code
  wait_http "http://127.0.0.1:$T3_PORT/" "t3code answering on :$T3_PORT"
fi

# ---------------------------------------------- 6b. self-heal (immutable) ----
# On an image-based rootfs, a boot-time unit checks that /etc survived the last
# OS update and that the dev stacks came back — see bin/gravedecay-selfheal.
if [[ "$IMMUTABLE" == 1 ]]; then
  step "Self-heal boot unit (post-update drift check)"
  install -m 755 "$REPO_DIR/bin/gravedecay-selfheal" "$GRAVE_ROOT/scripts/gravedecay-selfheal"
  sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
      -e "s|@HOME@|$HOME_DIR|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
      -e "s|@DOCKER_HOST@|$DOCKER_HOSTV|g" \
      "$REPO_DIR/systemd/gravedecay-selfheal.service.tmpl" \
    | grep -v '^Environment=DOCKER_HOST=$' | install_unit gravedecay-selfheal.service
  sudo systemctl daemon-reload
  sudo systemctl enable gravedecay-selfheal >/dev/null 2>&1 || true
  ok "self-heal enabled (runs each boot)"
fi

# Optional game-mode watcher capability. Install it everywhere, idle behind its
# flag, so a generic dev box can opt into gaming controls later without changing
# profile. The separate policy step below defaults it on only for fresh stock
# SteamOS and preserves every explicit choice; capability never implies policy.
step "Optional game-mode watcher"
install -m 755 "$REPO_DIR/bin/gravedecay-gamewatch" "$GRAVE_ROOT/scripts/gravedecay-gamewatch"
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@HOME@|$HOME_DIR|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
    "$REPO_DIR/systemd/gravedecay-gamewatch.service.tmpl" | install_unit gravedecay-gamewatch.service
sudo systemctl daemon-reload
enable_restart gravedecay-gamewatch >/dev/null 2>&1 || true
ok "optional game-mode watcher installed (toggle with: grave gamewatch on|off)"

# Tailnet keepalive watcher (idle unless `grave keepalive on`). Warms DERP relay
# paths to online peers so a remote device that can't hold a direct Tailscale
# connection doesn't drop its T3/dashboard websocket when idle. Installed on
# every box — remote access is the whole point of the appliance, and relay-only
# clients are common away from home.
step "Tailnet keepalive watcher"
install -m 755 "$REPO_DIR/bin/gravedecay-keepalive" "$GRAVE_ROOT/scripts/gravedecay-keepalive"
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@HOME@|$HOME_DIR|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
    "$REPO_DIR/systemd/gravedecay-keepalive.service.tmpl" | install_unit gravedecay-keepalive.service
sudo systemctl daemon-reload
enable_restart gravedecay-keepalive >/dev/null 2>&1 || true
ok "tailnet keepalive installed (turn on with: grave keepalive on)"

# Network flow monitor (gravenet): realtime per-interface throughput, DHCP
# clients, upstream health — one SSE daemon + one self-contained page at /net.
# Roles are auto-detected; boxes with exotic wiring label interfaces via a
# GRAVENET_ROLES drop-in (see systemd/gravedecay-net.service.tmpl).
step "Network flow monitor"
install -m 755 "$REPO_DIR/dashboard/gravenet.py" "$GRAVE_ROOT/scripts/gravenet.py"
install -d "$GRAVE_ROOT/web/net"
install -m 644 "$REPO_DIR/web/net/index.html" "$GRAVE_ROOT/web/net/index.html"
sed -e "s|@PYTHON@|$PYTHON_BIN|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@NET_PORT@|$NET_PORT|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
    "$REPO_DIR/systemd/gravedecay-net.service.tmpl" | install_unit gravedecay-net.service
sudo systemctl daemon-reload
enable_restart gravedecay-net
if [[ "${MULTI_USER:-0}" == 1 ]]; then
  net_ready=0
  for _ in {1..40}; do
    sudo -n "$GRAVE_BIN" __net-health && { net_ready=1; break; }
    sleep 1
  done
  (( net_ready )) || { echo "gravenet root health probe failed" >&2; exit 1; }
else
  wait_http "http://127.0.0.1:$NET_PORT/healthz" "gravenet answering on :$NET_PORT"
fi

step "Storage monitor"
sed -e "s|@USER@|$RUN_USER|g" -e "s|@HOME@|$HOME_DIR|g" \
    -e "s|@TOOLPATH@|$TOOLPATH|g" -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-storage.service.tmpl" | install_unit gravedecay-storage.service
install_unit gravedecay-storage.timer <"$REPO_DIR/systemd/gravedecay-storage.timer.tmpl"
sudo systemctl daemon-reload
enable_restart gravedecay-storage.timer

# Nightly verified backup (#112). Installed and enabled on every box: an
# always-on appliance holding the repos must not depend on a human remembering
# `grave backup`. The service pages via gravedecay-notify@ on failure and
# doctor enforces marker freshness — see docs/RECOVERY.md.
step "Nightly backup timer"
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@HOME@|$HOME_DIR|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
    -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" -e "s|@DOCKER_HOST@|$DOCKER_HOSTV|g" \
    "$REPO_DIR/systemd/gravedecay-backup.service.tmpl" \
  | grep -v '^Environment=DOCKER_HOST=$' | install_unit gravedecay-backup.service
install_unit gravedecay-backup.timer <"$REPO_DIR/systemd/gravedecay-backup.timer.tmpl"
sudo systemctl daemon-reload
enable_restart gravedecay-backup.timer >/dev/null 2>&1 || true
ok "nightly verified backup scheduled (~05:00; run one any time: grave backup)"

# Morning digest (#106): one ~08:00 page summarizing the graveyard shift —
# agent sessions, spend, doctor verdict, backup freshness. Installed on every
# box; `grave digest` gates delivery on notify config + the digest event class,
# so an unconfigured box stays silent.
step "Morning digest timer"
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@HOME@|$HOME_DIR|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
    -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-digest.service.tmpl" \
  | install_unit gravedecay-digest.service
install_unit gravedecay-digest.timer <"$REPO_DIR/systemd/gravedecay-digest.timer.tmpl"
sudo systemctl daemon-reload
enable_restart gravedecay-digest.timer >/dev/null 2>&1 || true
ok "morning digest scheduled (~08:00; preview any time: grave digest --print)"

# Persistent owner schedules; jobs never start developer services themselves.
step "Scheduled agent runner"
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@HOME@|$HOME_DIR|g" -e "s|@TOOLPATH@|$TOOLPATH|g" \
    -e "s|@GRAVE_BIN@|$GRAVE_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-agents.service.tmpl" \
  | install_unit gravedecay-agents.service
sudo systemctl daemon-reload
if [[ "${MULTI_USER:-0}" == 0 ]]; then
  enable_restart gravedecay-agents.service >/dev/null 2>&1 || true
else
  sudo systemctl disable --now gravedecay-agents.service >/dev/null 2>&1 || true
fi

# Digger units (docs/DIGGERS.md): `grave digger new|enable` enables one per
# digger; a re-raise only restarts the running ones onto the new scripts.
# Dedicated diggers run as grave-digger-<name>; owner-account tiers as the owner.
step "Digger units"
# A dedicated digger cannot reach the owner's HOME, so not a Homebrew python there.
DIGGER_PYTHON="$PYTHON_BIN"
[[ "$DIGGER_PYTHON" != "$HOME_DIR"/* ]] || DIGGER_PYTHON=/usr/bin/python3
sed -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" -e "s|@PYTHON@|$DIGGER_PYTHON|g" \
    "$REPO_DIR/systemd/gravedecay-digger@.service.tmpl" \
  | install_unit gravedecay-digger@.service
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" \
    -e "s|@HOME@|$HOME_DIR|g" -e "s|@TOOLPATH@|$TOOLPATH|g" -e "s|@PYTHON@|$PYTHON_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-digger-owner@.service.tmpl" \
  | install_unit gravedecay-digger-owner@.service
sudo systemctl daemon-reload
while read -r unit _; do
  [[ "$unit" == gravedecay-digger*@*.service ]] && sudo systemctl try-restart "$unit"
done < <(systemctl list-units --no-legend --plain --state=active 'gravedecay-digger*@*.service' 2>/dev/null || true)
ok "digger unit templates installed (running diggers restarted)"

# Discord remote for T3 Code (docs/DISCORD.md). Always running, idle and
# disconnected until `grave discord mode auto|ask`. It drives the legacy
# single-owner T3, so multi-user mode keeps it off.
step "Discord remote"
sed -e "s|@USER@|$RUN_USER|g" -e "s|@GRAVE_ROOT@|$GRAVE_ROOT|g" -e "s|@T3@|$T3_BIN|g" \
    -e "s|@HOME@|$HOME_DIR|g" -e "s|@TOOLPATH@|$TOOLPATH|g" -e "s|@PYTHON@|$PYTHON_BIN|g" \
    "$REPO_DIR/systemd/gravedecay-discord.service.tmpl" | install_unit gravedecay-discord.service
sudo systemctl daemon-reload
if [[ "${MULTI_USER:-0}" == 0 ]]; then
  enable_restart gravedecay-discord >/dev/null 2>&1 || true
  ok "Discord remote installed (off until: grave discord setup, token, mode auto)"
else
  sudo systemctl disable --now gravedecay-discord >/dev/null 2>&1 || true
  skip "Discord remote disabled in multi-user mode"
fi

# -------------------------------------------------------------- 7. docker ----
step "Docker stacks"
if [[ "$DOCKER_ROOTLESS" == 1 ]]; then
  # rootless: per-user daemon (no sudo), enabled via the user manager + linger
  systemctl --user enable --now docker >/dev/null 2>&1 || true
  DC=(docker)
else
  sudo systemctl enable --now docker
  DC=(sudo docker)
fi
"${DC[@]}" network inspect devnet >/dev/null 2>&1 || "${DC[@]}" network create devnet >/dev/null
for stack in core browsers; do
  if [[ ! -d "$GRAVE_ROOT/docker/$stack" ]]; then
    cp -r "$REPO_DIR/docker/$stack" "$GRAVE_ROOT/docker/$stack"
    ok "stack $stack installed"
  else
    skip "stack $stack exists — not overwritten"
  fi
done
if [[ ! -f "$GRAVE_ROOT/docker/core/.env" ]]; then
  (umask 077; printf 'POSTGRES_PASSWORD=%s\n' "$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32)" \
    > "$GRAVE_ROOT/docker/core/.env")
  chmod 600 "$GRAVE_ROOT/docker/core/.env"
  ok "generated core/.env with random postgres password"
fi
"${DC[@]}" compose --project-directory "$GRAVE_ROOT/docker/core" up -d --wait && ok "core stack up"
"${DC[@]}" compose --project-directory "$GRAVE_ROOT/docker/browsers" up -d && ok "browsers stack up"

# ------------------------------------------------------------ 8. firewall ----
step "Firewall (default-deny, SSH allowed BEFORE enabling)"
if command -v ufw >/dev/null; then
  # `ufw allow ssh` is 22/tcp only: an sshd on another port would be cut off
  # before Tailscale is up. Allow the port(s) sshd really uses (`sshd -T` is in
  # the NOPASSWD set; sshd may live in /usr/sbin, off a non-root PATH).
  ssh_ports=$(sudo "$(command -v sshd || echo /usr/sbin/sshd)" -T 2>/dev/null | awk '$1 == "port" { print $2 }') || true
  for p in ${ssh_ports:-22}; do sudo ufw allow "$p/tcp" >/dev/null; done
  sudo ufw allow in on tailscale0 >/dev/null 2>&1 || true
  sudo ufw default deny incoming >/dev/null
  sudo ufw default allow outgoing >/dev/null
  sudo ufw --force enable >/dev/null
  ok "ufw active (deny in, allow ssh + tailscale0)"
elif command -v firewall-cmd >/dev/null; then
  # A gaming box (steam-machine profile) needs LAN reachable for Steam Remote
  # Play / local multiplayer / discovery, so we do NOT impose a host-wide
  # default-deny there. The steam-machine profile sets CHECK_FIREWALL=0 so
  # doctor reflects this. The aws profile hardens with firewalld through
  # /usr/libexec/gravedecay/firewall-harden — a fixed-logic, no-argument
  # wrapper (raw firewall-cmd is never in the NOPASSWD set: it can rewrite
  # ANY rule). The wrapper derives the ssh port from `sshd -T` and verifies
  # the rule BEFORE --reload, so a failure leaves ssh reachable instead of
  # locking out a console-less box. Every other profile is left alone: the
  # hardening is scoped to aws, where a public IP makes default-deny
  # load-bearing, rather than silently changing the boundary of existing
  # installs on re-raise.
  if [[ "$PROFILE" == steam-machine ]]; then
    skip "firewalld present — leaving LAN open for Steam; boundary is 127.0.0.1 + tailnet (see profiles/steam-machine.sh)"
  elif [[ "$PROFILE" == aws ]]; then
    if sudo /usr/libexec/gravedecay/firewall-harden; then
      ok "firewalld hardened"
    else
      skip "firewalld hardening skipped (ssh-port rule unverified) — fix and rerun"
    fi
  else
    skip "firewalld present — leaving existing config; boundary is 127.0.0.1 + tailnet (harden with --profile aws or configure firewalld manually)"
  fi
else
  skip "no firewall tool found — services still bind 127.0.0.1 + tailnet only"
fi

# UFW/firewalld reloads can replace nftables rulesets.  Reapply atomically
# after the host firewall step while every multi-user backend remains guarded.
if [[ "${MULTI_USER:-0}" == 1 ]]; then
  sudo systemctl restart gravedecay-boundary.service
  ok "multi-user loopback boundary reapplied after firewall"
fi

# --------------------------------------------------------------- 8. SSH ----
step "SSH (key-only)"
SSHD_BIN=$(command -v sshd)
ssh_dropin=/etc/ssh/sshd_config.d/50-gravedecay.conf
ssh_tmp=$(mktemp)
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\n' >"$ssh_tmp"
if same_file "$ssh_tmp" "$ssh_dropin"; then
  skip "sshd key-only policy unchanged"
else
  [[ -d /etc/ssh/sshd_config.d ]] || sudo mkdir -p /etc/ssh/sshd_config.d
  sudo tee "$ssh_dropin" <"$ssh_tmp" >/dev/null
  ok "sshd password authentication disabled"
fi
rm -f "$ssh_tmp"
if ! compgen -G '/etc/ssh/ssh_host_*_key' >/dev/null; then
  sudo ssh-keygen -A
  ok "sshd host keys generated"
fi
sudo "$SSHD_BIN" -t
enable_restart "$SSHD_UNIT"
ok "$SSHD_UNIT enabled and running"

# ----------------------------------------------------------- 9. tailscale ----
step "Tailscale"
# On a managed-toolchain host tailscaled is the Homebrew binary with no unit —
# install a system service for it. State in /var/lib/tailscale survives OS
# updates, so the box stays on the tailnet across SteamOS updates.
if [[ "$MANAGED_TOOLCHAIN" == 1 ]] && command -v tailscaled >/dev/null && ! systemctl cat tailscaled.service >/dev/null 2>&1; then
  TSD="$(command -v tailscaled)"; TSCLI="$(command -v tailscale)"
  sudo tee /etc/systemd/system/tailscaled.service >/dev/null <<EOF
[Unit]
Description=Tailscale node agent
Documentation=https://tailscale.com/kb/
After=network-pre.target
Wants=network-pre.target
[Service]
# notify (not the default simple) so systemd waits for tailscaled to signal
# readiness before running ExecStartPost. The gravedecay-localapi drop-in
# chgrp/chmods /run/tailscale/tailscaled.sock in ExecStartPost; under simple
# that fires the instant the process forks, before the socket exists, failing
# the unit into a Restart=on-failure loop. This matches upstream's unit.
Type=notify
ExecStart=$TSD --state=/var/lib/tailscale/tailscaled.state --socket=/run/tailscale/tailscaled.sock --port=41641
ExecStopPost=$TSCLI --socket=/run/tailscale/tailscaled.sock down
RuntimeDirectory=tailscale
StateDirectory=tailscale
Restart=on-failure
[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now tailscaled
  ok "installed tailscaled system unit (Homebrew binary, state in /var/lib/tailscale)"
fi
if ! command -v tailscale >/dev/null; then
  skip "tailscale not installed — install it, run 'sudo tailscale up --ssh', rerun raise.sh"
else
  # Distro packages ship the upstream unit but generally leave it disabled.
  # `tailscale up` cannot reach LocalAPI until the daemon has been started.
  sudo systemctl enable --now tailscaled
fi
if command -v tailscale >/dev/null && ! tailscale status --peers=false >/dev/null 2>&1; then
  skip "tailscale not logged in — run 'sudo tailscale up --ssh', rerun raise.sh"
elif command -v tailscale >/dev/null; then
  # Ensure the appliance owner can manage serve/funnel without root on every
  # raise. `tailscale serve status` can succeed without operator rights (it
  # just reports no config), so the old "status works ⇒ operator set" probe
  # skipped the set on fresh logins and serve config later failed with
  # "Access denied" on distros where the package does not pre-set operator.
  # Probe the actual prefs (OperatorUser, best-effort — stderr dropped) and
  # only then touch state, with sudo -n: the headless re-raise (#89) has no
  # password for out-of-scope sudo and must never block on a prompt.
  if [[ "$(tailscale debug prefs 2>/dev/null | jq -r '.OperatorUser // empty')" != "$RUN_USER" ]]; then
    sudo -n tailscale set --operator="$RUN_USER" >/dev/null 2>&1 \
      || skip "tailscale operator not set — run: sudo tailscale set --operator=$RUN_USER"
  fi
  # The gateway's random Serve backend path is a local trust capability.
  # Hide Serve configuration from workspace users by restricting LocalAPI to
  # root and the appliance owner's existing primary group, including restarts.
  RUN_GROUP=$(id -gn "$RUN_USER")
  [[ -d /etc/systemd/system/tailscaled.service.d ]] || sudo mkdir -p /etc/systemd/system/tailscaled.service.d
  install_unit tailscaled.service.d/gravedecay-localapi.conf <<EOF
[Service]
ExecStartPost=+/usr/bin/chgrp $RUN_GROUP /run/tailscale/tailscaled.sock
ExecStartPost=+/usr/bin/chmod 0660 /run/tailscale/tailscaled.sock
EOF
  if [[ "$(stat -c '%G %a' /run/tailscale/tailscaled.sock 2>/dev/null)" != "$RUN_GROUP 660" ]]; then
    sudo chgrp "$RUN_GROUP" /run/tailscale/tailscaled.sock
    sudo chmod 0660 /run/tailscale/tailscaled.sock
  fi
  sudo systemctl daemon-reload
  if [[ "${MULTI_USER:-0}" == 1 ]]; then
    # Serve config is persistent and per-path. A box migrated single-user→multi-user
    # still has /grave, /term and /net direct mounts from the earlier
    # raise; remove them so the identity gateway (root mount below) is the ONLY
    # origin — otherwise workspace users reach owner-level backends unproxied. Only
    # touches :443 paths, so `grave preview` tunnels on their own ports survive.
    if sudo -n "$GRAVE_BIN" __multiuser-serve; then
      ok "identity gateway → HTTPS origin on tailnet"
    else
      echo "multi-user Serve configuration failed; refusing an unverified front door" >&2
      exit 1
    fi
  else
  # one origin: T3 at the root, gravedecay mounted at /grave — gravedecay is the
  # entry point (install the PWA from /grave/), apps hop stays same-origin
  tailscale serve --bg --https=443 "http://127.0.0.1:$T3_PORT" >/dev/null && ok "T3 → https / on tailnet"
  tailscale serve --bg --https=443 --set-path=/grave "http://127.0.0.1:$DASH_PORT" >/dev/null && ok "gravedecay → https /grave on tailnet"
  command -v ttyd >/dev/null && tailscale serve --bg --https=443 --set-path=/term "http://127.0.0.1:$TERM_PORT" >/dev/null && ok "web terminal → https /term on tailnet"
  tailscale serve --bg --https=443 --set-path=/net "http://127.0.0.1:$NET_PORT" >/dev/null && ok "gravenet → https /net on tailnet"
  fi
fi

# ------------------------------------------------------------ 10. profile ----
if [[ -n "$PROFILE" ]]; then
  step "Host profile: $PROFILE"
  # shellcheck disable=SC1090
  source "$REPO_DIR/profiles/$PROFILE.sh"
  profile_apply
  ok "profile applied"
fi

# -------------------------------------------------- 10b. gamewatch policy ----
# The flag is the watcher's hot-reloaded runtime input; the preference file is
# the durable tri-state needed to preserve an explicit off across re-raises.
# Migrate old installs without undoing their last choice, and default on only
# for a genuinely fresh stock-SteamOS raise.
gamewatch_pref="$GRAVE_ROOT/config/gamewatch.preference"
gamewatch_flag="$GRAVE_ROOT/config/gamewatch.on"
if [[ ! -r "$gamewatch_pref" ]]; then
  if [[ -e "$gamewatch_flag" ]]; then
    gamewatch_default=on                 # migrate the old enabled flag
  elif [[ "$GRAVE_CONFIG_EXISTED" == 1 ]]; then
    gamewatch_default=off                # preserve an old explicit opt-out
  elif [[ "$STEAMOS" == 1 ]]; then
    gamewatch_default=on                 # first raise on stock SteamOS
  else
    gamewatch_default=off                # dev-only and other OSes
  fi
  printf '%s\n' "$gamewatch_default" >"$gamewatch_pref"
  ok "gamewatch default: $gamewatch_default$([[ "$gamewatch_default" == on ]] && echo ' (stock SteamOS)' || true)"
fi
gamewatch_preference="$(tr -d '[:space:]' <"$gamewatch_pref")"
case "$gamewatch_preference" in
  on)  : >"$gamewatch_flag" ;;
  off) rm -f "$gamewatch_flag" ;;
  *)   rm -f "$gamewatch_flag"
       skip "invalid gamewatch.preference '$gamewatch_preference' — expected on or off; auto-throttle left off" ;;
esac

# ------------------------------------------------------------- 11. doctor ----
step "Doctor"
grave doctor || skip "doctor has failures — fix and rerun 'grave doctor'"

printf '\n%b🪦 The box is raised.%b Next: pair a device (t3 auth pairing), add secrets (docs/SECRETS.md).\n' "$BLD" "$RST"
printf 'Appliance account: %s. For GitHub and agent logins: sudo -iu %s\n' "$RUN_USER" "$RUN_USER"
