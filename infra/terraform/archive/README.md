# Archive Terraform stack

This stack defines the private HK Movie RAG source archive and its narrow writer identity. Its Terraform state is stored separately in the dedicated GCS backend:

- bucket: `motionexpaiweb-880586285913-hk-movie-rag-tfstate`
- prefix: `hk-movie-rag/archive`

The backend bucket cannot be created by the stack that depends on it. `bootstrap_backend.ps1` is therefore a separate, one-time operational boundary. It creates only this backend bucket and converges its direct IAM policy; it creates no archive resources, identities, keys, or other infrastructure.

## Bootstrap safety contract

The script defaults to `-Mode Check`, which is read-only. Before it reports readiness it verifies both the checked-in preflight artifact and live GCP state:

- active/configured account is exactly `admin@motionexp.com`;
- project ID and number are exactly `motionexpaiweb` and `880586285913`;
- lifecycle is `ACTIVE`, billing is enabled, and the preflight has no blockers;
- an existing backend bucket belongs to that project and has the exact location, access controls, recovery settings, and bootstrap labels;
- the direct bucket IAM policy is exactly the target policy below, or the exact documented new-bucket convenience policy eligible for hardening;
- no retention policy, outsider, public member, extra role, conditional binding, or extra direct-policy field exists.

The exact target direct policy is one binding and no other binding:

```text
roles/storage.objectAdmin -> user:admin@motionexp.com
```

When the bucket is absent, explicit `-Mode Ensure` uses only `gcloud storage` commands. Creation fixes `US-CENTRAL1`, uniform bucket-level access, enforced public access prevention, and seven-day soft delete; the immediately following update enables versioning and sets exactly these provenance labels:

```text
managed-by=hk-rag-backend-bootstrap
purpose=terraform-state
```

The create command contains no ACL or predefined ACL. The script never obtains an OAuth token, accepts no API endpoint override, and performs no raw HTTP request; `gcloud` owns authentication and transport. Temporary label and IAM JSON files contain no token or secret, are created with unpredictable names, remain open with read-only sharing while `gcloud` consumes them, and are closed and removed in `finally` even when `gcloud` fails.

Cloud Storage gives a new uniform-access bucket four direct convenience bindings: viewer convenience members receive the legacy bucket-reader and object-reader roles, while editor and owner convenience members receive the legacy bucket-owner and object-owner roles. The script recognizes that exact four-binding policy for project `880586285913` only after all metadata and labels match. In Ensure mode it replaces that exact intermediate with the target policy using the observed IAM etag as an optimistic-concurrency precondition, then reads back and requires the exact target. Any wrong project number, missing or extra binding/member, different role, condition, or outsider fails closed without IAM mutation. See the [Cloud Storage IAM role behavior](https://cloud.google.com/storage/docs/access-control/iam-roles) and [`gcloud storage buckets set-iam-policy --etag`](https://cloud.google.com/sdk/gcloud/reference/storage/buckets/set-iam-policy).

Check mode reports `would_harden_iam`, `would_recover_versioning`, or `would_recover_versioning_and_harden_iam` without mutation. Ensure mode performs versioning recovery first when required, re-reads IAM to detect races, then hardens only the exact default policy. Missing, wrong, or extra labels block every recovery path.

## Operator procedure

From the repository root, refresh and review `artifacts/gcp/preflight.json`, then run the read-only check:

```powershell
pwsh -NoProfile -File infra/terraform/archive/bootstrap_backend.ps1 -Mode Check
```

If it reports `would_create`, `would_harden_iam`, `would_recover_versioning`, or the combined recovery state, obtain independent approval before the only mutating bootstrap command:

```powershell
pwsh -NoProfile -File infra/terraform/archive/bootstrap_backend.ps1 -Mode Ensure
```

After the backend reports `ready_existing` or a verified mutation result, establish explicit short-lived Terraform authentication immediately before any separately approved remote initialization, plan, or apply. The preferred procedure is:

```powershell
$env:GOOGLE_OAUTH_ACCESS_TOKEN = (& gcloud auth print-access-token --account=admin@motionexp.com).Trim()
try {
    if ([string]::IsNullOrWhiteSpace($env:GOOGLE_OAUTH_ACCESS_TOKEN)) {
        throw 'gcloud returned an empty access token'
    }
    terraform -chdir=infra/terraform/archive init -reconfigure
    if ($LASTEXITCODE -ne 0) { throw 'terraform init failed' }
    # Run plan or apply here only when each operation has its own approval.
}
finally {
    Remove-Item Env:GOOGLE_OAUTH_ACCESS_TOKEN -ErrorAction SilentlyContinue
}
```

Do not print the token or place it in command arguments, files, transcripts, or logs. Application Default Credentials may be used instead only when the operator produces independently reviewed evidence that ADC resolves to `admin@motionexp.com` for `motionexpaiweb`; the active `gcloud` account alone is not proof of ADC identity.

Any plan produced before this backend configuration—including the prior local-backend `archive.tfplan`—is stale and must never be applied. Create a fresh saved plan only after successful remote initialization, review its resource actions independently, and do not apply without separate authorization.

For code-only validation that must not contact the backend, use:

```powershell
terraform -chdir=infra/terraform/archive init -backend=false
terraform -chdir=infra/terraform/archive fmt -check -recursive
terraform -chdir=infra/terraform/archive validate
terraform -chdir=infra/terraform/archive test
```

The generated `.terraform.lock.hcl` is committed and pins Google provider `7.41.0`; Terraform itself is pinned to `1.15.8` in `versions.tf`. State and plan files remain ignored.
