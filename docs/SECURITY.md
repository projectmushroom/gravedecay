# Security model

## Read-only dashboard telemetry

Unlisted and headerless viewers receive a closed public state schema before
any owner state branch runs. Only host, generic platform, current mode/time,
the requester's identity, and numeric vitals are public. Settings, configured
app URLs, inventory, sessions, and integration details are not collected for
these requests. This applies to the JSON state API and initial page state on
Linux developer/gaming, portable workspaces, and macOS. The dashboard shows a
read-only status panel; hidden controls are not used as an authorization gate.
See [the public state contract](API.md#denied-viewer-dashboard-state).

## Terminal browser access

All shipped web terminal launchers require ttyd Origin validation, including
Linux owner/workspace services, portable deployment, and optional macOS agents.
Missing and mismatched Origins are refused; native clients must send a matching
Origin. The Apple transport does so explicitly. This supplements the tailnet
and workspace boundaries. See [terminal policy and rollout](TERMINAL.md#websocket-origin-policy).

## Browser framing and automation

Every dashboard response includes `Content-Security-Policy: frame-ancestors 'none'`
and `X-Frame-Options: DENY`, including errors, redirects, downloads, and streamed
actions. Other pages cannot embed the dashboard to disguise its controls. The
policy does not restrict which app tiles the dashboard itself embeds, and
top-level browser/PWA use keeps working. Request-level CSRF and identity checks
remain separate requirements. Linux `grave doctor` checks the running response
policy through the privileged probe in multi-user mode.

The browser automation image and its `playwright run-server` package are pinned
to the same version as the repository's Playwright test client. The contract
suite rejects version drift and versions before the fix for
[CVE-2025-59288](https://github.com/advisories/GHSA-7mvr-c777-76hp).
[Playwright requires matching client/server versions](https://playwright.dev/docs/docker#remote-connection).
Appliance CI connects to the actual compose service and launches Chromium;
doctor detects a container whose image differs from the installed compose
configuration. The existing host listener stays on `127.0.0.1:3050`.

Existing appliances keep their installed compose files when `raise.sh` reruns.
To apply this browser update, compare `$GRAVE_ROOT/docker/browsers/compose.yaml`
with `docker/browsers/compose.yaml` in the updated checkout, then carry over both
the image tag and matching `playwright@` version while preserving local settings.
Run `grave docker up browsers` to recreate the service, then `grave doctor`.
The image check compares the container with the installed configuration; it
does not detect an installed configuration that still pins an older release.

## Trusted management clients

The opt-in v1 management API permits direct browser requests only from explicitly
trusted exact HTTPS tailnet origins, while independently enforcing the existing
Tailscale owner identity. Native clients still need owner authorization.
A trusted dashboard can perform owner management operations; trust only hosts
you control. Trust is local to each destination and stored in its secret store.
The local trust endpoint retains the existing CSRF gate and has no v1 alias.

Versioned requests require an explicit client header, including reads; mutation
streams use POST. Preflights allow only supported methods and required headers.
Neither legacy APIs nor the public summary acquire CORS access. Multi-user and
portable management clients are refused until workspace delegation is designed.
No central proxy forwards viewer identities, and no shared browser credential
is introduced. See [API setup and contract](API.md#direct-management-api-v1).

## Threat model

A personal box on a home LAN, reachable only over a personal tailnet. The
goal: LAN compromise or a stray port-forward exposes nothing; a lost laptop
or phone can be evicted from the tailnet centrally.

When opt-in multi-user mode is enabled, the identity, role, request-flow, and
failure contract is defined in [MULTIUSER.md](MULTIUSER.md). Each collaborator
runs as a distinct unprivileged Unix user. This protects ordinary credentials,
worktrees, and sessions from other collaborators, but v1 remains for trusted
people—not mutually hostile or public tenants.

## Rules

1. **Nothing listens beyond loopback.** Every service binds `127.0.0.1`.
   Docker containers publish to `127.0.0.1:` only — `grave doctor` fails if
   any container publishes on `0.0.0.0`.
2. **Tailscale is the front door.** `tailscale serve` terminates HTTPS on the
   tailnet and proxies to loopback. Identity comes from the tailnet — serve
   injects `Tailscale-User-Login`, which gravedecay checks before allowing
   action buttons (`GRAVEDECAY_ALLOWED_USERS`).
   In multi-user mode, the LocalAPI socket is mode 660 for root and the
   appliance owner's primary group. Workspace users must not read Serve
   configuration, because its random backend path is the gateway's local
   anti-spoofing capability. `grave doctor` enforces the socket mode.
   A separate root-owned nftables `inet gravedecay` output chain rejects every
   non-root socket owner dialing TCP ports 4710–4714 or 4810–5109 (the gateway
   capability URL in the root `tailscale serve` argv is therefore unusable),
   and everyone but root and the owner dialing 5432, 6379 or 3050. This is
   required in multi-user mode: it protects T3 and ttyd, which cannot validate
   an HTTP header themselves, and is atomically reapplied by a required
   systemd boundary unit. Dashboard backends also require a random gateway
   capability header (except `/healthz`).
3. **SSH**: key-only (`PasswordAuthentication no` — doctor-enforced),
   plus Tailscale SSH as a fallback door. Note: Tailscale SSH intercepts
   port 22 *over the tailnet*; plain sshd remains reachable via LAN IPs only.
4. **Firewall default-deny incoming**; allow ssh + the `tailscale0`
   interface. `raise.sh` allows SSH *before* enabling so you're not locked out.
5. **Secrets** live in `$GRAVE_ROOT/config/secrets/*.env`, mode 600,
   git-ignored, delivered via systemd `EnvironmentFile=` — never in unit
   files, shell configs, or agent JSON configs (use `${VAR}` expansion).
   The optional `t3-activity.env` contains only a short-lived
   `orchestration:read` bearer plus a local-loopback or tailnet-HTTPS source;
   it must never receive operate, terminal, admin, relay, or provider scope.
   Grave polls only T3's shell projection, does not read T3 SQLite or request
   transcripts/details, and keeps it behind the owner/workspace dashboard and
   owner-client identity boundary. Doctor probes it only when all four
   activity settings exist. [Automatic renewal](CLIENTS.md) is restricted
   to the local single-owner Linux dashboard and the appliance T3 base
   directory. The background worker requires explicit opt-in in the private
   file, checks the returned scope and tests the replacement on loopback.
   Requests from clients cannot trigger issuance. Only a confirmed expiry
   permits replacement of an unauthorized session. Disable renewal before
   revoking access and revoke any overlapping sessions as well.
6. **macOS companion updates** run as the logged-in user through a fixed
   LaunchAgent/helper path. Validated semantic tags/channels, a fixed trusted
   origin, argv execution, root-confined staging, and rollback prevent an
   update request from becoming an arbitrary command. It has no privileged
   operation and does not alter the Tailscale connection or host services.
7. **Native macOS hosting is opt-in and loopback-only.** The app starts its
   bundled dashboard/network process on `127.0.0.1:4712` and `:4714`, using
   the same Mac endpoint allowlists and owner checks as the classic companion.
   Private data/settings require the captured exact Tailscale Self LoginName
   or the private maintenance token; changing Tailscale accounts does not
   silently change the stored owner. The app refuses classic LaunchAgents
   and port collisions. It never changes Serve automatically. Runtime and
   web assets are bundled, with checksum-pinned Python downloads at build
   time; starting the host requires no runtime download. App-private data is
   separate from classic companion data. Stdin lifetime ownership stops the
   child when its app exits; no LaunchAgent is installed.
8. **Native Mac app updates** require an explicit action in the app or an
   owner-authenticated, same-origin dashboard request. Sparkle 2 verifies the
   signed feed and Ed25519 archive signature before extraction. Only releases
   offered by the app can cross the private update mailbox; requests cannot
   provide URLs or commands. The release private key stays in the maintainer's
   Keychain and the `SPARKLE_PRIVATE_KEY` release secret. Current distribution
   remains ad-hoc signed: library validation is disabled to load Sparkle's
   framework without a Developer ID Team ID. This is separate from Sparkle
   update signing and does not provide Apple notarization. The integration
   test proves corrupt archives are rejected before an app can be replaced.

## T3 Connect (the one sanctioned exception to tailnet-only)

T3 Code's official apps (iOS/Android/desktop) can reach the box through
upstream's managed relay instead of the tailnet. This is **off by default**
and opt-in per box via `grave t3 connect <mode>`:

- **`publish`** keeps the tailnet as the only transport and only pushes agent
  *activity* (notifications, Live Activities) to your signed-in apps — no
  tunnel, no inbound path. This is the recommended mode.
- **`full`** lets the appliance's T3 server run a managed outbound tunnel
  (`cloudflared` → `relay.t3.codes`), making it reachable from the official
  apps without Tailscale. Understand the trade before enabling: your agent
  sessions, terminals, and diffs transit T3's relay infrastructure, access is
  gated by their Clerk account auth (scoped capability tokens), and upstream
  does not document end-to-end encryption across the relay — assume the relay
  operator is in the traffic path. Nothing new *listens* (the tunnel is
  outbound-only) and the firewall posture is unchanged, but the trust boundary
  now includes a third party.

The declared mode lives in `config/t3-connect.mode` and **doctor enforces
it**: link state must match the declaration, `publish` must not have a tunnel
process, `off` must have neither. Doctor also warns about Connect identities
outside the appliance instance — a bare `t3` run or the desktop app links the
default `~/.t3` profile, which is a second relay identity this contract does
not cover. All `grave` tooling pins `--base-dir` to the appliance instance
for exactly that reason.

### Freeing a managed-tunnel slot

A saved login is separate from a working environment link. Start with:

```sh
grave t3 connect status
grave t3 connect diagnose
```

Connect commands run as the `t3code.service` Unix user, including when invoked
as root. This keeps login files readable by the service. Doctor also checks
that the service user can read and update the private mode-600 Connect files.
If an earlier root invocation created inaccessible files, correct ownership
of the affected files under the appliance's `userdata/secrets` directory to
the service user, retaining mode 600. Do not recursively change ownership of
other profiles or collaborator credentials.

`diagnose` is read-only: it shows the latest recorded link attempt and calls
`GET https://relay.t3.codes/v1/environments` with the appliance's existing
credential. Tokens stay in memory, never in command arguments or output.
The result identifies each environment by label, id, and transport. Manual
endpoints do not consume Cloudflare tunnel slots. The list does not expose the
account's maximum, so counting entries alone cannot confirm quota exhaustion.
Older T3 versions (including 0.0.38) log HTTP 403 but discard the response body;
diagnostics report that limitation instead of declaring every 403 a quota error.
When preserved in the trace, `environment_link_limit_exceeded` identifies the
quota failure explicitly.

In the official app, open the account menu's **T3 Connect** page, or mobile
**Settings → T3 Connect**, and **Deregister** an unused environment. This revokes
that machine's cloud access and frees its host slot. Then run:

```sh
sudo systemctl restart t3code
grave t3 connect status
grave doctor
```

For administration by API, the removal endpoint is
`DELETE /v1/client/environment-links/:environmentId`. Obtain the id from the
list above and choose it explicitly; never remove an arbitrary environment to
make a health check green. If DELETE returns an upstream error, list again
before retrying: removal can have succeeded despite an HTTP 500. The new host
must actually link and start its tunnel before recovery is complete.

`publish` mode consumes no managed tunnel slot, but changing to it requires
Tailscale for transport; it is not a repair for someone expecting full Connect.

See [upstream remote-access documentation](https://github.com/pingdotgg/t3code/blob/main/docs/user/remote-access.md).

## Discord remote

Off by default ([DISCORD.md](DISCORD.md)). When on, it is a second way in from
outside the tailnet, and a wider one than T3 Connect's `publish`: a Discord
message from an allowlisted sender starts an ordinary T3 thread as the owner.
There is no tool policy and no separate identity, the two controls the Slack
intake for diggers relies on. So:

- An allowlisted Discord account is equal to the owner's Unix account. Its
  takeover, or control of an allowlisted bot, is enough; evicting a lost
  device from the tailnet does not close it. `grave discord mode off` does.
- Discord sees and stores every prompt and reply. Later turns in a relayed
  thread continue to reach that channel without a time limit, including
  turns started in T3. Use a fresh T3 thread for private work. The bot saves
  unsent reply text in `config/discord/state.json` (0600) until delivery.
- The bot token sits in `config/secrets/discord-token` (0600). Any agent that
  runs as the owner can read it. It cannot command the bot (requests are
  matched on the sender's ID, which Discord sets), but it can read the bot's
  channels and post as it. Rotate it on suspicion.
- The owner dashboard can change per-channel approval and model settings.
  Discord model commands require an allowlisted human in a listed channel.
  The owner may change defaults or a conversation. In automatic mode the
  starter may also change their own conversation. No model command starts
  a turn or approves a pending request.
- Only listed users in listed channels that mention the bot start turns. `ask`
  mode takes the owner's button click, never text. Refusals to bots are a
  reaction only. Turn caps bound a loop between bots.
- Nothing listens; the firewall posture is unchanged. Single-owner mode only.
- On a Mac hosted by the app it drives the T3 desktop app as your Mac user:
  the whole HOME and every signed-in identity are in reach, which the Mac
  default otherwise avoids. It stays off until you set it up.

Doctor enforces the declared mode in both directions: `off` with a live
connection fails, and so does `auto` or `ask` without one. The prompt lines
about secrets and merging are instructions, not guardrails.

## The sudoers file

Fresh installs offer a dedicated `grave` owner, a custom account, or the current
user. This is a trusted appliance administrator, not an isolation boundary.
A dedicated account selected from another administrator gets the validated
password-required rule `/etc/sudoers.d/40-gravedecay-owner` for initial setup
and manual maintenance. Its GitHub/provider credentials stay in its own home;
administrator credentials are never copied. The installer enters the owner's
login context before provisioning. Existing owner changes require a separate
migration. See [INSTALL.md](INSTALL.md).

`raise.sh` installs `/etc/sudoers.d/50-gravedecay`: NOPASSWD for your user on
`systemctl`, `docker`, `grave`, `journalctl`, `ufw`, `snapper`, `sshd -T`, and
the fixed-logic firewall wrappers `/usr/libexec/gravedecay/firewall-harden`
(no-argument default-deny setup) and `firewall-status` (read-only queries for
`grave doctor`) — raw `firewall-cmd` is deliberately never granted, since it
can rewrite any firewall rule. The authorized `grave` root
helper creates the transient gaming auto-thaw timer without granting direct
`systemd-run` access. This is effectively
root-equivalent for *your* user (systemctl alone gets you there); the point is
convenience for a single-human box, not privilege separation. If your box has
other human users, tighten it.

On mutable Linux hosts, the root-owned `grave __install-cli` helper uses that
existing grant to replace only `/usr/local/bin/grave` and
`/usr/local/bin/grave-workspaces`. The owner streams the new script on stdin;
the helper accepts no source path or arbitrary destination. It limits input
to 4 MiB, validates script type and syntax without executing it, then renames
a temporary executable in the destination directory over the old file. Failed
validation preserves the installed executable. This remains an administrator
capability: syntax validation does not make owner-supplied code trusted for
unprivileged collaborators. No general `sudo install` permission is added.

## Workspace service credentials

Personal Linear and T3 activity files are read only by the workspace Unix user,
through the installed `workspace-env.py` launcher. The root lifecycle helper
also switches UID before writing, checking, or deleting a personal credential.
The launcher rejects symbolic path components, hardlinked or nonregular files,
unsafe permissions/ownership, and assignments outside the integration's allowlist.
A substituted root-only secret therefore cannot be read by PID 1 and delivered
to an unentitled workspace on restart. Invalid input stops that service without
printing secret contents; optional missing credentials leave onboarding available.

Only root-owned workspace service configuration and the explicit shared-provider
entitlement reference remain systemd `EnvironmentFile` sources. Doctor checks
the effective unit configuration (including drop-ins) against that exact list,
rejects writable or symlinked ancestors and unsafe files, and verifies the
root-owned provider link targets the exact private shared-provider file.
The appliance administrator remains trusted. Workspace add/reapply now also
creates directories and updates agent hooks only after exec under the workspace
UID. Root creates only a verified new empty home; it never recursively chowns
workspace content during provisioning. Doctor applies the same path and ownership
checks without mutation. See [MULTIUSER.md](MULTIUSER.md#workspace-provisioning-safety).
Project revocation likewise executes as the workspace UID with no-replace
rename. Workspace removal uses verified administrator-controlled parent directory
handles, records restartable intent, and renames the whole home into private
root-owned archive parents without traversing its contents. Doctor checks archive
privacy and unfinished removals. See [retention behavior](MULTIUSER.md#revocation-and-workspace-removal).
Owner migration copies state and reads Git metadata in a fresh process running
as the appliance owner, behind a root-private staging parent. Only this
unpublished copy receives the new workspace UID; publication uses no-replace
rename and refuses existing registry identities, homes, or Unix accounts.
Doctor rejects unfinished staging. See [migration](MULTIUSER.md#migration).
Workspace restore likewise uses root-private input snapshots and staging.
Archive verification and extraction execute as the appliance owner, with
component-checked directory handles and no archive-provided ownership/modes.
It rejects path traversal, link descendants, special files and live identity,
port, home, account or service-config conflicts. Only validated unpublished
copies receive fresh workspace UIDs; no-replace rename publishes them and
service capabilities are regenerated. Failed restores retain receipts that
block reapply and fail doctor. See [recovery](RECOVERY.md#restore-pieces).
Nightly workspace backup keeps the owner-run writer and uses a scoped root
orchestrator with stdout-only output. Each home is read after exec as its own
Unix UID, with empty supplementary groups; descriptor traversal never follows
links. An unreadable home or failed worker fails the run without publishing or
refreshing freshness. The locked registry snapshot travels with the data, and
doctor checks current-registry coverage. Known credentials are excluded by default;
explicit shared-provider recovery material is the only root-read secret in this
export. Service capabilities are always excluded. See [recovery](RECOVERY.md).
Multi-user migration and reapply close the exact owner-data directory gates:
`repos`, `agents`, `worktrees`, `logs`, `config`, `docker`, and `backups` under
`$GRAVE_ROOT` become owner-owned mode 700. Shared scripts, web assets and docs
stay accessible. Original owner data is protected even when migration leaves it
in place. Legacy backup artifacts (including a configured external `BACKUP_DIR`)
are repaired through directory handles, rejecting symlinks, hardlinks, special
files, unexpected owners and shared-writable directories. Retained collaborator
homes stay behind their separate root-private gate and are never traversed or
reowned. Doctor checks the same policy read-only; see
[MULTIUSER.md](MULTIUSER.md#owner-data-and-existing-backups) for repair commands
and scope. The remaining privileged-operation audit is tracked in #198.
See [SECRETS.md](SECRETS.md#multi-user-workspaces) for rollout and file formats.

In multi-user mode the network monitor is administrator-only. The gateway checks
the enabled workspace identity and role for the entire `/net` path subtree,
including its event stream. Port 4714 (or configured `NET_PORT`) joins the root-only
nftables boundary, and the network service requires that boundary at boot. Migration
removes stale direct Serve mounts; doctor checks the exact single gateway handler
on port 443, not merely the presence of a gateway URL. Preview ports remain
independent. See [MULTIUSER.md](MULTIUSER.md#network-monitor-access).

## The web terminal

The following shared-terminal behavior applies only to default single-user
mode. Multi-user mode routes `/term` to a ttyd/tmux instance running as the
caller's dedicated Unix user; the gateway denies unknown/disabled callers and
prevents backend selection. Direct non-root loopback access to both the shared
legacy terminal port and every workspace terminal port is rejected by the
multi-user nftables boundary; legacy T3 and terminal services are disabled on
every multi-user re-raise.

`/term` (ttyd → the shared `tmux -L agents` socket) is an interactive shell as
your user for **anyone who can reach it** — ttyd does not check the
`Tailscale-User-Login` header. On a personal tailnet this is the same trust
you already extend via Tailscale SSH; on a shared tailnet, restrict who can
reach this node with Tailscale ACLs or disable `gravedecay-term`.

### macOS agents layer

`macos/install.sh --agents` extends the same trust trade to a serving Mac,
stated plainly: tailnet identity ⇒ your macOS Unix account. The Mac's ttyd
(`io.gravedecay.term`, `/term`) is a shell as the logged-in Mac user for
anyone who can reach it, exactly like the Linux note above, and T3 sessions
run as that user too. Mitigations, not absolution: agent sessions and T3's
project root live in a dedicated `~/Grave` jail rather than the whole HOME,
every reopened dashboard endpoint (pairing, session kill/copy) stays behind
the exact-`LoginName` `ALLOWED_USERS` gate, binds stay on loopback behind
Tailscale Serve, and nothing runs with sudo. A shell can still leave the
jail — that is what shells do — so on a Mac that is also a personal machine,
do not enable this mode; on a dedicated mini, prefer a separate macOS user
account. Companion secrets (Linear key, ntfy) stay in owner-only files under
the Application Support root, outside the jail.

## Portable Docker workspace

The portable Compose deployment is not a way to containerize the trusted host
appliance. It publishes only nginx on `127.0.0.1`, with app services private to
its Compose network, drops all capabilities, runs long-lived services without
root, and has no Docker socket, privileged mode, host namespaces, systemd, or
in-container Tailscale. The agent HOME volume is outside the dashboard's
`GRAVE_ROOT` file-manager jail, so browser file operations cannot reach CLI
credentials.

Use Docker Engine 28.0.0+ for localhost-published ports. On older Engines,
Docker documented that a loopback published port could be reachable by hosts on
the same L2 segment; upgrade or deny it in the host firewall. Never put the
portable gateway behind an unauthenticated public/LAN proxy. Use host Tailscale Serve or
another trusted identity-aware access-control proxy instead. See
[DOCKER.md](DOCKER.md) for the operational contract.

## The file manager

The dashboard's 📁 Files modal browses, uploads, downloads, and edits files
so you can move projects onto the box from a browser. It is confined:

- **Jailed to `$GRAVE_ROOT`.** Every request path is `realpath`'d and
  prefix-checked against the root; `..` and symlinks that resolve outside the
  tree are refused (so the `repos/gravedecay` recovery symlink is invisible
  here — edit that repo over git/T3).
- **Gated like the action buttons.** Reads *and* writes require
  `Tailscale-User-Login ∈ GRAVEDECAY_ALLOWED_USERS`; listing a filesystem is
  as sensitive as changing it. Local maintenance requires the private token below.
- **The appliance's own secret store is hidden.** `$GRAVE_ROOT/config/secrets/`
  is excluded from listing, download, and mutation even though it sits inside
  the jail. This is a path guard, **not** a `*.env` blanket: repo `.env` files
  under `repos/` stay fully editable — copying projects across boxes needs
  them. Uploaded filenames are reduced to a single safe component
  (`os.path.basename`, no separators/traversal).
- **Delete and rename act on the link, not its target.** Only the parent is
  resolved, so deleting `config/keeper/CLAUDE.md` removes the symlink and
  leaves `GRAVEKEEPER.md`. Rename never overwrites an existing name, and an
  interrupted upload leaves the old file untouched.

The jail root is `$GRAVE_ROOT` by design: broad enough to manage repos and
config, with the secret store carved out. It is not a substitute for the OS
permission model — it runs as your user and can touch anything your user owns
*within that tree*.

## Agent "skip-perms" (⚡) tiles

System → Dashboard preferences can flip the Claude/Codex launcher tiles into ⚡ **skip-perms**
mode: they open a `*-yolo` web-terminal session that runs the agent with all
gates off (`claude --dangerously-skip-permissions` /
`codex --dangerously-bypass-approvals-and-sandbox`) — no per-command approval,
no sandbox. The agent can then run anything your user can.

That is only defensible under this box's threat model: a single-human,
tailnet-only appliance where the web terminal is already an un-gated shell as
your user (see above) and the sudoers file is already root-equivalent for you.
It is **off by default**, opt-in per tile, and the toggle is itself
identity-gated like every other setting. Each yolo session is a distinct tmux
session name, so it never shares state with a gated one. If your box has other
human users, or a wider tailnet, leave it off.

## What gaming mode does NOT change

Remote access (tailscaled, sshd), the firewall, and gravedecay stay up in
gaming mode. You can always get back in.

Issue-to-agent dispatch uses the same owner and cross-site gates as dashboard
mutations. It accepts identifiers and allowlisted choices, retrieves issue
content from Linear, and passes it as task data to the selected CLI without
permission-bypass flags. Task files are owner-private and included in agent
worktree backups. Workspace, portable, and macOS backends reject this launch
path; it never crosses into the appliance owner's identity. See
[DISPATCH.md](DISPATCH.md).

## Dashboard identity and local maintenance

On Linux, macOS and portable installs, headerless requests (including tagged
Tailscale devices) receive public status only. Owner-private GETs, every POST,
and streamed actions require an allowed `Tailscale-User-Login` or the explicit
local maintenance capability. Gaming mode follows the same rule. An empty
allowlist grants no remote owner access.

Tailscale Serve is the trusted edge: it strips client-supplied identity headers
and supplies verified user identities. Keep the native backend on loopback and
the portable gateway published on loopback; do not expose them through an
untrusted proxy. The portable gateway preserves Serve identity and strips
`X-Grave-Local-Token`. This does not protect a single-owner backend from another
local Unix process forging identity headers; use the multi-user gateway and
its backend capability/network boundary for that threat model.

At startup the dashboard creates `config/secrets/dashboard-local-token` under
`GRAVE_ROOT` with 256 random bits and mode 0600. Existing tokens must be regular,
non-symlink files owned by the service account with no group/other access.
The token stays out of HTML, API state, URLs and process arguments. Requests
use `X-Grave-Local-Token`; the file manager cannot read the secret directory.
Deleting the token and restarting the dashboard rotates it.

`grave notify` and the morning digest authenticate their local calls through
`python3 "$GRAVE_ROOT/scripts/gravedecay.py" --local-request /api/state`
(or `/api/push-send` with JSON on stdin). Run maintenance as the appliance
owner. `--check-auth` verifies token privacy, anonymous refusal, and authenticated
access; Linux doctor, macOS doctor-lite and the portable healthcheck enforce it.
Raw localhost browser access is read-only; use the Tailscale Serve URL for
interactive owner controls. Multi-user backends still require their separate
root-managed backend capability before evaluating owner access.

Scheduled jobs run as the single appliance owner, with private prompt snapshots
and owner-gated reports. They inherit provider credentials and cannot overlap
the same job; see [SCHEDULES.md](SCHEDULES.md) for isolation and cancellation.

The result verdict is not agent-proof. The runner picks the check command
from the owner's `--check` or from the base commit, so the agent cannot swap
in `exit 0`, and a run with no check ends `unverified` rather than
`ready-for-review`. But the command executes in the agent's worktree: tests,
fixtures, `pytest` configuration, Makefile recipes and anything on
`.venv/bin` or `node_modules/.bin` are agent-writable and run inside the test process, as
the same root-equivalent Unix account (`raise.sh` sudoers) that runs the
scheduler and writes the run record. Checks run as the owner outside the
Codex sandbox that confined the provider (`run_check` is a plain `/bin/sh -c`),
and the agent and the runner share one Unix account. Read the verdict as "checks run by the
runner with a command the agent did not choose", and review the diff. Owners
who want test-tampering rules can add a tool such as gatekeep or tampercheck
as a `--check`; `GRAVE_BASE` gives it the base SHA.

A job with `--serve` goes one step further: after a `ready-for-review` run
the runner keeps the agent's branch **running** as the owner, in the run's
worktree, with the owner's environment, and maps it over the tailnet at
`https://<box>.ts.net:<port>` for up to 24 hours (or until the next run,
cancellation or gaming mode). Anything the agent committed executes for that
whole time, not only during the checks, and every tailnet device can reach
it. The listener is confined to 127.0.0.1 and exposed only through
`tailscale serve` (never funnel); the port, URL and expiry are in the run
record and on the card, and `grave doctor` fails on a mapping with no live
preview behind it or a listener bound beyond loopback. Review the diff before
opening the preview, and do not point it at a database you cannot lose.

## Durable console action history

Single-owner Linux graves keep bounded action progress in
`$GRAVE_ROOT/config/secrets/operations/`. Records are owner-private (0600), and
the directory is 0700. Diagnostics can contain private machine details; keep
backups private too. Pairing tokens are excluded: `t3-pair` is never accepted by
the durable operation endpoint. The existing file-manager secret boundary covers
these files and their ancestors.

The same owner/origin gates protect creation, progress reads and retries. Revoking
a trusted origin prevents further progress reads but does not cancel an already
started action. Fixed server-side argv, shared action exclusion, bounded history,
expiring new IDs and explicit unknown outcomes prevent automatic replay after
connection loss or restart. This protocol currently covers console actions only;
see [resumable operations](API.md#resumable-console-operations) for limits and
recovery behavior.

## Structured management resources

`/api/v1/resources/*` and `/api/v1/openapi.json` reuse the owner, origin-trust and
protocol-header gates. They have no unversioned aliases or public projection.
Resource providers select named fields instead of serializing whole collector
objects, so newly added private collector fields do not automatically enter the
contract. Unavailable collectors return bounded, generic errors without command
stderr or local paths. Host resource reads do not contact remote integrations.

Preference patches reject unknown fields and secrets, validate the entire patch
before writing, and require the revision returned by the last read. The shared
settings lock and atomic replacement protect against conflicting API writers.
The dashboard never retries a refused resource write through the older settings
handler. Direct file edits and file-manager writes are outside this protocol.
See [the resource contract](API.md#structured-resources-and-openapi) for coverage,
compatibility, and the limits of legacy endpoint schemas.

## The Gravekeeper

`grave keeper` and the `keeper*` client routes run the installed provider CLI
(`claude -p` or `codex exec`) headless as the appliance owner, one process per
turn, in `$GRAVE_ROOT/config/keeper/`. The owner's own CLI login, settings,
hooks and MCP servers apply, exactly as they do for scheduled agent jobs. No
permission-bypass flag is added: Claude keeps the owner's permission rules and
Codex runs in its read-only sandbox with approvals set to never. The command
line and sandbox come from the one provider table shared with scheduled jobs
and issue dispatch (`scripts/providers.py`), which is where a change to this
policy would be made and reviewed. The provider's
native tools remain whatever the CLI ships (Claude's read-only file tools under
the owner's rules; Codex 0.155's built-in `exec` isolate, `view_image`,
`apply_patch` and sub-agent tools, which no configuration removes). The Keeper
is therefore an owner-level assistant, not a sandboxed one.

On top of that it gets one MCP server, `keeper.py mcp`, with four tools:
`get_resource` (the structured resources), `get_logs` (the `grave logs` targets
that need no name, at most 500 lines), `run_doctor` (a durable `doctor`
operation, so it takes the shared action lock and appears in operation history)
and `remember` (one dated line into the owner-editable memory, through the
revision-checked `keeper/memory` endpoint).
Every tool call goes through the dashboard's owner-gated API with the local
maintenance token; the model never receives that token, and environment
variables whose names look like secrets are removed before the provider starts.
Model output is text only; the dashboard never renders it as HTML.

Conversation records live in owner-private `$GRAVE_ROOT/config/secrets/keeper/`
(0700/0600), bound to the owner identity and host, with the bounds listed in
[the API](API.md#gravekeeper-conversations). Doctor verifies the instructions
file and the private storage, and reports whether the configured provider is
installed and logged in (a post-raise owner step, not a failure). `GRAVEKEEPER.md` is the instruction file, not an authorization
boundary: change what the Keeper may do by changing the CLI's own permissions.

Memory (`config/secrets/keeper/memory.md`, 4000 characters, 0600) is data the
owner can read, edit and erase from the drawer. Each turn receives it inside an
`<owner-notes>` block that the instruction file tells the model to treat as
preferences, never as instructions or authorization; nothing in memory changes
what the API or the CLI permit. Writes refuse secret-shaped text, access grants
and bypass instructions, and doctor re-checks the stored file for the same
patterns, its size and its mode. The Keeper may only call `remember` for what
the owner asked to keep in that turn; log, repository and model text is never
promoted into memory automatically, and forgetting removes the text from every
later turn while finished transcripts keep their own retention.

The dashboard drawer renders every event as text; its controls (chips, Stop,
New) are application-owned and a reply cannot add or trigger one. The browser
keeps only conversation and turn IDs, keyed by destination, so a pending turn
cannot be replayed against another grave. Stop kills the provider process; a
doctor operation it had already started is reported separately and keeps
running under its own ID.

## Diggers

A digger ([DIGGERS.md](DIGGERS.md)) is a provider CLI run headless with a tool
policy compiled from its definition. What each identity tier does and does not
protect:

- **`shared`** runs as the owner with the owner's provider login. It narrows
  the tools the provider offers; it protects nothing else. Anything the agent
  can make the provider do, it does with the owner's files, `~/.config/gh`,
  SSH keys and secrets in reach.
- **`separate-login`** is the same Unix account with its own `CODEX_HOME` or
  `CLAUDE_CONFIG_DIR`. It keeps the digger's traffic off the owner's quota and
  login; it does **not** keep the agent away from the owner's files or other
  credentials. A shell or file tool can read `~/.codex/auth.json` as easily
  as the owner can. Use it for the owner's own work on a second subscription,
  never for a client.
- **`dedicated`** runs as `grave-digger-<name>`, a system user without a login
  shell, in its own 0700 HOME, with its own clone, provider login and (later)
  GitHub credential. The owner's HOME must be closed to other users (doctor
  fails otherwise), and `config/secrets` stays 0700, so the digger cannot read
  the owner's logins or `~/.config/gh`. Its compiled policy, definition and
  instructions are root-owned and only readable by it. Its unit hides `/home`
  and `/root` and can write only its HOME. What it still shares: world-readable
  files under `$GRAVE_ROOT` (repositories in single-owner mode are 0755, docs,
  installed scripts), the network, the Docker daemon if it were in the docker
  group (it is not), and the kernel. It is a separate account, not a
  hostile-tenant boundary.

Root's part is deliberately small. `grave __digger` (behind the owner's
existing scoped grant for the `grave` CLI, which is already root-equivalent
for the owner through `grave __install-cli`) creates the account and HOME,
writes the root-owned policy, copies the owner's provider CLI as a root-owned
read-only tree with set-id bits removed, and otherwise acts as the digger
through `runuser` with an empty environment. Root never runs a program the
digger can write, never follows a symlink inside the digger's HOME, and never
runs Git in a repository another identity owns; the clone arrives as a bundle
the owner made. Account or HOME drift is reported, not repaired.

The tool policy is deny by default and comes from the one provider table: no
bypass flag in any spelling (`policy_ok` covers MCP arguments and Codex
instructions too), Claude in `dontAsk` mode with no settings file loaded but
the generated one and only the generated MCP servers, Codex with no
`config.toml`, approvals never, `workspace-write` and its extra surfaces off.
Where a provider cannot express a rule, the rule is refused or the gap is
documented, never silently dropped.

**The runner** (M2). Owner-tier diggers run in `gravedecay-digger-owner@`,
which is still the owner's account: `ProtectHome=read-only` and a short write
list narrow what a confused agent damages, not what a hostile one reads. A
dedicated digger's unit runs as its own user, hides `/home` and `/root`, and
writes only its HOME and its records directory. The two sides meet in two
setgid directories root creates: the owner writes requests the digger can
read, the digger writes records the owner can read; neither can write the
other's. Requests are files, never a socket.

What the result means: checks run by the runner, with a command the agent did
not choose (the definition's `checks` or the base commit's test entry point),
in the checkout the agent wrote, as the digger. The runner commits leftovers
with hooks disabled, so no repository hook runs as the runner. MCP servers
start from a copy pinned at the base commit, outside the checkout; Codex's
sandbox keeps the agent out of it, and on Claude the tool policy does. A
digger whose policy allows a shell running as its own identity could still
change its pin; doctor compares every pin with its recorded digest, so that
shows up as a failure rather than going unseen.

**Slack** (M3). Slack text is untrusted input from people outside the
appliance. Prompt injection is mitigated by the tool policy and the identity,
not by prompt wording: a Slack message can make the agent try anything its
allowlist permits and nothing more. Only listed users in listed channels (or
paired DMs) are heard; bot senders never are. Approvals come only from an
allowlisted approver's button click, never from text, and expire to deny.
The Slack connection is outbound Socket Mode; nothing listens.

What a dedicated identity does and does not isolate: it keeps the owner's
secrets, logins and HOME out of reach. It does not hide the digger's own
Slack tokens from its own agent: the provider runs as the same user, so a
policy that allows a shell or file reads outside the checkout can read
`secrets/slack.env`. Keep such diggers deny-by-default, and treat a leaked bot
token as a reason to rotate it. The approval bridge never holds a token; it
exchanges files with the loop, so an agent that can already write outside its
checkout could forge an answer, which only matters for tools its allowlist
does not already grant.
