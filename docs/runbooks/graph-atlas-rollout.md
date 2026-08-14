# Graph Atlas rollout runbook

## Status and authority boundary

This runbook describes the governed rollout contract for projection `v1.2-kg1`. Completing the
local gates below proves code and dry-run behavior only. It does not authorize `-Apply`, upload an
object, execute a Cloud Run Job, change Cloud SQL, create a revision, or move stable traffic.

The rollout reuses the existing project, private release bucket, Cloud SQL instance, runtime
service account, Secret Manager entries, `hk-movie-rag-ingest` Job, poster-verification Job, and
`hk-movie-rag-demo` service. It creates no API, IAM grant, Terraform resource, database schema,
service, Job, or secret. Fixed graph identities are:

- projection ID: `v1.2-kg1`;
- immutable object prefix: `graph/v1.2-kg1/`;
- owned zero-traffic tag: `graph-atlas-candidate`;
- projection digest: `39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b`.

## Workspace boundary

Run deployment code from a completely clean implementation worktree. The script checks all tracked
and untracked implementation paths before reading the graph projection and rechecks the captured
commit before building. The graph directory must be contained in that worktree, contain exactly
the three JSONL files plus `kg_projection_manifest.json`, have no reparse traversal, and have
manifest bytes identical to the packaged authority.

The data workspace `D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG` is the separate `-SourceRoot`, but
Apply is not wholly read-only there. Bundle construction regenerates the ignored
`assets/posters/derived/` subtree and writes the selected bundle directory below ignored
`artifacts/rag-demo/` (default `artifacts/rag-demo/v1.2-demo-deploy/`). Governed release inputs,
user-owned PDFs, and `tmp/` data are not modified; none of these untracked/ignored paths enters the
commit-addressed Cloud Build context. PlanOnly exposes the exact generated roots and performs no
filesystem mutation.

## Local gates

Run only these local and plan commands for this implementation task:

```powershell
uv run pytest tests/test_gcp_demo_scripts.py -q
uv run ruff check scripts/gcp/live-smoke.py tests/test_gcp_demo_scripts.py
uv run ruff format --check scripts/gcp/live-smoke.py tests/test_gcp_demo_scripts.py
pwsh -NoProfile -Command '$null = [System.Management.Automation.Language.Parser]::ParseFile("scripts/gcp/deploy-demo.ps1", [ref]$null, [ref]$null)'
pwsh -File scripts/gcp/provision-demo.ps1 `
  -ProjectId motionexpaiweb -Region us-central1 -PlanOnly
pwsh -File scripts/gcp/deploy-demo.ps1 `
  -ProjectId motionexpaiweb -Region us-central1 `
  -SourceRoot 'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG' `
  -EnableGraphAtlas `
  -GraphProjectionDirectory 'artifacts\kg\v1.2-kg1-a' `
  -PlanOnly
git diff --check
```

`PlanOnly` may describe an absent projection path and performs no filesystem or external mutation.
Do not infer upload, activation, candidate, or stable-service evidence from a passing plan.

## Separately authorized Apply prerequisites

Before any future Apply, require all of the following:

1. an explicit rollout approval for this project, region, release, and projection;
2. a clean implementation worktree at the reviewed commit;
3. the contained four-file projection and its packaged authority;
4. a single active gcloud account, the fixed project, and usable ADC;
5. the existing operator access code preloaded in `RAG_DEMO_ACCESS_KEY` without printing it;
6. no active execution of either reused Cloud Run Job;
7. review of the prior stable revision, image digest, graph mode, and full prior smoke receipt.

The access value stays in the parent process, is removed from every gcloud and ordinary local child,
and is injected only into the live-smoke child environment. It is never an argument, provider log,
receipt field, or Secret Manager read by the deployment script.

The future command, shown for procedure completeness and not as authorization, is:

```powershell
pwsh -File scripts/gcp/deploy-demo.ps1 `
  -ProjectId motionexpaiweb -Region us-central1 `
  -SourceRoot 'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG' `
  -EnableGraphAtlas `
  -GraphProjectionDirectory 'artifacts\kg\v1.2-kg1-a' `
  -Apply
