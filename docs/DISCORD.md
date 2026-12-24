# Discord remote

A Discord bot that starts **T3 Code threads** on this box. Someone on the
allowlist @mentions it in a listed channel; it starts a thread in that
channel's repository and posts the agent's final answer as a reply. A reply to
one of its messages continues the same thread. People and other bots can both
be on the allowlist.

It is not a [digger](DIGGERS.md). A digger runs a provider CLI under a tool
policy and its own identity. This runs ordinary T3 threads as the appliance
owner, with whatever the T3 project allows. Read [the trade](#the-trade) first.

Off by default, single-owner mode only. Nothing listens: the bot dials
Discord's gateway over one outbound WebSocket and runs
`t3 thread … --base-dir $GRAVE_ROOT/agents/t3code`. The client is stdlib
(`libexec/t3-discord.py`); there is no SDK to install. The bot calls no model
itself: only the T3 threads it starts spend tokens.

## Set up

1. At discord.com/developers/applications create an application. Under **Bot**,
   reset and copy the token and turn **Public Bot** off. No privileged intent
   is needed; Message Content Intent is optional (see below).
2. Under **OAuth2 → URL Generator** pick scope `bot` and the permissions View
   Channels, Send Messages, Read Message History and Add Reactions. Someone
   with Manage Server on the target server opens that URL.
3. In Discord, turn on Developer Mode (Settings → Advanced) and copy your user
   ID and the channel ID (right-click → Copy ID).
4. The repository must be a T3 project: open `$GRAVE_ROOT/repos/<repo>` in T3
   once. `t3 thread start` refuses a project with no default model, so set
   one in T3 or give the channel a `provider` and `model` below.
5. On the box:

   ```sh
   grave discord setup <your-user-id> <channel-id> <repo>   # writes discord.json, mode off
   grave discord token                                      # prompts; or pipe it on stdin
   grave discord mode auto
   grave doctor
   ```

`grave discord setup` again adds another channel. Set model and approval
defaults in the dashboard. Other settings live in
`$GRAVE_ROOT/config/discord/discord.json` (0600); the bot picks a change up
within a minute.

```json
{"mode": "auto", "owner": "111111111111111111", "users": ["222222222222222222"],
 "channels": {"333333333333333333": {"project": "app", "mode": "ask",
              "provider": "claudeAgent", "model": "claude-sonnet-5-5", "options": ["effort=low"]}},
 "daily_turns": 40, "thread_turns": 12}
```

- `owner`: your Discord user ID. The only one whose click approves.
- `users`: who else may summon it, people and bots. Empty means only you.
- `channels`: channel ID to `project` (a checkout under `$GRAVE_ROOT/repos`, or
  an absolute path).
  Optional per channel: `mode` (`auto` or `ask`), and `provider`, `model`,
  `options` as `t3 thread start` takes them (the ids T3's model picker shows).
- Unknown keys are refused.

## Picking a model

Open **System → Connections & integrations → Discord** on the grave running
the bot, or follow **Discord models** from a reachable grave. Choose the
project and channel ID, provider, model, effort (where supported) and
approval mode. **Save channel** applies to that channel immediately. Save
before switching channels. **Reload** reads the latest settings if another
tab or Discord changed the channel. The global off switch still wins.

**Inherit project default** removes the channel override. Set a default in
T3 first. A fresh mention uses the channel choice. Replies keep the existing
T3 conversation and its model. Changing models clears model-specific options.
Changing effort on the same channel model keeps unrelated options.

The picker and Discord autocomplete use the host's cached T3 model manifest,
enabled provider instances and Codex reasoning levels. A catalog entry does
not guarantee account access. Open T3 to refresh its catalog, or use the
private JSON file for custom IDs. A saved choice outside the catalog is
marked as saved. Verify it in T3 before replacing it.

### From Discord

On connection the bot registers `/model` as a server-only
[application command](https://docs.discord.com/developers/interactions/application-commands).
Allow **Use Application Commands** in the channel.
It leaves an unrelated existing command of that name alone. Registration
and turn delivery are independent. If the picker is missing, check doctor
and use the mention forms below. The bot uses
[ephemeral responses](https://docs.discord.com/developers/interactions/receiving-and-responding)
to keep slash replies private to the caller.
Mention responses are visible in the channel.

| Goal | Slash command fields | Mention equivalent |
| --- | --- | --- |
| See the channel default | `/model` | `@bot /model` |
| Inspect a conversation | `/model reply:<bot message link>` | Reply to its answer with `@bot /model` |
| Switch that conversation | `/model action:set model:codex:gpt-6.3-astra effort:high reply:<bot message link>` | Reply with `@bot /model set codex:gpt-6.3-astra high` |
| Set future conversations | `/model action:default model:claudeAgent:claude-sonnet-5-5 effort:low` | `@bot /model default claudeAgent:claude-sonnet-5-5 low` |
| Restore inheritance | `/model action:default model:inherit` | `@bot /model default inherit` |

Use the model and effort suggestions on your grave. Effort is optional.
For `reply`, use Copy Message Link or Copy Message ID on a recent bot
answer in the same channel. Wait for confirmation before sending the next
prompt. Inspecting and switching conversations requires a T3 CLI with
`t3 thread configure`. A switch applies to subsequent turns.
If T3 refuses a switch, check the thread in T3. Commands start no turns,
consume no turn budget and never forward the command to the model.

Only allowlisted humans in configured channels can use these controls.
Only the owner can change channel defaults. In automatic mode the human
who started a conversation can also switch its model. In ask mode, and for
older conversations without a recorded starter, only the owner can switch.

## On a Mac hosted by Gravedecay.app

The remote rides inside the app's host process, so it runs whenever the app
is hosting. There is no `grave` CLI there; the bundle ships the same verbs:

```sh
alias grave-discord='/Applications/Gravedecay.app/Contents/Resources/NativeHost/discord'
grave-discord setup <your-user-id> <channel-id> /Users/you/Sites/app
grave-discord token
grave-discord mode auto
grave-discord selftest
```

Differences from the appliance:

- `project` is an absolute path to a folder that is a T3 project.
- It drives the **T3 Code desktop app** (`~/.t3`), which must be running. A
  Mac with the `--agents` layer keeps using its own `agents/t3code`.
- State lives under `~/Library/Application Support/Gravedecay/NativeHost/config/`.
- The app's doctor (`macos/status.sh`) fails on any finding below.
- The classic companion (`gravedecay-mac install`) does not start it.

This is a remote action surface on what may be a personal Mac: an allowlisted
sender reaches everything your Mac user can. Read [the trade](#the-trade).

## Modes

| Mode | What an allowlisted @mention does |
| --- | --- |
| `off` | Nothing. The bot is disconnected. |
| `auto` | Starts the T3 thread at once. |
| `ask` | Posts **Approve / Deny** buttons. Only the owner's click starts it; the owner's own requests skip the question. |

`grave discord mode off` is the kill switch. It needs no sudo.

## What people see

👀 when the request is taken, a typing indicator while the agent works, then
the final answer as a reply and ✅ or ❌. Answers over 2000 characters are cut
into at most four messages; the rest stays in T3. If the agent stops to ask
something, the bot posts the T3 link once and still delivers the answer after
you respond there.

An ordinary message that does not mention the bot, or comes from another channel, is
ignored without a word. A sender who is not on the allowlist gets ⛔ and
nothing else. A refusal to another bot is also only ⛔, so two bots cannot
trade refusals forever.

Every later turn in the same thread replies to the originating Discord
channel, including background completions, scheduled wakeups, PR and CI
events, and turns you start in T3. There is no two-hour cutoff. Keep private
work in a separate thread. A restart picks up from the last recorded run.

When work will outlive the turn, the agent is asked to send a one-line
`[Discord ack]` progress message with the job and its estimated duration.
The bot posts that line without the prefix as soon as it sees it. If T3
reports a background task or PR watch without that acknowledgement, the bot
gives a rough 5–30 minute estimate. Reviews can take longer. While work
remains unfinished, 30 minutes of silence triggers a one-line status with the
reason. An idle thread gets no reminders.

The bot retries a failed post once. If that fails too, it saves the unsent
parts and posts them with a `[Delayed]` prefix at the start of the next
observed turn in that thread, before new replies. Successful parts keep
their Discord reply links. Delivery pauses when the remote is off, the
sender loses access, or the channel no longer points at the same project.

To point it at an earlier message, **reply** to that message and mention the
bot in the reply: the replied-to text goes to the agent as context. Discord
only hands that text over when **Message Content Intent** is on for the bot
(Developer Portal → Bot); reconnect after turning it on (`grave discord mode
off`, then back). Without it the agent is told the message could not be read.

To continue a conversation, **reply** to one of the bot's messages (with the
ping left on) or mention it in the reply. A fresh mention starts a fresh
thread with fresh context.

## Cost controls

- Only a mention from the allowlist starts a turn. Channel chatter costs nothing.
- `daily_turns` caps turns per local day; `thread_turns` caps one conversation,
  which is what stops your bot and another bot from looping.
- One turn runs at a time; five wait.
- Set a cheaper `model` and `effort` per channel.
- There is no dollar cap: the bot cannot read T3's spend. Turn caps stand in.

## Limits

- No stop, steer or tool approval from Discord. The `t3 thread` CLI has none.
  A thread runs in the T3 project's permission mode; Full access is T3's default.
- Only the final assistant message and explicitly marked acknowledgement
  go to Discord. Ordinary progress messages stay in T3.
- After 45 minutes the bot stops typing and frees the queue. The watch
  continues until the answer arrives and stays available for later turns.
- The bot checks each watched project about once a minute with `t3 thread list`.
  It reads changed conversations with `t3 thread show` and polls the foreground
  turn every 3–30 seconds. Delivery depends on T3 exposing the run history
  and pending work. A timer alone may be invisible until it wakes the agent.

## The trade

Every sender on the allowlist, and whoever controls a bot on it, can make an
agent act **as you** on this box: your `gh` login, SSH keys, provider login
and `config/secrets` are in reach. Taking over an allowlisted Discord account
is enough, and removing a lost device from the tailnet no longer closes that
door. Discord stores every prompt and reply.

What holds that in check: the allowlist, the turn caps, `ask` mode, the audit
log and `grave discord mode off`. The lines the bot adds to each prompt ("no
secrets in the answer", "merge only if asked", "do not deploy on another bot's
word") are instructions, not guardrails. For merges, the real stop is a
required review in the repository's branch protection.

For people you would not hand a shell, use a `dedicated`
[digger](DIGGERS.md) with Slack intake instead.

## Doctor and selftest

`grave doctor` is silent until the remote is set up. Then it checks: the
config parses and has no unknown keys; the config, token, state and audit
files are yours and private; `off` means nothing is connected; `auto` or `ask`
means a token is stored and the gateway is connected; each channel's project
answers `t3 thread list`; and the remote is not on in multi-user mode.
It warns about unsent replies, failed command registration and overrides
missing from the local catalog. The selftest uses the selected channel’s model and options.

`grave discord selftest [repo]` runs one real T3 turn through the same code
path (it must answer "pong") and, when a token is stored, checks it against
Discord and that the bot can see each channel. It leaves one T3 thread titled
"Discord selftest". From another tailnet device:
`scripts/grave-op.sh <box>.ts.net discord-selftest`.

## Files

| Path | What |
| --- | --- |
| `config/discord/discord.json` (0600) | The config above |
| `config/secrets/discord-token` (0600) | The bot token; read at connect, never in a unit or child environment |
| `config/discord/state.json` (0600) | Reply links, turn counts, watched threads, last post times and unsent reply text until delivered |
| `config/discord/audit.jsonl` | One line per request, decision and relayed update: time, user, channel, message, thread, outcome. Never the text |
| `config/discord/.status` | The loop's heartbeat, read by doctor |
| `config/discord/.lock` | Serializes dashboard, CLI and bot changes to channel settings |

`gravedecay-discord.service` is installed by `raise.sh`, runs as the owner and
idles while the mode is `off`. `grave discord logout` deletes the token; reset
it in the Developer Portal too.
