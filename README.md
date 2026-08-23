# Hong Kong Movie Knowledge Graph + RAG demo

This branch adds an access-controlled visual Graph Atlas on top of the governed Release v1.2 data
foundation. With the graph flag enabled, the interactive graph UI is the primary demo home—not a
chatbot-only experience—and the existing citation-grounded RAG chat remains available as a
secondary relationship-explanation tool. With the flag disabled, the existing chat home and API
behavior remain intact. The deployment boundary is one deterministic RAG bundle, one immutable
four-file graph projection, Cloud SQL PostgreSQL/pgvector, reused ingestion and poster-verification
Cloud Run Jobs, and one Cloud Run API/UI service.

The slice proves these exact boundaries:

- All 4,658 formal movies have one deterministic metadata passage and 768-dimensional embedding.
- The unchanged 24-movie pilot remains a validation cohort, not a query restriction.
- Exactly two supplied PDFs add six non-empty page passages: `醉拳` (`1978_ZQ_001`) and
  `最佳拍檔` (`1982_ZJPD_001`). Every PDF answer must return a page citation.
- All 4,658 RAG poster-state rows are derived as `is_primary=true`; the original source value is
  retained as `source_is_primary` for audit. Exactly 4,545 canonical WebPs are available and 113
  rows deliberately have no object.
- The operator has authorized restricted poster serving for this demo. The immutable source-rights
  status remains `unknown`: this operational authorization is not legal clearance and never mutates
  source provenance. Objects remain in private GCS and are returned only through the authenticated
  same-origin proxy; no raw GCS URL is exposed.
- Generation uses `gemini-3.5-flash-lite`; embeddings use `gemini-embedding-2` at 768 dimensions.
- The governed graph projection is fixed to `v1.2-kg1`; enabled graph responses bind to its exact
  projection digest, while the visual client uses only the locally packaged Cytoscape asset.

This is a minimum verifiable product slice, not a production-readiness, public-CDN, end-user auth,
or 768-vs-1,536 evaluation claim.

## Export the public Knowledge Gallery snapshot

The static exporter is a separate publication boundary from the local-only FastAPI Gallery. It
requires the exact active 100-film publication authority, the governed Release v1.2 manifest, and
the approved source-poster digests. It copies the approved poster bytes unchanged, rewrites only
the public catalog and HTML URLs to relative content-hashed paths, validates every staged file,
and publishes a fresh target with one atomic directory rename only after the complete snapshot
passes validation. The output path must not already exist; the exporter never deletes, overwrites,
or temporarily removes an existing output. Callers must choose a fresh versioned or temporary path.

```powershell
$sourceCommit = (git rev-parse HEAD).Trim()
uv run hk-movie-rag export-knowledge-gallery `
  --release-root data/release/v1.2 `
  --poster-root . `
  --authority src/hk_movie_rag/authorities/knowledge_gallery_publication_authority_v1.json `
  --output "dist/knowledge-$sourceCommit" `
  --source-commit $sourceCommit
uv run python -c "from pathlib import Path; from hk_movie_rag.knowledge_export import validate_knowledge_snapshot; validate_knowledge_snapshot(Path('dist/knowledge-$sourceCommit'))"
```

`snapshot-manifest.json` binds `index.html` and every JavaScript, CSS, catalog, and poster payload
by relative path, SHA-256, byte length, and MIME. It records the source commit plus authority and
Release-manifest digests, contains no timestamp, and intentionally does not hash itself. To check
reproducibility, export twice from the same clean commit and inputs to two empty target directories;
their complete file-path and byte maps must be identical. Regeneration does not broaden the
authority or prove hosting/deployment readiness.

## Build and verify the RAG bundle

The source workspace must contain the immutable Release artifacts, the two hash-bound PDFs, and
the 4,545 derived WebPs. The bundle builder reads only explicit authorities; it does not recursively
discover additional PDFs or movies.

```powershell
uv sync --frozen
uv run hk-movie-rag build-rag-bundle `
  --source-root 'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG' `
  --config config/rag_demo.yaml `
  --output 'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG\artifacts\rag-demo\v1.2-demo'
uv run hk-movie-rag verify-rag-bundle `
  'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG\artifacts\rag-demo\v1.2-demo\rag_release_manifest.json'
