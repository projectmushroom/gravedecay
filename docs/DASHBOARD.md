# Dashboard layout

`/grave/` is the mobile PWA entry point. The compact header identifies the
current grave and opens Graveyard. **Work** and **System** stay at the bottom
on phones, above the safe area; larger screens keep navigation above the content.

## Work

The quick launcher shows T3 and Terminal when available, falling back to the
first available apps. **More apps** exposes the rest. Launcher visibility is
editable under **System → Dashboard preferences**. Apps remain in Work.

**Needs attention** links to requested reviews, failed CI runs, overnight runs
whose verdict is `checks-failed`, `provider-failed` or `unverified`, and failed
services reported by the available data sources. These are reported states,
not inferred agent liveness. Selecting a notice opens its section, including a
normally hidden widget, without changing saved visibility.

The default order is active work (T3, diggers and terminal sessions), work queue (PRs,
Linear and CI), repositories and usage, then recent activity (overnight reports,
session history and notification history). Active sections initially show up
to three records when present; **Show all** opens the full list. Empty active
sections start closed. End-session controls live beside terminal sessions.

Other sections start with a summary: counts, status, quota usage or latest
result. Tap the labelled section header to show details. Warning summaries
remain visible when details are closed. An unconnected Linear section offers
**Connect Linear** in its details.

Expansion is saved in browser storage per origin and dashboard path, so it is
specific to this device and grave/workspace. Refreshes update summaries without
reopening sections or reordering them. Explicit expansion choices survive
reload. The existing shared widget visibility and order are preserved; order
is applied within the new groups. The old stock ordering adopts the new default
without rewriting its settings file.

### Overnight report

One card per scheduled run, newest first ([SCHEDULES.md](SCHEDULES.md)). The
card leads with the runner's verdict (green `ready-for-review`, red
`checks-failed` and `provider-failed`, amber `unverified`), then the change
summary (commits, files, lines, uncommitted work left behind), each check with
its command, `source` (`owner` or the base commit), exit code and duration, an
amber **Test changes** line when the runner saw deleted, renamed or trimmed
tests, added skip/only/xfail markers, or a changed test script, CI, lockfile
or snapshot path (informational; it never moves the verdict), and the
estimated cost and, when the run's own Codex rollout reported one, a
line with the account-wide plan quota at the end of the run (windows
labelled by length, ChatGPT-plan sign-in only; the Usage panel shows the
same windows). A succeeded run with no check shows "No checks ran; nothing
verified the work." **Output** expands the provider's output tail with
**Transcript**, **Diff** and **Open worktree**. Diff opens the committed work
since the run's base commit (`/api/run-diff`, owner-gated like the transcript,
plain text, capped at 256 KiB, never cached); uncommitted work is only in the
worktree. Records written by an older runner show their lifecycle status in
place of a verdict.

## System

- **Health:** resource summary, services, Docker and diagnostics. Expand
  Diagnostics to run doctor or read journal errors from the past 24 hours.
- **Maintenance:** Updates & restart, followed by Development benchmark.
  Updates opens the release picker directly. Benchmark starts with the last
  score, workload and measurement date (or “Not run yet”). Expand for workload
  selection, timings and export. Progress and Stop remain visible during a run,
  including when details are closed. A score is a past synthetic measurement,
  not live capacity; see [BENCHMARK.md](BENCHMARK.md).
- **Configuration:** Connections & integrations, Notifications, Machine
  behavior and Dashboard preferences. Each opens one focused configuration
  view with Back and Save, keyboard focus containment, and a scope explanation.
  Existing immediate actions (pairing, boot mode, push enrollment, etc.) retain
  their immediate behavior. Back discards unsaved form changes.