```

## Exact rollout sequence

The script fails closed in this order:

1. verify the clean commit, RAG bundle, poster allowlist, and packaged graph authority;
2. capture the exact pinned prior revision and run its full legacy/disabled/enabled smoke;
3. replay or create immutable graph objects in `entities -> aliases -> edges -> manifest` order;
4. run the existing RAG resume-ingestion gate;
5. reconfigure the same ingestion Job for exact graph activation with zero retries;
6. accept counts only from exactly one execution-scoped Cloud Logging summary;
7. run the poster-fleet verification Job;
8. reuse an exactly owned candidate or deploy `--no-traffic --tag graph-atlas-candidate`;
9. discover the tag URL from Cloud Run state and run the full authenticated candidate smoke;
10. promote the exact revision through an etag-CAS while retaining the owned zero-percent tag;
11. run the same full smoke on the stable URL;
12. remove only the owned tag through a second etag-CAS.

A candidate-smoke failure makes no promotion PATCH. Stable traffic remains on the captured prior
revision and the owned zero-traffic tag remains for diagnosis. A rerun may reuse that tag only when
revision, image, environment, secret-version references, URL, traffic, and captured etag all match.
Any unowned, duplicate, floating, malformed, or changed target stops the rollout.

## Evidence ladder

Record these states separately; none implies the next:

1. **Code/tests green** — local tests, lint, format, parser, and plans passed.
2. **Artifacts authority-bound** — the four local files passed packaged-authority and verifier gates.
3. **Immutable objects uploaded** — all four provider generations/checksums/MIME/cache identities
   were remotely replayed; the manifest was last and all four were read back afterward.
4. **Projection activated** — the exact graph Job execution succeeded and its one runtime summary
   reported 10,730 entities, 14,602 aliases, 32,083 edges, and exact predicate totals:
   `ACTED_IN=13,740`, `DIRECTED_BY=5,185`, `HAS_GENRE=6,189`, and `WRITTEN_BY=6,969`.
5. **Candidate deployed** — the owned tag targets the exact revision at zero percent; stable traffic
   has not changed.
6. **Candidate smoke verified** — the complete existing chat and Graph Atlas public contract passed
   on the discovered tag URL.
7. **Stable promoted and verified** — etag-CAS promotion, stable smoke, and owned-tag cleanup passed.
8. **Production readiness** — not claimed by this restricted shared-code demo.

Success receipt `rag-demo-deployment-result/v2` keeps projection digest and manifest file SHA
separate, records immutable object identities, exact graph execution/runtime counts, prior/candidate/
stable smoke, promotion, tag cleanup, and rollback status. Failure receipts contain only a controlled
stage/error code and safe owned IDs. They never contain access values, database credentials, SQL,
bucket inventory, provider output, etags, smoke bodies, or tag/stable URLs.

## Rollback to the captured prior revision

Only a failed stable smoke after an exactly verified promotion can start rollback. The script:

1. re-reads the promoted state and requires the exact owned etag, candidate 100-percent target, and
   candidate zero-percent owned tag;
2. makes at most one CAS to the captured prior revision—never `LATEST` or a newly discovered target;
3. preserves the candidate tag while stable traffic returns to the prior revision;
4. reruns the captured prior application smoke using its original image and graph-mode oracle;
5. removes the owned tag through a separate rollback-cleanup CAS and verifies v1 and v2 traffic.

If ownership or etag changed, the script does not overwrite another actor. A failed cleanup after a
healthy stable smoke does not roll back a healthy candidate. Stop on the redacted receipt and review
exact Cloud Run state; do not issue an unconditional `update-traffic` command.

## Graph-flag-off redeploy

A separately authorized flag-off redeploy omits both graph parameters:

```powershell
pwsh -File scripts/gcp/deploy-demo.ps1 `
  -ProjectId motionexpaiweb -Region us-central1 `
  -SourceRoot 'D:\VS_PROJECT\HK_Movie_KnowledgeGraph\RAG' `
  -Apply
```

That candidate receives literal `RAG_GRAPH_ENABLED=false`, no projection digest, no graph artifact
verification/upload, and no graph activation Job. It still uses prior smoke, the owned tagged
candidate, candidate smoke, etag-CAS promotion, stable smoke, and tag cleanup. Existing graph tables,
immutable graph objects, movies, embeddings, documents, posters, chat data, and source archives stay
in place for diagnosis. Flag-off is reversible serving behavior, not cleanup authorization.

## Non-destructive boundary

No rollout or rollback path deletes tables, projection objects, release objects, source data,
posters, embeddings, documents, or chat data. Additive tables and artifacts remain available for
diagnosis. Cleanup, public access, rights clearance, per-user authorization, production SLOs, and
go-live approval are separate decisions.
