# Archive Terraform stack

This stack defines the private HK Movie RAG source archive and its narrow writer identity. Its Terraform state is stored separately in the dedicated GCS backend:

- bucket: `motionexpaiweb-880586285913-hk-movie-rag-tfstate`
- prefix: `hk-movie-rag/archive`

The backend bucket cannot be created by the stack that depends on it. `bootstrap_backend.ps1` is therefore a separate, one-time operational boundary. It creates no archive resources, identities, keys, IAM grants, or other infrastructure.

## Bootstrap safety contract

The script defaults to `-Mode Check`, which is read-only. Before it reports readiness it verifies both the checked-in preflight artifact and live GCP state:

- active/configured account is exactly `admin@motionexp.com`;
- project ID and number are exactly `motionexpaiweb` and `880586285913`;
- lifecycle is `ACTIVE`, billing is enabled, and the preflight has no blockers;
- an existing backend bucket belongs to that project and has the exact location, access controls, recovery settings, and bootstrap labels;
- no retention policy or public IAM member exists.

When the bucket is absent, explicit `-Mode Ensure` creates only the exact backend bucket through one [Cloud Storage buckets.insert](https://cloud.google.com/storage/docs/json_api/v1/buckets/insert) request. The request atomically sets `US-CENTRAL1`, uniform bucket-level access, enforced public access prevention, versioning, seven-day soft delete, and these provenance labels:

```text
managed-by=hk-rag-backend-bootstrap
purpose=terraform-state
```

The create request contains no ACL or predefined ACL. The script obtains a process-local access token for this one request, never writes or prints it, clears its variable afterward, and accepts only the official HTTPS Storage API endpoint. A loopback endpoint override exists solely for the fake-cloud tests. The script then reads back the bucket and IAM policy. It never deletes a bucket, weakens a control, sets public IAM, or creates a retention lock.

If a prior bootstrap created the exact labeled bucket but versioning was not enabled, Check mode reports `would_recover_versioning`; Ensure mode may make only the narrow `--versioning` update after every other property, label, and IAM check passes. Missing, wrong, or extra labels block recovery.

## Operator procedure

From the repository root, refresh and review `artifacts/gcp/preflight.json`, then run the read-only check:

```powershell
pwsh -NoProfile -File infra/terraform/archive/bootstrap_backend.ps1 -Mode Check
```

If it reports `would_create` or `would_recover_versioning`, obtain independent approval before the only mutating bootstrap command:

```powershell
pwsh -NoProfile -File infra/terraform/archive/bootstrap_backend.ps1 -Mode Ensure
```

After the backend reports `ready_existing` or a verified mutation result, initialize Terraform against the remote backend:

```powershell
terraform -chdir=infra/terraform/archive init -reconfigure
```

Any plan produced before this backend configuration—including the prior local-backend `archive.tfplan`—is stale and must never be applied. Create a fresh saved plan only after successful remote initialization, review its resource actions independently, and do not apply without separate authorization.

For code-only validation that must not contact the backend, use:

```powershell
terraform -chdir=infra/terraform/archive init -backend=false
terraform -chdir=infra/terraform/archive fmt -check -recursive
terraform -chdir=infra/terraform/archive validate
terraform -chdir=infra/terraform/archive test
```

The generated `.terraform.lock.hcl` is committed and pins Google provider `7.41.0`; Terraform itself is pinned to `1.15.8` in `versions.tf`. State and plan files remain ignored.