```

Expected counts are 4,658 movies, 4,658 metadata passages, 4,658 primary poster-state rows,
4,545 private poster objects, two documents, six PDF passages, and 4,664 total embeddings.

The conversational layer supports structured genre, decade/year, and S/A/B tier facets. A request
may return at most eight recommendation cards. Each browser tab supplies at most the last four
conversation exchanges, bounded to 12,000 total history characters; history is not a server-side
profile or durable user memory. Cards expose a same-origin poster path only when the governed row
is approved, otherwise `poster_url` is `null`.

### Query relevance and grounded-answer contract

Before embedding, a deterministic positive domain gate accepts only a release movie title/person,
an explicit movie signal, a governed movie facet, or a bounded successful movie continuation.
Clear non-movie requests return the fixed domain message with no embedding, semantic/recommendation
retrieval, Vertex generation, citation, or card. Similarity is not the domain classifier: after
that gate, generic vector rows
must carry finite pgvector cosine distance in `[0, 2]`, and rows above `0.36` are discarded. Exact
title/history targets and structured recommendation/person/deep searches bypass only the cutoff;
their distances remain mandatory and validated.

Recommendation generation returns ordered `{citation_id, reason}` items. The server, not the
model, renders each line's title and final citation marker from the same ordered evidence tuple used
for Citation and MovieCard objects. Missing, duplicate, reordered, foreign, or identity-bearing
items fail closed. Vertex generation has a 20-second request timeout and three total SDK attempts
only for HTTP `408`, `429`, `500`, `502`, `503`, and `504`; permanent and exhausted failures expose
one fixed redacted error. Runtime startup also requires `RAG_RELEVANCE_POLICY_SHA256` to equal the
packaged release/model/dimension/metric/cutoff/golden policy digest; `/api/config` exposes that
non-secret digest for verification.

Poster serving has a separate machine-readable authority at
`src/hk_movie_rag/authorities/poster_serving_authority_v1.json`. Startup requires
`RAG_POSTER_AUTHORITY_SHA256=ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4`
to match the exact packaged canonical artifact, and `/api/config` exposes the same non-secret
digest. The authority permits only `authenticated_same_origin_private_proxy` delivery for this
restricted demo: 4,658 primary poster rows comprise 4,545 approved private objects and 113
unavailable rows. Its `source_rights_status` remains `unknown`; operator confirmation authorizes
this technical demo boundary but is not a legal-rights determination.

Run the immutable 30-calibration/10-holdout domain evaluation offline:

```powershell
uv run python -m hk_movie_rag.relevance_eval `
  --golden evals/general_relevance_golden.jsonl
```

An explicitly requested diagnostic run may add `--live --observations <canonical-jsonl>`. Those
pre-captured distances are reported by case ID only and do not imply a deployment, live traffic,
or production-readiness claim; observed OOD distances are pre-gate diagnostics, while the runtime
gate still rejects OOD questions before embedding.

## Reproducible GCP deployment

Run a redacted authentication preflight without printing account names or token material:

```powershell
$activeAccounts = @(gcloud auth list --filter=status:ACTIVE --format='value(account)')
if ($activeAccounts.Count -ne 1) { throw 'exactly one active gcloud account is required' }
$configuredProject = (gcloud config get-value project 2>$null).Trim()
if ($configuredProject -cne 'motionexpaiweb') { throw 'gcloud project is not motionexpaiweb' }
$adcProbe = gcloud auth application-default print-access-token 2>$null
if ([string]::IsNullOrWhiteSpace($adcProbe)) { throw 'ADC token probe failed' }
Remove-Variable activeAccounts, adcProbe
gcloud services list --enabled --project=motionexpaiweb --limit=1 `
  --format='value(config.name)' | Out-Null
```

Do not paste the captured account or ADC token into reports. Both GCP scripts pass project and
region explicitly and remove ambient `GOOGLE_API_KEY`, `GOOGLE_CLOUD_LOCATION`, and
`GOOGLE_CLOUD_PROJECT` only from gcloud child processes, preventing local shell overrides from
silently retargeting a command. Deployment also removes application/database secret variables from
every ordinary local and gcloud child. Only the live-smoke child receives the in-memory access code
and exact private-bucket authority; neither value is placed in argv or a receipt. Test-only polling
and endpoint controls remain restricted to the offline fake-cloud gates.

First inspect deterministic, non-mutating plans:

```powershell
pwsh scripts/gcp/provision-demo.ps1 `
  -ProjectId motionexpaiweb -Region us-central1 -PlanOnly
pwsh scripts/gcp/deploy-demo.ps1 `
  -ProjectId motionexpaiweb -Region us-central1 -PlanOnly
