# macOS companion (source install)

A Mac never takes the full raise; the companion is how it joins the
graveyard. It is a small, user-scoped install: the gravedecay dashboard on
`127.0.0.1:4712` and the network monitor on `127.0.0.1:4714`. It is not the
Linux appliance. It never installs or manages Docker, systemd, firewall
rules, SSH, or Tailscale; T3 and ttyd are also unmanaged unless you opt into
the agents layer (below). Tailscale is optional for localhost-only
use; install and sign into the official app when publishing tailnet paths.

If OrbStack or Colima is already installed (Docker Desktop also works) and its
standard `docker` CLI context works, the dashboard read-only lists its
containers. The companion never installs, starts, stops, or otherwise manages
Docker; an unavailable or unusable CLI simply shows `not managed on macOS`.
Publish any container ports to `127.0.0.1` only, then expose them deliberately
through Tailscale if needed.

The `projectmushroom/homebrew-gravedecay` tap is the normal install path:

```sh
brew install projectmushroom/gravedecay/gravedecay-companion
gravedecay-mac install
```

`gravedecay-mac` is deliberately only a fixed wrapper for the existing
installer, status check, and uninstaller; it does not use `brew services`.
The companion retains ownership of its user LaunchAgents because it already
converges component choices, Serve mounts, identity gates, and unloads.

Contributors may instead run `macos/install.sh` from a source checkout. Both
paths use no `sudo`, install LaunchAgents and logs under
`~/Library/Application Support/Gravedecay`, and
normally publishes only `/grave` and `/net` through the already-installed
Tailscale CLI. Outside the opt-in agents layer it never changes the `/` Serve
mount, so an official T3 app or
T3 Connect remains outside its scope. Use `--dashboard-only`, `--network-only`,
`--agents` (T3 + web terminal, see below),
`--no-serve` (localhost only), `--allow-sleep` (skip the keep-awake agent),
`--root PATH` (an absolute descendant of your home directory), or `--dry-run`. Re-running is an
update; changing components converges by unloading the omitted agent and
removing its corresponding path mount.

Open `http://127.0.0.1:4712/` and `http://127.0.0.1:4714/` locally, or the
tailnet URLs `https://<mac>.ts.net/grave/` and `/net/` when Serve is enabled.
When enabling Serve, the installer reads `tailscale status --json` and binds
private dashboard data to the current Mac's exact Tailscale `LoginName`; it
fails closed if that identity cannot be determined. Other tailnet users see
only machine vitals, while localhost remains usable with `--no-serve`.

The **Work** tab scans nested Git repositories below `~/Sites` by default
(for example `~/Sites/owner/repo`). Change the absolute existing root in
**Settings → Work integrations**. It shows each local branch, dirty count and
last commit, and read-only open GitHub pull requests/issues plus latest CI for
repositories with a `github.com` origin. Discovery and API results are bounded
and briefly cached. Install and authenticate GitHub CLI (`gh auth login`) to
enable remote results; GitHub data is never changed. The same settings section
accepts an explicit Linear API key for assigned-to-me issues; the key is stored
locally with owner-only settings writes and is never returned to the browser.

Without the opt-in agents layer below, the dashboard intentionally has no T3
pairing/connect, update/restart, terminal, Docker management, gaming, reboot, journal,
or Linux service controls.

## The agents layer (opt-in): `--agents`

The observability-only default was written for a *personal* Mac, where any
remote action surface implicitly exposes the whole HOME and signed-in
identity. A Mac deliberately raised as a server (a mini in a drawer) can opt
into the core of what makes gravedecay valuable — T3 Code, persistent
`tmux -L agents` sessions, and the ttyd web terminal — none of which needs
Linux:

```sh
brew install projectmushroom/gravedecay/gravedecay-companion --with-node --with-tmux --with-ttyd
gravedecay-mac install --agents
```

The three optional formula dependencies install `tmux`, `ttyd`, and `node`.
A missing prerequisite is a preflight error, never a half-install; `t3` is
npm-installed if absent. Source-checkout users install those prerequisites
with `brew install tmux ttyd node` before `macos/install.sh --agents`.
Still no `sudo`, ever: two more user LaunchAgents run T3 Code on
`127.0.0.1:4711` (`io.gravedecay.t3`) and ttyd on `127.0.0.1:4713`
(`io.gravedecay.term`), and Serve adds `/` and `/term` so the origin layout
matches the appliance — the PWA, the native client, and pairing links work
unchanged. Pairing works exactly like Linux: System → Connections & integrations → "🔑 New T3 pairing
token". The dashboard's sessions panel lists `tmux -L agents` sessions, ✕
kills them, and the launcher grows T3/Terminal/Claude/Codex tiles; every
reopened endpoint stays behind the exact-`LoginName` `ALLOWED_USERS` gate the
installer fails closed on. Agent sessions and T3's project root live in a
dedicated `~/Grave` directory, not the whole HOME — but terminal access is
still a shell as your Mac user (see [SECURITY.md](SECURITY.md)); for a
dedicated mini, prefer a separate macOS user account.

