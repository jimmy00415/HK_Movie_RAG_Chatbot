# Task 10 implementation report — archive-gated safe cleanup

## Scope and non-actions

This change implements cleanup planning and execution code, CLI routing, tests, dependency
locking, and the Phase 1 operator README. It did **not** generate a cleanup plan against the
real workspace, invoke `cleanup-execute`, call `send2trash` outside pytest temporary
directories, move/delete any raw or generated source, call GCP/Cloud SDK/Storage/Terraform,
or modify the reviewed archive verification artifact.

All cleanup tests construct independent temporary workspaces. The only `send2trash` boundary
used by tests is replaced with a temporary-directory mover or a controlled failure.

## Frozen v1.2 authority

Production cleanup planning is hard-bound to all of the following:

- archive verification artifact SHA-256
  `289a889769e742345857278184e9387eebc2332c41008bd925cb7e36c0527bce`;
- inventory SHA-256
  `f0f0ee1b7f791b7b5c20fca1cfb115c161150de1d37466095dda3e145215ca7c`;
- bucket `motionexpaiweb-880586285913-hk-movie-rag-source-archive`;
- prefix `source/v1.2`;
- 9,265 unique objects and 251,769,627 source bytes;
- exact duplicate proofs of 1,497 nested `1-1500posters` files and 1,500
  `posters1` files.

The verifier requires the exact report and per-object schemas, `verified=true`, unique
object names, positive integer generations, `action=verified`, `hash_verified=true`, and an
exact SHA-256 match to every inventory entry. Inventory JSONL paths, types, ordering,
classifications, count, byte total, and digest are also revalidated. The duplicate proof is
recomputed from inventory names, sizes, and hashes before its artifact is accepted.

## Cleanup boundary

The generated allowlist can contain only the three exact directories below and inventoried
`.DS_Store` files under the four fixed source roots:

- `1-1500posters/1-1500posters`;
- `posters/__MACOSX`;
- `posters1`;
- currently inventoried `posters/posters/.DS_Store`.

Every target binds its type, device/inode identity, node size, modified time, link count,
directory identities, complete inventoried source list, per-source identity/size/link
count/mtime/SHA-256, aggregate byte count, and content digest. Plan validation rereads all
three immutable evidence artifacts and recaptures every target before any recycle action.
Execution repeats target reacquisition immediately before each individual `send2trash`
call, uses the exact `v1.2` confirmation, holds the Release guard, and stops on the first
failure. Partial reports contain only targets whose original path was confirmed absent after
the recycle call; a Release-guard exit failure also preserves the complete moved-target list.

Plan/report output paths use the repository's protected atomic-write pattern. Absolute,
traversal, protected-root, reparse/symlink, Windows device, alternate-data-stream, DOS
short-name, hardlink-destination, and ancestor-identity-swap paths fail closed.

## Operator and future-ingestion boundary

The new root README states that `data/release/v1.2/release_manifest.json` is the only
authorized production ingestion entrypoint. Future posters and single-movie/deep-analysis
documents must remain in their versioned staging contracts until reviewed and promoted by a
later Release manifest. Unknown poster rights continue to block publication. Cloud SQL,
pgvector, embeddings, retrieval evaluation, and a query service remain outside Phase 1.

## Verification evidence

- Focused cleanup suite: `30 passed, 1 skipped in 2.46s`. The skipped case is the real Windows
  symlink creation variant when the host lacks symlink privilege; a separate privilege-free
  reparse simulation test passed, so the no-follow branch is covered.
- Final full suite: `576 passed, 5 skipped in 527.69s (0:08:47)`.
- Full Ruff: pass.
- Focused mypy for the two touched source files: zero errors.
- `uv lock --check` and `git diff --check`: pass.
- Full-package mypy was executed and reported 24 pre-existing errors in six untouched files:
  `config.py`, `release_lock.py`, `release_data.py`, `posters.py`, `staging.py`, and
  `release_manifest.py`. They consist of missing third-party stubs, pre-existing annotations,
  and platform-conditional `flock` typing. No full-package mypy error points to Task 10's
  `cleanup.py` or modified `cli.py`; this task does not broaden scope to repair those older
  modules.

Cleanup execution remains unauthorized. The controller must independently review the code
and a later real dry-run plan before any recoverable move is allowed.
