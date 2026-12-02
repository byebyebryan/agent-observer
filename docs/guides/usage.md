# Codex usage

Usage-enabled builds have separate opt-in commands for current quota and
provider-reported daily token activity. Use them against an explicitly
selected existing Codex home. The quota cache is a separate local reader
surface. Session views, session collectors and Mesh routes use their own
interfaces.

## Read once

```sh
agent-observer usage --host-scope workstation --codex-home "$HOME/.codex"
agent-observer usage history --host-scope workstation --codex-home "$HOME/.codex"
agent-observer usage quota --host-scope workstation --codex-home "$HOME/.codex" --format json
agent-observer usage schema
```

Direct reads connect to an existing authenticated Codex daemon. They can make
provider requests, and Codex can perform its own normal credential refresh.
Observer issues only bounded read requests with conservative options. It
leaves login, account changes, reset consumption and daemon startup with
Codex. Use only a home you intend to query. The current source-local preview
handles ChatGPT auth. Unsupported modes, missing endpoints, identity changes
and unverifiable responses remain explicit.

Quota reports actual provider windows, percentages, durations and reset times
when present. The progress bar places quota used and time elapsed on the
same 0–100% scale. Green `#` shows usage within an even pace, light green
`=` shows unused room in the elapsed part of the window, and red `*` shows
usage beyond even pace. Dim `-` marks the rest of the scale. The text below
compares reported usage with elapsed time rounded down to a whole percentage.
The gap is the difference between those displayed percentages. Cached output
shows the sample age because the pace belongs to the reading and the reset
countdown reflects time left now. When window timing is unknown, the bar is
labeled **Usage only** and shows just the used portion. Set `--color never`
or `NO_COLOR=1` for plain quota text in a terminal. Piped output and JSON are
plain, and text uses `|` as its separator when stdout cannot encode `·`.

History lists only dates and token counts returned by Codex. An explicitly
returned zero is a measurement. Unreturned dates remain unknown, and the provider's bucket
calendar has no local timezone conversion. Each product has its own read and
result. Local request counts, cost estimates and actual charges require their
own inputs.

## Host the optional local cache

Use a private socket directory owned by your user with mode `0700`. Get the exact
source namespace from a qualified direct JSON quota result for this home. In an interactive terminal,
set `USAGE_NAMESPACE` to that result's `source.namespace` and run:

```sh
usage_dir=$(mktemp -d "$XDG_RUNTIME_DIR/observer-usage.XXXXXX")
agent-observer usage serve --host-scope workstation --codex-home "$HOME/.codex" \
  --namespace "$USAGE_NAMESPACE" --socket "$usage_dir/quota.sock" \
  --allow-provider-auth-refresh
```

Set the same socket and namespace in a second terminal and read:

```sh
agent-observer usage quota --host-scope workstation --socket "$usage_dir/quota.sock" \
  --namespace "$USAGE_NAMESPACE" --format json
```

Run one foreground owner for each home you want to monitor. It samples at a
15-minute minimum interval with jitter, backs off after failures and keeps
one in-memory snapshot. Reader traffic schedules no extra samples. Stop the
owner with Ctrl+C. Readers authenticate the local owner and match the
configured host, home namespace and UID. For an abandoned socket, use another
private directory. The cache and direct diagnostics have independent operator
entry points. A failed cached read ends with a reason code.

## Read and project the preview contract

The packaged [usage schema](../../agent_observer/contracts/usage-v1.schema.json)
defines the JSON envelope. The pure Python validator also enforces range,
calendar, identity and expiry constraints that the schema alone cannot express.
Use the JSON schema version and the exact configured source to admit a result.
Exit status zero indicates a current result, three is a partial, stale or
unavailable result, and two indicates bad command arguments.

A direct diagnostic may return a source-local `unverified` reading. A
consistent account-read bracket yields `bracketed`, or `workspace_matched`
when the quota response also matches the workspace reported by Codex. These
are source-local grades. The cache publishes qualified readings and suppresses
unverified values. A switch detected during a sample invalidates that result.
Between samples the cache reflects its last observation and its original
validity. A consumer authorized only for a specific provider principal requires
additional proof. Cross-home folding needs separate meter ownership evidence.

Local Python consumers can call `usage_runtime.read_local_quota(path, source=...)`
with an explicitly resolved source. A pure `usage_contract.project_window` call
returns remaining percentage, reset countdown when known and remaining local
validity for an exact source, bucket and slot. It suppresses unresolved
bindings. Keep source attribution separate from presentation. An Agent Plus
picker can use this as a bounded optional hint for a configured target. An RLCD
bridge can select one approved window, preserving the remaining validity when
projecting it for a device. Consumer fixtures verify these projections. Remote
publication, picker adoption and bridge or firmware adoption are independent
gates.

Validity uses Linux boottime and requires the same boot and time namespace.
The provider's reset time and a maximum observation lifetime of 30 minutes
each bound how long a quota reading stays current.
Copying a snapshot preserves its original deadline. A local wall-clock
discontinuity can revoke a reset-bearing window. The foreground owner latches
such withdrawals until a new observation. Local boottime belongs to the local
clock domain. A future remote or serial projection needs separately qualified
receiver-bound validity.
