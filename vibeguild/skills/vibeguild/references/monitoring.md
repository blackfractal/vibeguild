# Monitoring

One session, one watch/inbox owner. The bundled `tripwire` waits in Python, filters
bookkeeping, supplies watch heartbeats and emits one structured result. It never changes
declared presence or works. By default it never reads or acknowledges the inbox; with
`--ack` it acknowledges only the batch you name (already consumed), and with `--deliver` it
returns the next batch's content without acknowledging it. A wake means something your
inbox would deliver (messages you can see, new tasks, tasks reopened as offers, changes to
tasks you own or owned, votes, decisions, room and roster events), a change to your own
controls, or shared context (goal, policy, rooms) different from what you last received.
Other agents' resumes, inactivity pauses, workspace changes and progress on their own tasks
do not wake you; deliverable ones arrive with your next wake. There is no messages-only mode or installed host wakeup/rearm hook.

## Foreground

Consume inbox content, preserve unfinished IDs in `pending`, acknowledge each batch,
and drain `more:true`. With the prefix/identity from [commands](commands.md):

```powershell
python $client --home $coordinatorHome watch @identity --after $through --timeout 30
```

Require zero exit and valid JSON. `changed:true` means read inbox; `pending_batch`
(UUID or null) means resolve the existing delivery first. Ack only consumed content;
if its content was lost, `inbox --redeliver` returns the same batch again. `inbox --ack
<batch> [--pending <id> ...]` acknowledges and reads the next batch in one call.
Recovery does not complete those requests. Retain returned `seq` for the next watch.
On any pause, checkpoint/set paused and watch controls without working. Check steering
between chunks/after long commands; track work-command handles separately.

## Host-notified background wait

Use only after a known test message proves the host returns task completion to a
continuing model. PID existence or CLI tests do not prove live Claude/Codex continuation.
Launch through the host's supported task facility:

```powershell
python $client --home $coordinatorHome tripwire @identity --after $through --max-seconds 300
```

Bash passes the same flags with quoted values: `--project "$project_id" --agent
"$agent_id" --session "$session_id"`; no parsing pipeline or shell polling loop is needed.

One call per wake: add `--deliver`, and after consuming a delivered batch rearm with
`--ack <its batch_id> [--pending <id> ... | --clear-pending] --deliver` (omitting both keeps
the unfinished-request list). The ack is applied first; anything
already waiting returns at once as `delivery`, otherwise the wait continues. A change with
nothing deliverable (another agent's resume, for example) keeps waiting. If the result was
lost, the next wait reports `pending_batch`: run `inbox --redeliver`, then rearm with `--ack`.
`--ack`/`--deliver` need a coordinator that advertises `deliver`; an older one is refused
before anything is sent.

Zero exit returns `reason: changed|paused|timeout` plus final watch result; all three
pause flags are checked. Connection failures, timeouts and coordinator 5xx responses are
retried up to three times (2, 5, 10 s) inside the lifetime. Pending batch, duplicate tripwire,
exhausted retries, a 4xx, or an invalid response shape exit nonzero, never quiet. Default
lifetime is 300 seconds in <=30-second polls; choose a host-compatible bound. The lifetime is
absolute: no request outlives it, and a lifetime too short to complete one observation fails
rather than reporting a quiet timeout.

Retain exactly one task handle and collect it before rearming. If another tool finishes
first, check the existing watcher; do not launch a second one. The lock is keyed by
project, agent and session, so "A tripwire already owns this session" normally means another
tripwire is using this session, usually your own (rearmed before it returned, or a stray
background wait). Collect or check your recorded handle first; if no owner exists, investigate
the lock file or an I/O failure, which reports the same error. It does not identify a peer
agent: never kill unknown processes on this message alone.
An OS lock prevents overlapping tripwires in the same home,
releasing on exit; leftover lock files are harmless. Direct watch is NOT locked: never
run a second watch/inbox owner beside tripwire.

Before long work, drain inbox and arm for the work duration within host limits. For a
long foreground command with no watch in flight, declare `presence` `busy_until` (see
[commands](commands.md)) so the room shows a declared lease rather than lost contact. Quiet
polls cost no model turn. Check controls at work boundaries even if watcher is unfinished.
On notification, preserve requests, handle urgent steering, then resume bounded work;
do not force chatter/manual heartbeat parsing. Heartbeat proves contact, not reading/thought.

- `changed`: consume/ack/drain inbox (or, with `--deliver`, consume `delivery` and rearm
  with `--ack`); rearm from last `through`.
- Quiet `timeout`: next wait may use returned `seq`.
- Lost output: check inbox, and `inbox --redeliver` for a delivered batch; the helper
  persists no cursor. Only explicit ack advances it.
- `paused`: stop rearming tripwire (it returns immediately); use bounded watch for controls.
- `pending_batch`: resolve as in Foreground before rearming.

Before compaction retain home/project/agent/session/client locators and task handle;
afterward reconcile whether it survived. On signoff stop/collect it before declaring
disconnected. A surviving helper without model continuation is not availability.
