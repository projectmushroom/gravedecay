# Ports

Every listening port on the box. If it's not in this table, it shouldn't be
listening — add a row in the same commit that adds a listener.

| Port | Bind | Service | Exposed as |
|---|---|---|---|
| 22 | all | sshd (key-only) | LAN + tailnet (tailnet 22 is intercepted by Tailscale SSH) |
| 4710 | 127.0.0.1 | multi-user identity gateway (opt-in) | `tailscale serve` → HTTPS origin |
| 4711 | 127.0.0.1 | t3code (Linux systemd, or macOS `io.gravedecay.t3` LaunchAgent in opt-in agents mode) | `tailscale serve` → https `/` (disabled in multi-user mode) |
| 4712 | 127.0.0.1 | gravedecay (Linux systemd, macOS legacy user LaunchAgent, or explicitly enabled native Mac app-owned backend) | `tailscale serve` → https `/grave`; native app does not change Serve and refuses collisions; multi-user admin actions only via root gateway |
| 4713 | 127.0.0.1 | gravedecay-term (ttyd, custom clipboard-capable frontend — see TERMINAL.md; Linux systemd, or macOS `io.gravedecay.term` LaunchAgent in opt-in agents mode) | `tailscale serve` → https `/term` (disabled in multi-user mode) |
| 4714 | 127.0.0.1 | gravedecay-net (gravenet — Linux systemd, macOS user LaunchAgent, or native Mac app-owned backend) | single-user `tailscale serve` → https `/net`; multi-user enabled admins only through the root identity gateway |
| `${PORT:-4711}` | 127.0.0.1 | portable Compose nginx gateway (optional) | same-origin `/`, `/grave/`, `/term/`; choose a distinct `PORT` per Compose project |
| 5432 | 127.0.0.1 | core-postgres | loopback only (owner + root only in multi-user mode) |
| 6379 | 127.0.0.1 | core-redis | loopback only (owner + root only in multi-user mode) |
| 3050 | 127.0.0.1 | browsers-playwright | loopback only (owner + root only in multi-user mode) |
| 3000–3999 | 127.0.0.1 | dev-server previews, scheduled-job live previews (`grave agents run --serve`, one fixed port per job) and isolated dashboard browser fixtures | opt-in per port via `grave preview <port>`, or by the scheduler for up to 24 h after a `ready-for-review` run → https `:<port>` on the tailnet |
| 4810–4909 | 127.0.0.1 | per-workspace T3 instances | identity gateway only |
| 4910–5009 | 127.0.0.1 | per-workspace terminals | identity gateway only |
| 5010–5109 | 127.0.0.1 | per-workspace dashboards | identity gateway only |

Multi-user mode points Serve at a root-only, randomly generated capability
path on port 4710. The gateway strips that path and selects one of the fixed
loopback ports from the workspace registry; callers cannot select a backend.
Its root-owned nftables boundary rejects any non-root local TCP connection to
4710–4714 and 4810–5109 (for both IPv4 and IPv6; the gateway and network rules follow
`GATEWAY_PORT`/`NET_PORT`), leaving the root gateway as the only backend caller, and
rejects everyone but root and the appliance owner on 5432, 6379 and 3050. `grave doctor` verifies the persistent boundary and
that legacy T3/terminal remain disabled. It also verifies the exact gateway-only
Serve configuration on port 443. Multi-user `/net` and its event stream require
an enabled administrator; old direct `/net` mounts are removed on re-raise.

The 3000–3999 range is the sandbox for `grave preview` and for scheduled-job
live previews (config: `PREVIEW_RANGE`; `PREVIEW_RESERVED` ports are never
handed out). Dev servers still bind loopback; `grave preview <port>` runs
`tailscale serve --https=<port>` so the project is reachable at
`https://<box>.ts.net:<port>` — served at the port root, not a path, so
HMR/websockets/absolute URLs need no base-path configuration. Two things do
need per-project attention, measured on the box with Vite 8.3 and Next 16.4
(2026-10-07): the **bind address** and the **Host check**. Vite's default
`localhost` binds `[::1]` only (tailscale's proxy to `127.0.0.1` answers 502)
and Next's default binds every interface; use `vite --host 127.0.0.1` and
`next dev -H 127.0.0.1`. Vite then rejects the tailnet hostname with 403
"Blocked request" until `server.allowedHosts` lists `<box>.ts.net`
(`vite.config.js`: `export default { server: { allowedHosts: ['<box>.ts.net'] } }`);
Next served the page with no further config. A scheduled job's serve command
is held to the same rules: it must bind 127.0.0.1 only and answer 200 through
the tailnet name, or no preview is mapped ([SCHEDULES.md](SCHEDULES.md)).

Manual previews persist until `grave preview off <port>` and are recorded in
`$GRAVE_ROOT/config/previews` so doctor can tell them from orphaned mappings:
a mapping in the range that is neither a registered manual preview nor a
job's live preview fails doctor (re-run `grave preview <port>` to register one
made before this file existed, or `grave preview off <port>`). Job preview
ports belong to the scheduler; `grave preview` refuses them.

On macOS the dashboard may read containers from the active standard Docker CLI
context, but it creates no Docker listener or backing port. Any existing
container port remains its runtime's responsibility and must be loopback-only
before it is deliberately published over the tailnet.

T3 Connect (`grave t3 connect full`) adds **no listener**: the T3 server
opens an outbound `cloudflared` tunnel to upstream's relay. It widens the
box's reachability without touching this table — the invariant for it lives
in `grave doctor` (declared mode vs. link/tunnel state), and the trust trade
is documented in SECURITY.md.

Audit: `sudo ss -tlnp` and `sudo docker ps --format '{{.Names}} {{.Ports}}'`;
`grave preview list` for what's currently exposed, `grave agents jobs` for the
job ports.

The Discord remote (`grave discord`) adds **no listener** either: it dials
Discord's gateway outbound and runs `t3 thread` locally. Its invariants live
in `grave doctor`; the trust trade is in SECURITY.md.
