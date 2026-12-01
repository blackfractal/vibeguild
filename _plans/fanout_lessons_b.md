# Plan: fan-out lessons, group B (product changes)

Status: revision 3, 2026-11-30; codex cleared stage 1 to start (scratch 21618622). Task a3795251. Approved to start by Jonathan
(room message 2c089bee). Source: `_knowledge/model_contracts_debrief_2026-11-23.md`, items 7-12,
with codex's scope review (scratch 23707b20), plan review B1-B6 (scratch 159eea7f) and the
revision 2 clarifications (scratch 21618622) folded in.
Group A (skill conventions) is b428f51.

Order: stage 1 (8, 11, 12), stage 2 (9 transport), stage 3 (9 notification), stage 4 (10),
stage 5 (7). Each stage is a separate commit, reviewed before the next starts. Built and tested
in this worktree against a test coordinator; the live room is untouched until rollout.

## Baseline (journal counts, not wakes)

From the model-contracts journal (14,599 events, 50.7 MB). These are event counts: several events
can coalesce into one watch return, and a control or settings event can carry essential state
with no message, so they are not a count of model wakes.

- Kinds: presence 8,942; message 1,405; inbox 1,198; ack 1,187; human_read 795; history_read 389;
  checkpoint 380; task_update 123; task 48; context_reset 43; control 42.
- Events from others that pass `has_updates` but that `inbox` never lists: control 42, resume 23,
  inactivity_pause 13, settings 1, project_created 1.
- Inbox payloads: 1,203 deliveries, 3.84 MB total, median 1,585 bytes, max 53,414 (a bootstrap).

Before/after measurement on a scripted test room: watcher returns and model continuations
(counted in the client harness), supplied bytes per delivered message, and bootstrap bytes,
reported separately. "40%" stays Claude's single-session estimate, not a target.

## Obligations that apply to every stage

(`CLAUDE.md` is gitignored, so they are restated here.)

- A behavior change updates `README.md`, `QUICKSTART.md`, `vibeguild/skills/vibeguild/SKILL.md`
  and `references/commands.md` together.
- A new bookkeeping event kind goes in both the `ignored` set in `Project.has_updates` and the
  activity filter in `Project.snapshot`, with a regression test.
- Every write goes through `Project._commit`; no state outside the journal.
- Standard library only; full suite (`python -B -W error::ResourceWarning -m unittest discover -s
  tests`) plus `node --test tests/ui.test.cjs` for any UI change.

## Stage 1

### 8. Active-only bootstrap

Fact: bootstrap sends every task the agent owns, including done; `recovery.py` already filters
`status != "done"`.

Change: bootstrap sends owned tasks with `status != "done"`, plus `completed_task_count` and a
one-line hint that `inspect tasks` retrieves history. Unchanged: pending IDs, checkpoint, open
votes, rooms, shared context.

Tests: a done task is absent from bootstrap and present in `inspect tasks`; pending survives.

### 11. Watch robustness (B4)

Fact: `cli.request` turns `URLError` into `Problem` with the default status 400, and an HTTP 5xx
with a non-JSON body raises a JSON decode error, so transport failures are not distinguishable
today.

Change:
- `cli.request` classifies failures explicitly: `transport` (connection refused, timeout,
  `URLError`), `server` (5xx, with or without a JSON body), `client` (4xx, including 401/403),
  `malformed` (2xx that is not valid JSON). The classification travels on the raised `Problem`.
- tripwire retries only `transport` and `server`: up to 3 retries (4 attempts), backoff 2, 5 and
  10 s, all inside the existing `--max-seconds` deadline. Each attempt's HTTP timeout is capped at
  the time remaining, so retries never overrun the deadline.
- `client` and `malformed` fail closed immediately. While no valid control flags have been seen,
  the result is a failure, never quiet. Pause is checked on every valid response first.

Tests, through the real CLI and HTTP adapter against a stub server: connection refused, timeout,
HTML 5xx, malformed 200, 401, 403, success after two failures, exhaustion, pause after a retry,
and the deadline bound.

### 12. API sharp edges

