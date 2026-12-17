# Native clients

The [Graveyard overview](GRAVEYARD.md) remembers your appliance instances (plots)
and opens their advertised apps from web, native macOS, and Omarchy.
**Set up T3** opens a supported plot's pairing controls; add each plot as an
environment in the official T3 app to code across machines. GD keeps ownership
of appliance services and updates; see [Reusing T3](GRAVEYARD.md#reusing-t3).

The box serves web UIs only (docs/PORTS.md); native clients are thin shells
over the same origins and never require new listening ports on the box.

- **The official T3 Code apps** (iOS / Android / desktop) are first-class
  clients for the *T3 half* of the appliance and usually the nicest way to
  drive agents from a phone. Two ways to hook them up:
  1. **Pairing token over the tailnet** — Tailscale on the device, then
     System → Connections & integrations → 🔑 New T3 pairing token, same as any browser. No Connect
     account needed.
  2. **T3 Connect** — `grave t3 connect publish` (notifications/Live
     Activities while transport stays the tailnet) or `full` (managed relay,
     no VPN needed on the device). See the trust note in SECURITY.md; doctor
     enforces the declared mode.
  The official apps drive T3 only — the dashboard (system overview, controls,
  files, terminal, gravenet) stays on the tailnet origin / PWA.
  A Mac raised with the agents layer (`macos/install.sh --agents`,
  docs/MACOS.md) serves the same origin layout (`/` → T3, `/term` →
  terminal), so pairing tokens minted from System → Connections & integrations enroll phones and
  the official apps exactly like an appliance.

- **iOS / macOS** — `clients/apple/`. iOS uses webview panes for T3 and the
  dashboard. macOS 15+ is a standalone native SwiftUI Dock/menu-bar app:
  first run offers remote-first **Connect to Graves** or **Share This Mac**;
  Graveyard selects validated remote graves, with native This Mac, Work,
  Network, Terminal, and Settings surfaces. It opens Dashboard and T3 in the default
  browser. Tailscale discovery is read-only; Graveyard, Settings, and the menu
  bar can open Tailscale for you to sign in. **Start Local Host** is off by
  default and serves the full shared Mac dashboard/PWA and network monitor
  through an app-owned bundled backend on loopback. It continues with the
  window closed and shows explicit manual Serve commands. Both platforms use native SwiftTerm and can use an embedded
  Tailscale node. Build and distribution details live in
  `clients/apple/README.md`.

- **T3 activity in the dashboard and standalone Omarchy widget** is opt-in.
  Create `$GRAVE_ROOT/config/secrets/t3-activity.env` (mode 600) as the
  appliance owner. Use these four settings and restart the dashboard.

  ```sh
  T3_ACTIVITY_URL=http://127.0.0.1:4711
  T3_ACTIVITY_TOKEN=...
  T3_ACTIVITY_ENVIRONMENT="Local T3"
  T3_ACTIVITY_ENVIRONMENT_ID=...
  ```

  For a local Linux grave, run the following as its owner to issue a scoped
  session. The token is private. Store it only as `T3_ACTIVITY_TOKEN` in the
  file above. Restart `gravedecay.service` after manual changes. T3 itself
  can stay running.

  ```sh
  t3 auth session issue --base-dir "$GRAVE_ROOT/agents/t3code" \
    --scope orchestration:read --label "Gravedecay activity" --ttl 30d --token-only
  ```

  **Automatic renewal** is optional on a single-owner Linux grave running
  T3 at exactly `http://127.0.0.1:4711`. Add `T3_ACTIVITY_AUTO_RENEW=1` to
  the same file and restart `gravedecay.service` once. Keep the URL, token
  and switch unquoted. The owner must own the secrets directory (700) and
  file (600). On first start the dashboard verifies the existing credential,
  issues and tests a new 30-day read-only session, then atomically saves the
  token and its managed `T3_ACTIVITY_EXPIRES_AT` timestamp. It checks every
  six hours and rotates within three days of expiry without restarting T3
  or the dashboard. Old sessions expire naturally.

  On failure it keeps the file intact and retries hourly. A confirmed expiry
  can recover after downtime. For revoked or invalid credentials, issue a new
  token manually, remove the managed timestamp and restart the dashboard.
  To disable renewal, remove the switch and timestamp and restart. Renew
  remote sources, custom ports, workspaces and other platforms manually.
  Existing installs keep their current behavior until opted in. Clients,
  including Mac management, Apple webviews and Omarchy, need no new secrets.

  Use the environment ID from the T3 thread URL, the segment after
  `/threads/`. A remote source must use tailnet HTTPS. The [activity API](API.md#owner-only-t3-activity)
  returns bounded thread metadata. An expired session reports `unauthorized`.
  Run `grave doctor` to check the source, access controls and response format.

- **Omarchy 4 / Quattro** — install the [standalone widget](https://github.com/projectmushroom/omarchy-gravedecay)
  on the desktop where you use the bar. A headless grave needs only its
  dashboard and Tailscale Serve. The widget discovers graves via summary v1
  and uses the signed-in Tailscale identity for activity, Keeper and Digger
  conversations, and confirmed updates. It keeps discovery and history in
  memory and needs no T3 credentials on the desktop.

  ```sh
  omarchy plugin add https://github.com/projectmushroom/omarchy-gravedecay.git --enable
  # For an existing Git install
  omarchy plugin update projectmushroom.gravedecay
  ```

  The [bundled widget](../clients/omarchy/README.md) is a separate read-only
  Graveyard client with saved plots. Both use the same plugin ID. Choose one
  and remove it before switching. The local installer protects Git installs.

- **macOS menu bar** — `clients/macos-menubar/` is a macOS 15+ SwiftUI
  `MenuBarExtra` fleet widget. Every roughly 45 seconds (and when opened), it
  reads local `tailscale status --json` and independently probes online Self
  and peers at `/grave/api/v1/summary`. It holds only reachable validated v1
  summaries in memory; it stores no tailnet inventory, credentials, or
  history, opens no listener, and has no controls. Each displayed box exposes
  only summary-contract vitals and an optional same-host dashboard link.

**Discord models** opens the selected host's owner dashboard using the
advertised `discord_models` path and a fixed fragment. The web/PWA and Apple
webviews share the editor. Mac Graveyard, management, the local host, both
menu bars and both Omarchy plugins link to it. Read-only clients never fetch
the catalog, channel IDs or credentials. Upgrade the dashboard or bundled
Mac host first. Update the standalone
[Omarchy plugin](https://github.com/projectmushroom/omarchy-gravedecay)
through Omarchy, or use the bundled plugin's local installer for that edition.
The two plugins use the same ID. Keep the installation method you already use.

House rules that apply to any future client:

- Talk to the box only through its tailnet HTTPS origin — never add or
  expect a non-loopback listener.
- Auth material (Tailscale auth keys, pairing tokens) is entered by the
  human at enrollment and never persisted by the client; long-lived state
  is limited to what the platform keychain/state dir provides (the tsnet
  node identity, webview cookies).
- A client change that needs a server-side counterpart follows the normal
  rule: update the matching doc and add a `grave doctor` check in the same
  commit.