pwsh scripts/gcp/deploy-demo.ps1 `
  -ProjectId motionexpaiweb -Region us-central1 `
  -SourceRoot 'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG' `
  -EnableGraphAtlas `
  -GraphProjectionDirectory 'artifacts\kg\v1.2-kg1-a' `
  -PlanOnly
```

The current `motionexpaiweb` environment is already provisioned. Keep provisioning plan-only for
audit; do not rerun it in this existing environment. These commands and local tests do not prove
that graph objects were uploaded, the database projection was activated, a candidate was smoked,
or stable traffic was changed. A future Apply requires separate authorization and must run from a
completely clean implementation worktree. `-SourceRoot` is not wholly read-only during Apply:
bundle construction regenerates ignored `assets/posters/derived/` and writes the selected bundle
directory below ignored `artifacts/rag-demo/` (by default
`artifacts/rag-demo/v1.2-demo-deploy/`). Governed release inputs, user-owned PDFs, and `tmp/` data
are not modified. PlanOnly reports these exact local mutation roots and performs no mutation:

```powershell
pwsh scripts/gcp/deploy-demo.ps1 `
  -ProjectId motionexpaiweb -Region us-central1 `
  -SourceRoot 'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG' `
  -EnableGraphAtlas `
  -GraphProjectionDirectory 'artifacts\kg\v1.2-kg1-a' `
  -Apply
```

Do not run that Apply command without separate rollout approval and a preloaded operator access
code. The evidence ladder, failure receipts, prior-revision rollback, and graph-flag-off procedure
are in [`docs/runbooks/graph-atlas-rollout.md`](docs/runbooks/graph-atlas-rollout.md).

The deployment preserves the existing database secret, demo access-code secret, and their active
versions. It neither generates nor replaces secret values, and no secret is hardcoded in this
runbook. For a separately authorized fresh environment, the provisioning script is create-if-absent
and fails on incompatible drift; it is not part of this existing-environment deployment procedure.
Deployment first smokes the captured stable application, then rebuilds and verifies the bundle,
hashes the exact poster allowlist, and uploads the
upgraded manifest/bundle create-only beneath the new immutable `rag/v1.2-demo-mvp1/` prefix. It
never overwrites the older `rag/v1.2-demo/` objects. It submits a commit-addressed image context extracted solely from
`git archive HEAD` into a validated temporary directory. Untracked and ignored workspace files
cannot enter Cloud Build. Before ingestion it rejects any active execution, applies migrations and
facet reconciliation through the ingestion path, and requires the active-release resume result
`embedded=0, skipped=4664`. It then runs `hk-movie-rag-poster-verify`: all 4,545 approved WebPs are
fully streamed and checked against their canonical DB key, SHA-256, byte length, and MIME type,
while all 113 unavailable rows must have no canonical object. The verifier uses at most 16 workers,
closes every stream, and emits one redacted JSON report. Service deployment is blocked unless both
Jobs succeed. Graph-enabled rollout additionally publishes `entities -> aliases -> edges ->
manifest` create-only, activates the fixed projection through the existing ingestion Job with zero
retries, proves exact counts from that execution's Cloud Logging summary, deploys a tagged
zero-traffic candidate, and runs the full authenticated smoke before etag-CAS promotion. Stable
smoke precedes a separate owned-tag cleanup. Neither script deletes resources, weakens bucket IAM,
or makes GCS public.

The exact resources are:

- Project/region: `motionexpaiweb` / `us-central1` (Vertex uses the global endpoint).
- Cloud SQL: `hk-movie-rag-pg`, PostgreSQL 16 Enterprise edition, `db-g1-small`, 10 GB SSD, zonal;
  database/user `hk_movie_rag` / `hk_rag_app`.
- Private bucket: `motionexpaiweb-880586285913-hk-movie-rag-release`.
- Artifact Registry repository: `hk-movie-rag`.
- Runtime identity: `hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com`.
- Secrets: `hk-rag-db-password`, `hk-rag-demo-key`.
- Cloud Run Jobs/service: `hk-movie-rag-ingest`, `hk-movie-rag-poster-verify`,
  `hk-movie-rag-demo`.

The fleet verifier can also be executed directly in the configured runtime environment:

```powershell
uv run hk-movie-rag verify-poster-fleet `
  --release-id v1.2-demo `
  --bucket motionexpaiweb-880586285913-hk-movie-rag-release `
  --workers 16
```

