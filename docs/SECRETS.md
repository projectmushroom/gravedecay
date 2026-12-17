# Secrets & MCP wiring for agent CLIs

The pattern that gives **both** T3 connectors (Claude Code and Codex) the same
integration credentials, headlessly, with the key stored in exactly one file.

## The pattern

1. **One env file per integration**, mode 600:

   ```sh
   printf 'LINEAR_API_KEY=lin_api_...\n' > $GRAVE_ROOT/config/secrets/linear.env
   chmod 600 $GRAVE_ROOT/config/secrets/linear.env
   ```

2. **Feed it to T3-spawned sessions.** The shipped t3code.service already
   loads `$GRAVE_ROOT/config/secrets/t3.env`; either put vars there, or add a
   drop-in per integration:

   ```ini
   # /etc/systemd/system/t3code.service.d/linear.conf
   [Service]
   EnvironmentFile=-/srv/dev/config/secrets/linear.env
   ```

   Then `sudo systemctl daemon-reload && sudo systemctl restart t3code`.

3. **Feed it to interactive/tmux shells** — add an env-file loader to your
   shell config (fish example):

   ```fish
   # ~/.config/fish/conf.d/gravedecay-secrets.fish
   for envfile in /srv/dev/config/secrets/*.env
       test -r $envfile; and for line in (string match -rv '^\s*(#|$)' < $envfile)
           set -gx (string split -m1 = $line)
       end
   end
   ```

4. **Register the MCP server in both CLIs**, referencing the env var so the
   key is never copied into their config files:

   ```sh
   claude mcp add --transport http --scope user linear https://mcp.linear.app/mcp \
     --header 'Authorization: Bearer ${LINEAR_API_KEY}'
   codex mcp add linear --url https://mcp.linear.app/mcp \
     --bearer-token-env-var LINEAR_API_KEY
   ```

5. **Verify with a live call from each CLI** (don't trust "configured"):

   ```sh
   claude mcp list                 # expect: linear ... ✓ Connected
   codex exec --skip-git-repo-check \
     'Use the linear MCP get_user tool; reply with just the name.'
   ```

## Why API keys, not OAuth

The box is headless: MCP OAuth flows want a browser with a localhost callback
*on the box*. Most serious MCP providers (Linear, GitHub, Sentry, …) accept
`Authorization: Bearer <api key>` — prefer that. Rotate by editing the one
env file and restarting t3code.

## Multi-user workspaces

Never reuse the appliance owner's integration environment in a developer
unit. Use `grave integrations linear-set <workspace>` and paste the key on
stdin; it switches to the workspace Unix user and atomically writes only that
workspace's `config/secrets/linear.env` (600,
owned by its Unix user), registers Linear in that user's Claude and Codex
configuration using `${LINEAR_API_KEY}`, and restarts only that workspace.
`grave integrations status <workspace>` reports configured/onboarding without
printing a value. `linear-logout` deletes the secret and MCP entries under the
same Unix identity. Neither operation opens personal credential paths as root.
Writes reject symlinks, hardlinks, nonregular files, and unsafe directory paths.

For a single-owner Linux dashboard, see [T3 activity renewal](CLIENTS.md).
The optional `T3_ACTIVITY_AUTO_RENEW=1` and managed `T3_ACTIVITY_EXPIRES_AT`
belong only in the appliance owner's local activity file. Omit both from
workspace credentials.

Workspace services load personal credentials through `workspace-env.py` **after**
systemd switches to `grave-<slug>`. PID 1 never reads a workspace-owned
`EnvironmentFile`. T3 and terminal accept only `LINEAR_API_KEY`; the dashboard
accepts only `T3_ACTIVITY_URL`, `T3_ACTIVITY_TOKEN`, `T3_ACTIVITY_ENVIRONMENT`,
and `T3_ACTIVITY_ENVIRONMENT_ID` from `config/secrets/t3-activity.env`.
Files must be private (600), regular, singly linked, and owned by that workspace;
the secrets directory must be private (700). No path component may be a symlink.
Blank lines, comments, and simple quoted values are supported; shell expansion,
duplicate or additional assignments, incomplete files, and files over 8 KiB
are rejected. Missing files mean the integration is not configured. Unsafe
files prevent that service from starting and produce a redacted journal error.