The Claude/Codex tiles (and the `gh` re-auth shortcut) expect those CLIs to
be installed separately — a tile whose command is missing just shows a dying
session; install the CLI and reopen it. The installer refuses to seize a `/`
Serve mount that something else already publishes.

`--agents` is a per-run opt-in, not sticky: re-running without it converges
back to observability-only (agents unloaded, `/` and `/term` mounts removed,
the endpoint allowlist restored). Live `tmux -L agents` sessions are never
killed implicitly — converging off prints how to attach or end them, and
neither uninstall nor `--purge` ever touches `~/Grave` (it is your work, not
companion data). The unattended updater preserves the mode.
Gaming/torpor, firewall management, Docker management, and multi-user workspaces remain
permanent non-goals on macOS.

## Native management of saved graves

The Mac app's **Graveyard → Save grave** accepts an HTTPS Tailscale machine
name or its `/grave/` URL. Discovery and manual entries share the existing saved
inventory (up to 128 graves); the selected grave survives relaunch. Saved entries
remain selectable when offline, and discovery merges matching names without
changing a manual entry's selection. **Forget plot** removes an entry; an online
discoverable grave can appear again on the next scan.

Select a grave, then choose **Manage** (or **Manage grave** in its details).
The destination banner and picker identify every read and action. System health,
services, containers, sessions and repositories come from that grave's structured
v1 API. **This Mac**, **Work**, **Network**, local hosting and app settings still
refer to the Mac running the client. Resources show their observation time,
availability, collection errors and truncation; unknown measurements stay unknown.
Use Refresh to read them again. Cached summary reachability is not owner access.

Management requests go directly from the Mac to
`https://<selected-grave>/grave/api/v1/` through the system Tailscale connection.
No entry VM, web origin, gateway or browser login is needed. Tailscale Serve
supplies the owner's identity; the app supplies only the `X-Grave-Client: 1`
protocol marker. It never sets identity headers, follows redirects, or retries
against the local Mac after a remote failure. Older, denied and unavailable
graves stay selected with an explanation and a direct dashboard link. Capabilities
control the available resources/actions; unsupported multi-user and portable
deployments remain unavailable. See [API.md](API.md) for the shared contract.

**Dashboard preferences** edits all nine supported preference fields. Saves send
only changed fields and the revision originally read. On a conflict or lost save
response, the draft remains visible and further saves require **Read current
values**, review, and either **Keep my changed fields on this revision** or
**Discard draft & use current**. Keeping changes preserves unrelated fields from
the newer revision. Drafts survive grave switching while the app runs; unsaved
drafts are not retained after quitting. A failed read never invokes legacy saves.

**Management operations** lists only advertised durable actions (currently
single-owner Linux: doctor, mode changes, T3 restart/update, Connect off and
reboot). Confirm the destination before starting. The app atomically saves the ID
and action before sending, then polls cursor-based progress while that view stays
open. Closing the view, switching graves or quitting stops observation, not the
server command. **Reconnect / view result** reads the same ID after relaunch;
only a missing, never-acknowledged ID may be submitted again, with that same ID.
An acknowledged missing/expired record is never recreated. **Stop tracking** does
not cancel the command; check the grave before intentionally starting another.
Interrupted operations have an unknown outcome, including a reboot that worked.

Only the latest ID/action/acknowledgement/completion flags per grave are stored in
`~/Library/Application Support/Gravedecay/management-operations.json` (0600).
Output and credentials are not persisted. Unreadable tracking disables new starts
instead of overwriting history. The server's retention and output limits still
apply. These actions do not add new T3 or terminal transports: T3 remains a direct
browser handoff and the existing native terminal still requires its advertised
safe ttyd route. Pairing, appliance updates and benchmarks retain their existing
interfaces; they are not added to the durable action panel.

This completes the implementation scope for the current **macOS client + phone
PWA** goal. The standalone iOS app is not developed by this phase. Scoped client
enrollment, multi-user expansion, remaining legacy resource migration and deeper
T3/terminal integration are optional future work. Real installed-iPhone PWA
verification remains pending until performed; simulator and automated browser
checks do not establish it.

## Native app hosting

The macOS 15+ standalone app is an alternative way to host this Mac as a grave.
It can also discover and access other graves. **Share This Mac** or Settings →
**Start Local Host** starts the same Mac dashboard/PWA backend and network
monitor as the classic installation, packaged with a pinned Python runtime for
Intel and Apple Silicon. No companion installation, Homebrew, or Xcode is
required on the serving Mac.