The service link is reachable because deployment disables the Cloud Run invoker IAM check and then
verifies the resulting service annotation. This avoids a public IAM grant that the project's domain
restriction blocks. Chat, config, and poster routes remain protected by the Secret Manager access
code and a short-lived signed HTTP-only cookie. This is an operational demo gate, not end-user
authentication/authorization.

## Live acceptance

An operator must preload the existing access code into `RAG_DEMO_ACCESS_KEY` without printing it.
This runbook does not read or change Secret Manager. Confirm the variable is present, then run the
fail-closed smoke against the deployment result URL:

```powershell
if ([string]::IsNullOrWhiteSpace($env:RAG_DEMO_ACCESS_KEY)) {
  throw 'operator must preload RAG_DEMO_ACCESS_KEY'
}
$env:RAG_EXPECTED_PRIVATE_BUCKET = 'motionexpaiweb-880586285913-hk-movie-rag-release'
uv run python scripts/gcp/live-smoke.py `
  --base-url 'https://SERVICE-URL.run.app' `
  --expected-revision 'hk-movie-rag-demo-00000-xxx' `
  --expected-image-digest 'sha256:DEPLOYMENT-RESULT-DIGEST' `
  --expected-graph-mode enabled `
  --expected-graph-projection-sha256 39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b `
  --expected-graph-asset-sha256 6b366a8557116695ac8cfcccc998f36ffc8cef6135e12100db45fdb26f98f051 `
  --access-code-env RAG_DEMO_ACCESS_KEY `
  --output 'artifacts/rag-demo/live-smoke.json'
Remove-Item Env:RAG_DEMO_ACCESS_KEY, Env:RAG_EXPECTED_PRIVATE_BUCKET
```

Use the exact observed service/revision identity; never construct a candidate-tag hostname. The
deployment script discovers it from Cloud Run state. For a new graph-disabled candidate, use
`--expected-graph-mode disabled` and omit both graph digests; `legacy` is reserved for the captured
pre-Graph-Atlas revision oracle. The smoke checks
the protected config before and after the query suite, so a stable URL serving another revision or
image fails acceptance. The smoke reports redacted JSON and retains public-health, authentication,
active counts/models,
metadata, both page-cited PDFs, known poster bytes, logout, and post-logout rejection checks. It
also requires exactly three comedy cards, a history follow-up that inherits comedy while excluding
prior IDs, S-tier-only cards that exclude known B-tier `2016_SFB_001`, and valid poster-path/null
behavior. Enabled mode additionally proves governed `醉拳`/`袁和平` search and detail, a selectable
three-edge traversal with fourth expansion rejected, exact two-edge shortest paths, deterministic
recommendations, the two exact `白发魔女传` collision candidates, ordered graph explanation
citations, private/absent poster behavior, and authentication-first rejection. The URL is
deliverable only after candidate and stable smokes plus both deployment Jobs pass.

This remains a demo-to-MVP acceptance slice, not production readiness: access is a shared demo
code, tab history is bounded and non-durable, there is no per-user authorization, public poster
CDN, online source refresh, production SLO/on-call contract, or evaluation proving model/embedding
optimality. Real cloud execution and traffic acceptance are a separately reviewed deployment step.

## Cost and cleanup boundary

Cloud SQL is the main persistent cost even when Cloud Run scales to zero. GCS, Artifact Registry,
Vertex embedding/generation, Cloud Build, and Cloud Run add storage or usage-based charges.
Any separately authorized future provisioning requires a billing review. Cloud SQL storage
auto-resize is disabled and deletion protection is enabled. Cleanup requires a separately reviewed
action that
first disables deletion protection for the exact instance; neither provisioning nor deployment
performs that destructive transition.

No automated cleanup is included: deletion could remove the only demo database or verified release
objects. When the demo is no longer needed, separately review the exact Cloud Run service/Job,
Cloud SQL instance, Artifact Registry repository, release bucket, runtime service account, and two
secrets before deleting anything. The source archive and Terraform-state buckets are never demo
cleanup targets.

## Governed Release v1.2 foundation

The only authorized base-data entrypoint is `data/release/v1.2/release_manifest.json`. Recursive
discovery of raw folders, staging submissions, Quarantine rows, or issue-ledger rows is not a
production input.

## Release v1.2 contract

