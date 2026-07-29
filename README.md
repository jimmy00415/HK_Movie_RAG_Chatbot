# Hong Kong Movie RAG data foundation

This repository governs Release v1.2 of the Hong Kong movie data foundation. The only
authorized production-ingestion entrypoint is
`data/release/v1.2/release_manifest.json`. Recursive discovery of raw folders, staging
submissions, Quarantine rows, or issue-ledger rows is not a production input.

## Release v1.2 contract

- 4,658 formal Release movies and 4,658 unique `影片唯一ID` values.
- Tier counts: S 50, A 313, and B 4,295.
- 24 pilot movies and 1,008 provenance/audit rows.
- 1,264 Quarantine records and 769 excluded issue rows remain outside production.
- Poster reconciliation: 4,545 `machine_passed`, 73 `content_conflict`, 9
  `placeholder`, and 31 `missing`.
- Poster publication remains blocked when rights are unknown, even when technical image
  checks pass.

Build and verify the deterministic local Release with:

```powershell
uv run hk-movie-rag build-release-data
uv run hk-movie-rag build-posters
uv run hk-movie-rag build-manifest
uv run hk-movie-rag verify-release data/release/v1.2/release_manifest.json
```

## Future posters and movie analysis

New posters must be submitted through the versioned poster staging contract documented in
`docs/source-contract/poster-submission.md`. A filename stem joins only to an exact formal
Release `影片唯一ID`; fuzzy title matching is prohibited. Technical validation does not
grant publication rights, and no staged asset enters production until it is explicitly
reviewed and promoted into a later Release manifest.

New single-movie or deep-analysis documents must use the versioned contract in
`docs/source-contract/movie-analysis-submission.md`. They remain staging inputs until their
movie ID, provenance, rights, content hash, and review state pass the documented gates and a
new Release manifest authorizes them.

## Immutable archive and recovery

The v1.2 source archive is private GCS data under:

```text
gs://motionexpaiweb-880586285913-hk-movie-rag-source-archive/source/v1.2/files/<workspace-relative-path>
```

The frozen source inventory is under
`source/v1.2/manifests/source_inventory.jsonl`; immutable verification reports are under
`source/v1.2/manifests/verification-<UTC timestamp>.json`. Recovery must use the pinned
object generation and validate byte length plus streamed SHA-256 against the inventory.
Metadata alone is not recovery proof.

## Archive-gated cleanup boundary

`cleanup-plan` accepts only the frozen inventory, its sibling `duplicate_proof.json`, and the
exact reviewed archive verification artifact. A valid plan may contain only:

- `posters/__MACOSX`
- `1-1500posters/1-1500posters`
- `posters1`
- inventoried `.DS_Store` files below the four configured raw roots

`FinalDelivery_2026-07-16`, outer `1-1500posters`, `posters/posters`, unique source files,
canonical Release outputs, and canonical poster assets are never cleanup targets. Plan
generation is a dry run:

```powershell
uv run hk-movie-rag cleanup-plan `
  --inventory artifacts/inventory/v1.2/source_inventory.jsonl `
  --archive-verification artifacts/archive/v1.2/verification.json `
  --quarantine-root 'D:\approved-hk-movie-quarantine\v1.2-<reviewed-run-id>' `
  --output artifacts/cleanup/v1.2/plan.json
```

The quarantine root is a caller-approved exact absolute path. It must be absent, outside the
workspace, on the same volume, and reached only through stable non-reparse ancestors. The
plan binds those ancestor identities and one deterministic, non-overlapping logical slot per
target.

Cleanup execution requires a separately reviewed immutable plan and the exact confirmation
`v1.2`. It atomically moves one exact target at a time into that external quarantine and
stops at the first failure while recording only earlier targets whose complete identity/hash
proof passed in quarantine:

```powershell
uv run hk-movie-rag cleanup-execute `
  --plan artifacts/cleanup/v1.2/plan.json `
  --confirm-release v1.2 `
  --output artifacts/cleanup/v1.2/report.json
```

Generating a plan does not authorize executing it. Archive verification does not authorize
quarantine by itself. A successful quarantine does not authorize purge, recycle-provider use,
or any other destructive follow-up; those require a future, separately reviewed action. The
plan output is fixed to
`artifacts/cleanup/v1.2/plan.json`, is created once, and never replaces an existing file. A
plan is physically bound to the workspace that created it; copying it to another checkout or
worktree makes validation fail before source evidence or targets are read.

The execution report output is fixed to `artifacts/cleanup/v1.2/report.json` and is also
create-only. It is an append-only JSON Lines checkpoint journal: every complete line is one
full cleanup report. Execution fsyncs a `prepared` zero-action checkpoint before it reserves
the exact external quarantine root create-only. A collision or unsafe destination stops before
any source move. `cleanup-report/v3` persists all four source-root device/inode identities;
post-reservation records also persist the reserved quarantine-root identity even when no active
intent exists.

For each target, execution fully revalidates the source, creates only its bound empty slot
parents, and fsyncs an `in_progress` intent containing the exact source, slot, and proof before
the atomic rename. During provisional acceptance it opens identity-bound descriptors for every
bound slot directory and file, proves the slot, appends an accepted checkpoint that retains the
active intent, then immediately proves source absence, slot contents, and root identity again.
On Windows the bound file handles deny writes/deletes to those exact files, but an open directory
handle does not prevent adding a child entry. After descriptor closure, execution appends the
stable no-intent checkpoint and immediately repeats complete slot proof, source absence, and root
identity validation. A gap mutation produces a later overriding failed checkpoint that excludes
the current target and retains its intent/evidence. It never overwrites or rolls back either
namespace.

Acceptance is point-in-time proof only when that post-stable validation completes. Neither the
descriptors nor the journal promise permanent immutability of an externally writable quarantine
tree. Detecting later drift requires an explicit post-cleanup call to
`assess_cleanup_recovery()`.

A short write, disk-full error, fsync failure, or process interruption can damage only the
journal tail. `recover_cleanup_report_checkpoint()` returns the last complete schema-valid
line without first requiring an intentionally moved source root to exist.
`assess_cleanup_recovery()` then strictly validates the configured roots and external quarantine.
For an active intent, only that exact root target may be absent. For stable or terminal no-intent
records, every entry in `quarantined_targets` is re-proved at its exact slot, every accepted source must be
absent, quarantine-root identity must match, and only an accepted one-component root target may
explain a missing source root. Any accepted-slot or namespace drift returns `conflict`; a missing
non-target root is rejected. The check never moves or overwrites either path. The report embeds
the reviewed inventory,
duplicate-proof, archive-verification, plan and per-target size/source-hash/content-proof
bindings. CLI stdout remains a single final report object on ordinary completion/failure; the
on-disk `report.json` is the durable JSONL history.

## Phase boundary

Phase 1 does not implement Cloud SQL, PostgreSQL/pgvector migrations, embeddings, retrieval
evaluation, a query API, or Cloud Run serving. Those require a separate reviewed plan.