The app owns a child process that binds only `127.0.0.1:4712` and
`127.0.0.1:4714`. It first checks the real dashboard, manifest, service worker,
icons, summary, network health and identity boundary before showing ready.
The web dashboard serves fresh Mac metrics, repository/GitHub/Linear work
views, Graveyard discovery and benchmarks. Its private web settings live in
`~/Library/Application Support/Gravedecay/NativeHost`; existing classic data
and native UI Keychain preferences are not silently migrated. Configure web
work integrations in the web dashboard's System → Connections & integrations.

Sign into Tailscale, start the host, then run the commands provided by **Copy
Publish Commands** once:

```sh
tailscale serve --bg --https=443 --set-path=/grave http://127.0.0.1:4712
tailscale serve --bg --https=443 --set-path=/net http://127.0.0.1:4714
```

From a phone or tablet on the tailnet, open `https://<mac>.ts.net/grave/` and
install the PWA. **Open Dashboard** in the Mac app opens that same address.
The app never rewrites Serve automatically or removes routes when it quits.
Its Tailscale owner identity is captured when hosting is enabled and retained
across restarts. Other identities get public status only; settings and private
work keep the shared backend's owner gate. Stop/re-enable hosting explicitly
if you want to adopt a different signed-in Tailscale identity.

Hosting continues with the window closed. The app prevents idle system sleep
while hosting, and its child exits when the app stops or crashes. Enable
**Launch at Login** to restore hosting after sign-in. This is a user-session
app: it does not serve before login or after logout, and a MacBook lid close
can still cause sleep. The login toggle is on only for enabled registrations
or ones awaiting approval.

The app refuses a running classic dashboard/network LaunchAgent or occupied
port; it never kills the other server. To switch from classic hosting, inspect
`gravedecay-mac uninstall --dry-run`, then use `gravedecay-mac uninstall`
(without `--purge`) before starting the app host and publishing the paths above.
This keeps classic data and Tailscale. To switch back, stop the app host before
running the classic installer. Use one host implementation at a time.

App updates use Sparkle to verify and replace the complete app bundle. The
native sidebar and web dashboard show an **Update now** action when a newer
compatible release is available. System → Updates & restart retains web dashboard release selection. After
confirmation, the update downloads, restarts the app, and restores hosting;
phones briefly disconnect and then reload the new dashboard. A phone-triggered
update does not wait for another confirmation on the host Mac. Only the owner
can check or request updates through the web dashboard. Automatic checks do
not download or install anything.

The app's updater offers newer releases from its signed feed. Older releases
remain explicit downloads in Settings; Sparkle prevents automatic downgrades.
The first updater-enabled app needs one manual installation. Future releases
publish a signed `appcast.xml` beside the DMG. The Mac doctor checks that the
app updater is responding and reports the installed bundle version.