- 4,658 formal Release movies and 4,658 unique `影片唯一ID` values.
- Tier counts: S 50, A 313, and B 4,295.
- 24 pilot movies and 1,008 provenance/audit rows.
- 1,264 Quarantine records and 769 excluded issue rows remain outside production.
- Poster reconciliation: 4,545 `machine_passed`, 73 `content_conflict`, 9
  `placeholder`, and 31 `missing`.
- The parent Release preserves its historical poster-rights field. The RAG demo's confirmed-use
  decision is additive and does not rewrite that immutable six-artifact Release manifest.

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
`v1.2`. It atomically renames one exact target at a time into that external quarantine and
stops at the first transaction failure or observed drift:

```powershell
uv run hk-movie-rag cleanup-execute `
  --plan artifacts/cleanup/v1.2/plan.json `
  --confirm-release v1.2 `
  --output artifacts/cleanup/v1.2/report.json
```

Generating a plan does not authorize executing it. Archive verification does not authorize
detach by itself. A recorded detach does not authorize purge, recycle-provider use, ingestion,
RAG readiness, or any other destructive follow-up; those require a future, separately reviewed
action. The
plan output is fixed to
`artifacts/cleanup/v1.2/plan.json`, is created once, and never replaces an existing file. A
plan is physically bound to the workspace that created it; copying it to another checkout or
worktree makes validation fail before source evidence or targets are read.

The execution report output is fixed to `artifacts/cleanup/v1.2/report.json` and is also
create-only. It is an append-only JSON Lines checkpoint journal: every complete line is one
full cleanup report. Execution fsyncs a `prepared` zero-action checkpoint before it reserves
the exact external quarantine root create-only. A collision or unsafe destination stops before
any source move. `cleanup-report/v4` persists all four source-root device/inode identities;
post-reservation records also persist the reserved quarantine-root identity even when no active
intent exists.

For each target, execution fully revalidates the source, creates only its bound empty slot
parents, and fsyncs an `in_progress` intent containing the exact source, slot, and proof before
the no-replace atomic rename. A `detached_to_quarantine` event then records the approved source,
exact slot, plan/content digests, quarantine-root identity, original root device/inode observed
before and immediately after the rename, and the time interval bracketing the syscall. That event
is immutable historical evidence of the rename; it is not a claim that two later namespace reads
were atomic.

After persisting the event, execution records a separately timed `current_observation` with
`atomic: false`. It samples source-root identities, the old source name, exact slot root identity,
and current slot contents. A recreated source, missing/replaced slot, content change, unsafe path,
or unreadable state never rewrites the event. Instead execution stops with
`detached_with_drift`; only a drift-free complete run returns `detached`. Later changes require a
fresh `assess_cleanup_recovery()` observation. The journal never overwrites or rolls back either
namespace. Both terminal statuses are published only after the release guard exits successfully;
a guard-exit failure remains a recoverable terminal `failed` checkpoint.

A short write, disk-full error, fsync failure, or process interruption can damage only the
journal tail. `recover_cleanup_report_checkpoint()` returns the last complete schema-valid
line without first requiring an intentionally moved source root to exist.
`assess_cleanup_recovery()` then validates the report bindings and external quarantine without
changing either namespace. After a crash between rename and event checkpoint, it infers the
historical event only when the exact original root device/inode is at the exact reserved slot and
is no longer at the source. It does not require the mutable tree hash to remain unchanged. The
inferred event uses the durable intent time and recovery observation time as honest bounds instead
of fabricating the syscall time. Both/neither/wrong-slot root-identity states remain `conflict`.
Validated events must also form the complete ordered prefix of every planned target before recovery
can return a terminal state. An incomplete prefix returns `partial` even when its fresh observation
finds no drift, and its observation still records any content or namespace drift. Only a complete
prefix maps a drift-free observation to `detached` or a blocking drift observation to
`detached_with_drift`.

Every report contains `rag_readiness: not_authorized`. Cleanup paths, detach events, quarantine
slots, and the dirty-path plan are never ingestion authority. Any later RAG readiness decision
requires a fresh post-cleanup inventory reconciled against the release manifest and canonical
allowlist. The report embeds the reviewed inventory,
duplicate-proof, archive-verification, plan and per-target size/source-hash/content-proof
bindings. CLI stdout remains a single final report object on ordinary completion/failure; the
on-disk `report.json` is the durable JSONL history.

## Phase boundary

The original Phase 1 manifest still governs data eligibility and remains unchanged. The minimum
RAG demo is the separately reviewed consumer implemented here; it does not authorize cleanup,
public object publication, production SLOs, or integration with another frontend/backend.