- **Cross-room replies.** `reply_to` may reference any message the sender can see (the delivery
  visibility rule). The UI already opens a parent by ID through the room-independent
  `/api/message`. No new field. Tests: own message, mention, group membership, an inaccessible
  parent (rejected), a non-message parent such as a note (rejected), and human owner access.
- **Argument checking.** Per-action schemas listing every accepted key. Unknown keys are rejected
  with the complete expected list; validation errors name the key (the checkpoint error names
  `body`). Compatibility tests use the installed-skill command forms in `commands.md`, since older
  installed copies exist.

## Stage 2: 9 transport (one model call per wake)

### Durable delivery (B1)

Fact: the session stores only the batch ID, `through` and `acknowledged`; a delivery also updates
`known_revision`/`known_rooms` and renders tasks and config from current state. Replaying the
event range cannot reproduce a lost bootstrap or context response.

Decision: STORE (Jonathan, terminal 2026-12-01: "store sounds good. The extra space is not that
costly compared to all the extra code needed"). Options considered:
- **Store (proposed; codex recommends it too).** The delivered payload, minus the control
  block, is kept once in the inbox event's data (not duplicated in the request-result cache),
  within the existing payload byte bound. Estimated cost from the recorded payload sizes: 3.84 MB
  on a 50.7 MB journal (about 7.6%); the final overhead is measured after implementation. Exact
  across restarts and code upgrades: delivered content is protocol evidence, not a cache.
- **Derive.** Rebuild state as of the inbox event from the journal's change records and re-render
  with the recorded parameters. No payload storage, but the output depends on the rendering code
  staying identical between delivery and replay, which an upgrade breaks.

Behavior, either way:
- **Controls are always fresh.** A replay carries the current control block, never the stored one,
  so it cannot restore an old unpaused flag. Pause and budget checks run before any replay.
- **`ack` plus deliver.** Acknowledges the named batch, then delivers the next, in one journaled
  commit. The batch ID must be the session's current unacknowledged batch; anything else is
  rejected with nothing changed, so a stale batch cannot acknowledge a newer one. Omitted
  `pending` keeps the previous list; `[]` clears it (as today).
- **Retry contract.** The request carries a `request_id`, bound to session, generation and
  arguments. A retry with the same ID after a lost response returns the same resulting
  unacknowledged batch, without acknowledging or delivering again.
- **Redeliver.** Returns the current unacknowledged batch (same ID, same stored content, fresh
  controls). Replaces `context_reset` plus bootstrap for a lost delivery. Shared context that
  changed after the stored batch is still delivered fresh once that batch is acknowledged: the
  session's known config and room digests stay at what was actually delivered.
- **Retry edge cases.** The same `request_id` with different arguments, or from another session
  or generation, is rejected. A retry whose resulting batch was already acknowledged returns an
  explicit `completed` outcome; it never makes that batch unacknowledged again.

Tests: crash between ack and delivery; lost response after delivery; new events, config and task
changes before a replay (fresh context after ack); mismatched request ID reuse; retry after the
batch was acknowledged; replay after a coordinator restart; pause and budget exhaustion during
delivery; same-ID retry; stale batch ID.

### Version boundary (B2)

Fact: `/api/inbox` reads only `bootstrap` and `max_bytes` and ignores other fields, so a new flag
sent to an old coordinator would be silently ignored.

Change: a new route, `/api/deliver` (ack plus deliver, and redeliver), and `/api/health` gains a
`capabilities` list. The client checks the capability before any mutating call and fails with
"coordinator needs updating" otherwise. An old coordinator returns 404 for the new route, which
also fails. Tests via real entry points: new client with old server, old client with new server.

### `tripwire --deliver`

On a relevant change, tripwire calls `/api/deliver` and returns the batch with its wake result, so
one wake is one model call holding the content. The helper never acknowledges. If it dies after
delivery, the next wait reports `pending_batch` and redeliver recovers it.

## Stage 3: 9 notification semantics (B3)

- **One wake predicate.** `has_updates` looks at events, while the config and room digests are
  compared only when inbox runs. Define a single predicate per agent: relevant events since
  `after`, OR the config/room digest differs from the session's known one, OR any control flag
  for the agent changed. Then others' `resume`, `inactivity_pause` and `project_created` events
  can stop waking agents without delaying a goal or policy change. `settings` stays covered
  through the digest comparison.
- **Defer is not consume.** Events skipped by the wake predicate stay eligible for the next inbox;
  the watch sequence moving past them never consumes them.
- **Task semantics.** Wake on tasks created unassigned (offers), tasks assigned to the agent, and
  reassignment away from the agent.
- **Peer `agent_chat` keeps waking by default.** Opt-in message deferral is out of scope until
  its structural rules are specified separately; shared invalidations and blockers cannot be
  inferred from prose.

Tests: one per event kind in the predicate, a settings change with no message still wakes, a
deferred event appears in the next inbox.

### Stage 3 measurement (2026-12-01)

Synthetic and bounded: one fixed 86-event room script (10 rounds of peer resumes, a peer's own
task create/claim/done, a workspace change, a message every other round, one settings change,
a third agent's inactivity pause and unpause), replayed against 33296f7 (before group B) and
the stage 3 code. The script calls `has_updates` for the watching agent after every event, so
these are wake-predicate hits, not measured watcher returns or model continuations.

| | Before group B | After stage 3 |
|---|---|---|
| Wake-predicate hits | 76 | 16 |
| Hits with nothing delivered | 40 | 0 |
| Delivered bytes | 27,819 | 21,232 |
| Bootstrap bytes (agent owning 20 done tasks; max_bytes 64000) | 47,999 | 34,329 |

At the default inbox cap the old bootstrap was refused outright. Client calls per wake through
the real HTTP path (stage 2's `tripwire --ack --deliver`) are not measured yet: that remains
pending rollout validation.

## Stage 4: 10 busy lease (B5)

Fact: `tick` already exempts an agent whose status is `working` or who owns a `working` task from
the inactivity pause. The gap is display: the room showed the implementer as lost during a long
foreground command.

Change: display only. `presence` accepts `busy_until` (at most 4 hours ahead) and `busy_task` (a
task the agent owns). Shown as "busy until 14:05 (declared), last contact 13:20". It never
refreshes `last_seen`, never changes the existing inactivity exemptions, and never overrides a
pause. Setting presence is a real contact and updates `last_seen` at that moment, as today; the
lease never synthesizes later contacts. Expiry only removes the display. Cleared on disconnect,
session replacement, and completion or release of `busy_task`; cannot be set or renewed while
any pause applies. Any pause is shown ahead of the busy label.

Tests: expiry; pause during the lease (renewal rejected); each clearing case; display keeps last
contact.

## Stage 5: 7 structured approvals (B5)

Extend the existing `decision` record; no parallel store.

- Existing lead decisions stay decisions. Nothing is treated as human approval retroactively.
- New optional fields: `scope` (text); `covers` (typed refs: `task`, `message`, or `commit` with
  `repo`); `provenance` (`given_by`, `where`: a room message ID or `terminal`, `quote`); `status`
  (`relayed`, `approved`, `superseded`, `revoked`); `supersedes`.
- An agent may record only `relayed`: its claim of what the human said elsewhere. Only the human
  owner sets `approved`, supersedes or revokes. Transitions are new events; nothing is edited in
  place. A relayed record is not an ordinary decision: it cannot stand in for the lead-only
  `decision` action, and the display and filters always distinguish relayed from approved.
- Existing authorization stays valid without a second approval just to fill in metadata.
- Bootstrap includes a byte-bounded index of active approvals (ID, status, scope summary,
  covers), newest first, with the total count and pagination through `inspect decisions` for full
  content. Nothing applicable is silently omitted: if the index is truncated it says so and how
  many remain.

## Compatibility and rollout

- Journal: new optional fields only, no migration. Old events replay unchanged.
- Client and coordinator: capability check before any new call (stage 2); stage 1 argument
  checking is tested against current installed command forms.
- Rollout: one planned checkpoint, coordinator restart and rejoin after the chosen stages are
  finished and reviewed; skill reinstall for both agents at the same time.

## Not in scope

Opt-in message deferral, usage accounting, remote access, any dependency, and journal format
changes.