Re-run `raise.sh` to install the loader, replace the three workspace unit
templates, and restart enabled workspaces. Existing valid personal files stay
in place. Remove any custom drop-in that still adds a workspace-owned
`EnvironmentFile`; doctor flags it even if the service is stopped. `grave users
doctor` (also called by `grave doctor`) checks the effective unit sources,
loader, personal files as their Unix user, and ownership/path invariants for
manager-read service configuration and provider entitlement references.

GitHub authentication likewise runs with the workspace HOME: `github-login`,
`github-logout --user <login>`, and ordinary `gh auth status` can never fall
back to the appliance owner's `~/.config/gh`. Per-workspace dashboard and T3
processes provide cache isolation through separate processes, HOME/XDG paths,
and integration environments.

## Digger logins

Each `separate-login` and `dedicated` digger ([DIGGERS.md](DIGGERS.md)) has
its own provider credential store, and it is exactly that: a credential store.

- `separate-login`: `$GRAVE_ROOT/config/diggers/<name>/codex/` (`auth.json`)
  or `…/claude/` (`.credentials.json`), 0700, the owner's.
- `dedicated`: `$GRAVE_ROOT/diggers/<name>/.codex/` or `…/.claude/`, inside the
  digger user's 0700 HOME; root does not read them and the owner cannot.

Nightly backups leave both out unless you run `grave backup --include-secrets`
(dedicated HOMES are never in the platform archive). Restoring a digger
therefore means logging it in again, which is the point: a backup must not be
a second copy of a client-paid seat. Rotate or revoke with the provider (sign
out the device or delete the API key), then `grave digger login <name>`; for a
lost box, revoke first. `grave digger status` prints only `loggedIn`, never
the account or a token. An API key given to `grave digger login --api-key` is
read without echo and passed on stdin, never as an argument or into the
definition. Keep secrets out of `DIGGER.md` and `digger.json`: both are
instructions and policy, and the Codex compile passes `DIGGER.md` as an
argument.

A digger's Slack tokens (`SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN`) live in
`secrets/slack.env` under the identity that serves it, 0600:
`$GRAVE_ROOT/diggers/<name>/secrets/slack.env` for `dedicated`, written as the
digger through root; `$GRAVE_ROOT/config/diggers/<name>/secrets/slack.env`
for the owner tiers. `grave digger slack-set <name>` reads them without echo
or from stdin, never from argv; the loop reads them at start and passes them
to no provider or unit environment (doctor checks the unit). Backups follow
the same rule as logins. `slack-logout` deletes the file; revoke the tokens in
the Slack app settings as well.

The Discord remote's bot token lives in `config/secrets/discord-token` (0600,
no `.env` suffix, so no shell loads it). `grave discord token` reads it
without echo or from stdin; the loop reads the file at connect and passes it
to no unit or child environment. `grave discord logout` deletes it; reset it
in the Developer Portal as well ([DISCORD.md](DISCORD.md)).

## Shared coding provider

Multi-user v1 supports administrator-managed API-key authentication only:
`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or both. Pipe the assignments to
`grave provider set`; the only credential copy is the root-owned mode-600
`$GRAVE_ROOT/config/secrets/provider.env`. An entitled workspace gets a
root-created reference under `config/workspace-services/` consumed by systemd
before it drops to `grave-<slug>`. That directory is mode 700 and not writable
by workspace users, so a revoked reference cannot be recreated by its user.
Use `grave provider grant|revoke <workspace>` to change entitlement. Revocation
removes the reference and restarts that T3 unit, terminating existing provider
processes so a new session cannot inherit the key.

This is administrative sharing, not credential confidentiality from an
entitled developer. Agent processes receive a directly usable API key in their
environment; a developer who controls those processes can extract and reuse
it. The key is absent from registry/API/status output, generated unit text,
process arguments, normal logs, and default backups. A future compatible local
provider proxy with per-workspace tokens would strengthen this boundary.
Every T3/provider process receives `GRAVE_WORKSPACE_ID`; systemd journal unit
names also contain the workspace slug. These attribute sessions operationally.
Provider-side usage attribution is available only when that provider/CLI
supports forwarding custom metadata; the supported v1 CLIs currently do not.