The separate gear and duplicate settings update entry are removed. Pairing,
T3 Connect and provider authentication live in **Connections & integrations**.
On supported owner dashboards, **Discord** in the same view sets the
provider, model, reasoning effort and approval mode per configured channel.
Use **Save channel** before switching. The **Discord models** shortcut
opens `#discord-models` on the selected grave. See [Discord](DISCORD.md#picking-a-model)
for conversation overrides and setup.
Gaming, boot mode, auto-throttle and keepalive live in **Machine behavior**.
Launcher behavior, widget visibility/order and polling live in **Dashboard
preferences**. Push enrollment applies to this device; notification event and
relay preferences apply to the grave. Launcher and widget preferences remain
shared by the grave, unlike local expansion state.

The latest-release notice remains a shortcut to the same updater. Existing
`?tab=system` and `#t3-setup` links continue to work. Gaming mode retains System
configuration and updates so the grave can still be managed.

## The Gravekeeper

**Summon the Keeper** in the header opens a chat drawer (full screen on
phones) bound to the grave named in its header. Ask in plain words, or tap a
chip: *What's wrong?*, *Run doctor*, *Anything to update?*. A failed service or
container row offers **Ask the Keeper** with the prompt prefilled. Replies
stream in; tool activity (resources, logs, doctor) sits in collapsible rows and
the model's words render as plain text, never as markup or controls.

**Stop** cancels the running turn and says what was cut short; a doctor run the
Keeper had already started keeps going as its own operation. Closing the drawer
only detaches: the turn finishes on the grave and reopening resumes it, also
after a reload of the PWA. **Conversations** lists saved sessions; **New** starts
another. A missing or logged-out provider and a turn interrupted by a dashboard
restart are reported with the next step. Conversation identity is stored per
grave in this browser, so switching graves never carries a pending turn along.

**Memory** opens what the Keeper remembers on this grave: one short text you
can edit, **Save** or **Forget all**. Tell the Keeper "remember that…" and it
adds a dated line; it reads the whole text before every turn as owner notes.
A save that collides with a line the Keeper just added keeps your draft on
screen and asks you to reload before saving again. Secrets and permission
grants are refused.
Runner and limits: [API.md](API.md#gravekeeper-conversations),
[SECURITY.md](SECURITY.md#the-gravekeeper).

## Diggers

**Diggers**, under active work on the Work tab, lists each digger defined on
this grave (single-owner Linux only; the section is absent elsewhere). It shows
the tier, provider and repository, whether the digger is enabled, running,
paused (gaming mode or budget spent) and logged in, its queue depth, today's
turns and cost against its daily budget, its Slack connection and waiting
approvals when it has a Slack binding, and its last verdict. A budget-paused
row has **Resume budget** (`grave digger resume-budget`). **Conversations** on
a row lists that digger's saved conversations; an invalid definition shows its
error instead of a row.

**Summon** opens the Keeper's drawer bound to that digger (⛏️ and its name in
the header). Each drawer thread is one conversation: one checkout, the digger's
turns, then the result. The definition's `prompts` become chips; a `{field}` in
a template asks for each field before sending. A request that waits in the
inbox reads as queued, and as not running when the digger's unit is stopped.
**Stop** cancels the turn. When the digger ends its reply with the done marker,
or you press **Finish**, the runner commits, runs its checks and the drawer
shows the Overnight report's review card with a **Diff** link. As with the
Keeper, IDs are saved before each request, so closing the drawer or reloading
the PWA resumes the same conversation without re-sending. A finished
conversation's notification opens it through
`/grave/?tab=work&digger=<name>&conversation=<id>`. Lifecycle and records:
[DIGGERS.md](DIGGERS.md).

## Host and access differences

Portable workspaces label the second destination **Preferences** and retain
workspace integration/dashboard configuration without host telemetry, benchmark,
restart, notification or machine controls. macOS preserves its supported local
work and configuration controls. Public viewers see only the existing numeric
status page; private navigation, content and configuration stay hidden and API
authorization remains enforced by the server.

`grave doctor` checks that the installed dashboard includes mobile navigation,
configuration entry points, the Keeper drawer and the overnight review card
with its diff route, and separately verifies that the running process
serves the installed shell hash. Browser coverage exercises phone/tablet layouts,
expansion persistence, refresh stability, focused configuration, benchmark
progress, the overnight review card, portable workspaces and public access
transitions.

## Phone examples

Rendered at 390 × 844 with example work and benchmark data:

[Work](../assets/dashboard-mobile-work.png) ·
[Healthy System](../assets/dashboard-mobile-system.png) ·
[System with a failed service and running benchmark](../assets/dashboard-mobile-system-busy.png)
