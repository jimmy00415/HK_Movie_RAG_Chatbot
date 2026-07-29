# Task 10 implementation report — archive-gated external quarantine

## Scope and non-actions

This change implements cleanup planning and quarantine execution code, CLI routing, tests,
dependency locking, and the Phase 1 operator contract. It did not generate a plan against the
real workspace, create a real quarantine root, invoke `cleanup-execute` outside pytest
temporary directories, move any real source, call GCP/Cloud SDK/Storage/Terraform, or modify
the reviewed archive verification artifact.

All cleanup tests use independent temporary workspaces. The executor stops after an atomic,
proof-verified move into a caller-approved external quarantine. Any purge or other destructive
follow-up requires a future, separately reviewed authorization.

## Frozen v1.2 authority

Production planning remains hard-bound to the reviewed archive verification artifact,
inventory digest, bucket and prefix, 9,265 unique objects, 251,769,627 source bytes, and the
exact duplicate proofs. The verifier rereads the exact artifact schemas and recomputes the
inventory and duplicate evidence before a plan is accepted.

The generated allowlist can contain only:

- `1-1500posters/1-1500posters`;
- `posters/__MACOSX`;
- `posters1`;
- inventoried `.DS_Store` files under the four fixed source roots.

Unique sources, the outer `1-1500posters`, `posters/posters`,
`FinalDelivery_2026-07-16`, canonical Release outputs, and canonical poster assets cannot
enter the plan.

## Cleanup plan v2 boundary

`build_cleanup_plan(..., quarantine_root=...)` requires the caller's exact absolute root to
be absent, outside the workspace, on the same volume, and reached through existing stable
non-reparse ancestors. `cleanup-plan/v2` binds the canonical workspace path and physical
identity, quarantine root and ancestor identities, every evidence artifact, and a deterministic
non-overlapping slot for every target.

Once the root is created, execution binds its device/inode identity into every active intent
and rechecks it before and after target proof. Source content with additional hard links is
rejected. The target move uses an OS atomic no-replace primitive, so a raced slot can never be
overwritten.

Each target still binds its type, node identity, directory identities, complete source list,
per-source size/link/mtime/SHA-256, aggregate byte count, and content digest. Plan loading and
validation reread the evidence, recapture every target, and reject cross-workspace use,
collisions, aliases, reparse paths, cross-volume roots, and altered ancestors.

## Quarantine transaction and journal

The report path remains exact and create-only. `cleanup-report/v3` persists all four source-root
device/inode identities and, after reservation, the quarantine-root identity. It is an append-only
JSONL journal:

1. `prepared` is fsynced before reserving the external quarantine root create-only.
2. Before each source move, `in_progress` is fsynced with the exact source, slot, and bound
   proof.
3. The source is atomically renamed to its unique slot.
4. The complete target proof is recomputed at that slot.
5. Identity-bound descriptors are held for the complete slot tree while the final proof runs.
6. A provisional accepted checkpoint is fsynced while retaining the active intent.
7. Source absence and the complete slot proof are checked again immediately after that append.
8. The descriptors close; directory descriptors never claim to block child entry creation.
9. The stable accepted checkpoint without an intent is fsynced.
10. Root identity, source absence, and the complete slot proof are immediately checked again.

Execution stops on the first failure. It never overwrites or rolls back either namespace.
A recreated source path is preserved and reported. A target whose post-move proof fails stays
in its slot but is not counted as an accepted quarantine. Partial reports contain only earlier
proof-accepted quarantines plus the unresolved current intent.

Acceptance is point-in-time only when post-stable validation completes. Tests add an unbound
directory child after the last held-tree proof but before stable append and recreate the source
after the true final pre-stable absence observation. In either schedule, post-stable validation
appends an overriding failed checkpoint that excludes the current target and retains its intent
and root evidence. Later external drift is not permanently prevented and requires an explicit
post-cleanup recovery assessment.

`recover_cleanup_report_checkpoint()` returns the last complete schema-valid journal line.
Journal reading validates the exact workspace, plan, report path, and schema without first
requiring all four source roots to exist. `assess_cleanup_recovery()` then validates the persisted
quarantine-root device/inode and all non-target source roots. Active intent is classified from
exact source/slot presence and proof. Stable and terminal no-intent records re-prove every
accepted source absence and exact slot; only an accepted root target may explain a missing source
root. It classifies `no_intent`, `not_moved`, `quarantined`, or `conflict` without moving or
overwriting either path.

The old provider and ACL mutation surfaces and their runtime/type dependencies are absent.

## Operator and future-ingestion boundary

The root README documents `data/release/v1.2/release_manifest.json` as the only authorized
production ingestion entrypoint. Future posters and movie-analysis documents remain in
versioned staging until a later reviewed Release manifest promotes them. Unknown poster rights
continue to block publication. Cloud SQL, pgvector, embeddings, retrieval evaluation, and a
query service remain outside Phase 1.

## Verification evidence

Round 6 stable-acceptance/terminal-recovery evidence:

- Five deterministic reviewer schedules: `5 failed, 88 deselected` before implementation, then
  `5 passed, 88 deselected` after implementation.
- Non-target source-root identity swap: `1 failed, 93 deselected` before identity evidence was
  persisted; final recovery selection: `17 passed, 77 deselected`.
- Focused cleanup suite: `93 passed, 1 skipped in 42.01s`.
- Full suite: `639 passed, 5 skipped in 593.44s (0:09:53)`.
- Full Ruff, focused mypy, `uv lock --check`, `git diff --check`, and the forbidden
  execution/dependency-surface scan: pass.

- Acceptance race RED: `2 failed, 82 deselected`; after implementation the two schedules plus
  existing crash/checkpoint regressions were `4 passed, 80 deselected`.
- Recovery RED: `4 failed, 84 deselected`; the expanded recovery set was
  `13 passed, 76 deselected` after implementation. A separate prepared/no-intent root check was
  also observed RED before its fail-closed implementation.
- Prior round focused cleanup suite: `88 passed, 1 skipped in 35.20s`.
- Prior round full suite: `634 passed, 5 skipped in 546.96s (0:09:06)`.
- Full Ruff: pass.
- Focused mypy for `cleanup.py` and `cli.py`: zero issues.
- `uv lock --check`, `git diff --check`, and the final forbidden
  execution/dependency-surface scan: pass.
- No live plan, quarantine, GCP, archive, or raw-data operation was run.

Quarantine execution remains unauthorized. The controller must independently review this code
and a later real dry-run plan before any source move is allowed.
