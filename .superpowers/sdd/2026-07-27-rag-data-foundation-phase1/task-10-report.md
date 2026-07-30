# Task 10 implementation report — atomic detach events and current observation

## Scope and non-actions

This round replaces the impossible stable-quarantine-acceptance model with
`cleanup-report/v4`. It changes cleanup code, CLI behavior, tests, the operator README, and the
Task 10 plan/report only. It did not generate or execute a real cleanup plan, create a real
quarantine, move real movie/poster data, call GCP, or authorize deletion, recycling, ingestion,
or RAG readiness.

All filesystem execution tests use pytest temporary workspaces. The protected raw/generated,
Release, archive, Terraform, and GCP paths have zero working-tree diff.

## Historical event contract

Each target is fully revalidated against the immutable plan before its durable intent. The move
uses the existing exact-slot, same-volume, OS atomic no-replace rename. Immediately after the
syscall, execution verifies that the destination root device/inode equals the approved source
root and persists one immutable `detached_to_quarantine` event containing:

- exact approved source path and deterministic quarantine slot;
- plan SHA-256 and target content digest;
- quarantine-root device/inode;
- pre-move and post-move target-root device/inode;
- an executor interval bracketing the rename syscall.

The event is historical evidence that the exact original root was atomically renamed to the
exact slot. It does not claim that later source and slot reads form one atomic snapshot.

## Current observation and readiness boundary

After the event checkpoint, execution records a separate `current_observation` with
`atomic: false`, ordered start/end timestamps, all four source-root observations, and one
source/slot observation per event. Source recreation, slot/root replacement, content change,
missing state, unsafe state, or unreadable state never rewrites an event. It yields
`detached_with_drift` or an indeterminate blocking observation. Only a complete all-target,
no-drift result may be `detached` and produce CLI status 0.

Every report contains `rag_readiness: not_authorized`. Cleanup evidence, dirty paths, and
quarantine slots are not ingestion authority. A fresh post-cleanup inventory reconciled with
the Release manifest and canonical allowlist is required before any RAG readiness decision.
Deletion and recycling remain outside this contract.

## Recovery contract

Recovery is read-only. A crash after rename but before the event checkpoint may infer a missing
event only when the durable intent is valid, the exact original root identity is at the exact
reserved slot, and that original identity is not at the source. A different replacement at the
source is current drift, not historical-event failure. Both/neither/wrong-slot or unreadable
identity states are `conflict`. Recovery never uses a mutable current tree hash to decide whether
the rename occurred.

For inferred timing, the durable intent timestamp is the lower bound and the recovery observation
timestamp is the upper bound. The implementation does not fabricate an exact syscall time.

Round 8 closes a separate recovery-completeness defect: a valid event sequence is an ordered
prefix, but only an exact all-target prefix is terminal. A crash after the first event of a
four-target plan now returns `partial`, whether that event was already durable or inferred from an
active intent. The fresh observation remains attached and may independently say no drift, drift,
or indeterminate. A partial `detached_with_drift` execution journal therefore recovers as
`partial` while retaining its drift observation; a partial `failed` journal remains
`not_detached`, `partial`, or `conflict` according to its active-target identity state. Neither can
be elevated to terminal completion by observing only the already-recorded event slots.

The Round 8 review also reproduced a terminal-publication ordering defect. When the first event
observed drift, execution previously published `detached_with_drift` inside the release guard. If
the guard then failed on exit, execution appended and returned `failed`, but journal recovery
correctly refused to cross the earlier terminal line and hid the later failure. Execution now
retains the drift observation in memory, exits the guard, and only then publishes the single
terminal drift report. A guard-exit failure therefore appends a valid `failed` line after the last
`in_progress` observation, and restart recovery returns that failure without weakening the rule
that no checkpoint may follow a terminal status.

## Independent review findings and closure

The extra read-only contract review found four Critical issue groups and one Important issue.
Each was reproduced before the fix and now has a focused regression:

1. **Critical — journal history or active intent could be erased by a later schema-valid line.**
   Recovery now enforces immutable report fields, an exact monotonic event prefix, at most one new
   event per transition, full intent-to-event binding, and byte-identical active intent retention
   until its matching event or terminal failure. Tests:
   `test_cleanup_journal_cannot_erase_durable_detach_event_history` and
   `test_cleanup_journal_cannot_erase_durable_active_intent`.
2. **Critical — unreadable source identity was treated as absence and could create a false
   inferred event.** Identity lookup now distinguishes `matches`, `different`, `missing`, and
   `unreadable`; any unreadable source or slot is conflict. Test:
   `test_cleanup_recovery_unreadable_source_identity_cannot_infer_event`.
3. **Critical — an escaped/tampered slot could point outside the reserved quarantine.** Recovery
   now validates deterministic `NNNN/<target>` slots, no absolute/`..` paths, exact target order,
   source/directory containment, inventory size/SHA bindings, aggregate bytes, content digest,
   and target-root identity before any lookup. Test:
   `test_cleanup_recovery_rejects_escaped_slot_before_identity_lookup`.
4. **Critical — a partial journal could claim terminal `detached`.** Terminal `detached` now
   requires all planned events, no intent/active/failure fields, a complete one-to-one observation
   for every event and source root, and `no_drift_observed`. `detached_with_drift` remains a
   deliberately blocking partial outcome when execution stops at the first observed drift, but
   its observation must cover every recorded event and all source roots. Test:
   `test_cleanup_journal_rejects_incomplete_detached_terminal_claim`.
5. **Important — mixed-offset timestamps were compared lexically.** Event and observation
   intervals now parse aware ISO timestamps and compare actual instants. The journal transition
   also proves the event rename lower bound is not before the durable intent.

The journal additionally rejects events not fully bound to the intent, current plan, quarantine
root, pre/post identity, and time bound. Regression:
`test_cleanup_journal_rejects_event_not_fully_bound_to_intent_and_plan`.

## Removed model and retained safety controls

The provisional/stable acceptance records, held-tree acceptance descriptors, sequential final
proof loops, and source-absence acceptance helper were removed. Retained safety controls include
exact allowlists, complete pre-move target proof, no-reparse/canonical path checks, source and
quarantine parent locks, external-root/ancestor identity checks, no-replace rename, create-only
append-only journal, release guard, short-write recovery, and partial-failure truth.

## Verification evidence

- New v4 contract RED: `5 failed`; minimum event/observation implementation: `5 passed`.
- Round 8 partial-prefix RED: `2 failed`; minimal completeness gate: `2 passed`.
- Guard-exit ordering RED: `1 failed`; targeted recovery/guard matrix: `4 passed`.
- Independent-review regressions: event history, intent history, unreadable identity, escaped
  slot, contradictory event binding, and incomplete terminal claim all pass.
- Final Round 8 review: no Critical or Important findings; four independent targeted regressions
  passed. The stale-count Minor finding is closed by the evidence below.
- Focused cleanup suite: `107 passed, 1 skipped in 48.82s`.
- Full Ruff: pass.
- Focused mypy for `cleanup.py` and `cli.py`: zero issues.
- `uv lock --check`: pass.
- `git diff --check`: pass.
- Protected raw/generated/data paths: zero diff.
- Forbidden live/cloud/destructive additions: zero findings.
- Full pytest: `653 passed, 5 skipped in 565.87s (0:09:25)`.

Cleanup execution remains unauthorized. A controller must separately review a future real dry-run
plan before any source move. Even successful detach evidence cannot authorize ingestion or
production RAG readiness.