The app's host also carries the Discord remote for T3 Code
([DISCORD.md](DISCORD.md)): off until you set it up with the bundled
`NativeHost/discord` command, it then drives the T3 Code desktop app.
Open **Discord Models** on the hosted Mac or a reachable grave to edit
[channel defaults](DISCORD.md#picking-a-model) in its owner dashboard.
The menu bar and native management views use the same dashboard.
Update the hosting app to get the editor and Discord commands together.

T3 and the web terminal are not installed or started
by the standalone app; the classic `--agents` installation remains available
when those local services are needed. Remote graves' existing T3 and Terminal
links remain usable from the native app.

For verification, `macos/status.sh` recognizes native hosting and uses the
installed app's bundled doctor. It checks real PWA routes, summary links,
owner access, management capability/build identity, revisioned preference shape
and the network listener, plus the app's sleep assertion.
Settings → **Open Host Log** shows startup errors. Verify `/grave/` from another
device and close/reopen the Mac window; a healthy `/healthz` alone is not the
hosting contract.

The System view uses only native, unprivileged macOS data: CPU activity from
`top`, reclaimability from `memory_pressure` (labelled **Memory pressure**, not
RAM used), installed and compressed-memory detail from `sysctl`/`vm_stat`, disk
usage, `pmset` thermal limits and battery state, and swap use from `sysctl`.
The dashboard briefly caches native sampling so a normal refresh does not run
`top` more often than about every five seconds. Exact CPU/GPU temperatures and
fan RPM are intentionally not shown: macOS exposes those SMC readings through
privileged `powermetrics` or third-party SMC tooling, neither of which this
user-scoped, no-sudo companion installs or depends on. Thermal is instead
reported as nominal or throttled from `pmset -g therm`; desktop Macs simply
have no battery card.

The source companion supports `grave bench` and **System → Development
benchmark** for local Git/Python speed, parallel scaling and sustained runs.
See [BENCHMARK.md](BENCHMARK.md) for scoring and comparison limits. The native app host also exposes the shared web benchmark.

Run `macos/status.sh` for doctor-lite. Like `grave doctor` on the appliance,
it is the contract: it exits non-zero when an invariant fails. It checks
selected LaunchAgents loaded, loopback health, Serve path mounts matching the
enabled components, installed checkout/version/channel, the detached updater
and periodic doctor agents, the keep-awake agent and sleep assertion while
serving, install drift (`gravedecay.py`/`gravenet.py` are copies — a managed
checkout that moved on without a rerun fails the check), and ntfy secret
hygiene/reachability when configured. The installed copy runs every 30
minutes as `io.gravedecay.doctor`; with an ntfy topic configured a failing
run pages you (`--page`, see [NOTIFICATIONS.md](NOTIFICATIONS.md)).

`gravedecay-mac uninstall` (or `macos/uninstall.sh --root PATH` from a source
checkout) unloads and removes its LaunchAgents
(including the updater, keep-awake and doctor agents) and Serve path mounts
(a path that was never mounted is skipped, not an error).
It preserves the Application Support data by default; `--purge`
explicitly removes it. For a Homebrew removal, run the companion command
first, then `brew uninstall projectmushroom/gravedecay/gravedecay-companion`;
use `gravedecay-mac uninstall --purge` before that only when you explicitly
want to delete Application Support data. Neither mode uninstalls Tailscale. Native-app DMG,
signing, and notarization details live in [clients/apple/README.md](../clients/apple/README.md).

## Staying awake while serving

A Mac that publishes tailnet paths but idle-sleeps is worse than no server —
the paths just go dark. When Serve is enabled the installer therefore loads
`io.gravedecay.keepawake`, which holds a `caffeinate -si` assertion for as
long as launchd runs; pass `--allow-sleep` (persisted across reruns) if you
are on a laptop and *want* sleep. The no-sudo ceiling, honestly: caffeinate
prevents idle sleep, but closing the lid still sleeps a MacBook unless it is
on AC power in clamshell mode (external display + input device). Overriding
lid-close sleep is `sudo pmset disablesleep 1` territory, which this
user-scoped installer refuses — run it yourself if you accept the
lid-thermals caveat. `status.sh` fails when serving is enabled, sleep is not
opted out, and the agent or its assertion is missing.

## Updating the companion

To update a Homebrew install, update the formula then re-run its command:

```sh
brew upgrade projectmushroom/gravedecay/gravedecay-companion
gravedecay-mac install
```

The wrapper passes the formula's exact release tag to the installer. On the
next run it stages that tag into the existing managed checkout before the
normal converge, so an upgraded Cellar copy cannot be bypassed. Re-run with
`--agents` when that mode is enabled. Formula releases are rendered from
[`macos/homebrew/gravedecay-companion.rb.tmpl`](../macos/homebrew/gravedecay-companion.rb.tmpl)
into the public tap.

The first manual rerun from an older companion (including v0.17.0) bootstraps
an installer-controlled checkout at `$GRAVE_ROOT/repos/gravedecay`, installs
the user updater and records `$GRAVE_ROOT/config/release.json` (exact release
or development checkout plus channel). Use `grave releases --json`, `grave
upgrade --release`, `grave upgrade --tag v0.20.0`, or `grave upgrade --edge`.
The dashboard provides both choices in **System → Updates & restart** through
its fixed installed helper, never interactive `PATH`. It follows the update
through reconnects, shows failures and rollback messages, and reloads the HTML
after a successful install. This dialog does not grant macOS reboot or T3
service-control permissions.

`io.gravedecay.updater` stages a clean trusted checkout, preserves component
and Serve choice, and restarts only dashboard/network agents. Failed fetch,
install, or health work restores the prior payload. A lock left by an updater
killed mid-run (power loss) is broken after 30 minutes. Status is bounded in
`config/update-status.json`, logs stay under `$GRAVE_ROOT/logs`, and no new
port is added. Normal uninstall keeps source/data; `--purge` is required to
remove them. T3, Tailscale connection, Docker, SSH and Linux services remain
unmanaged.

The installer creates `~/.local/bin/grave` only when that path is absent or
already points to this companion; add `~/.local/bin` to your shell `PATH` if it
is not already present. It never edits shell startup files or replaces another
`grave` command. The updater keeps the installer-recorded Serve owner identity
instead of querying or logging it again, and removes only its own hook on
uninstall.

Dashboard owner controls require the configured Tailscale identity, including
when viewing from localhost. Headerless/tagged clients receive public status
only. Local scripts use the private maintenance token; see
[dashboard authentication](SECURITY.md#dashboard-identity-and-local-maintenance).
