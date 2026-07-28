# Backend IAM lockout recovery

This runbook is only for the reviewed failure in which the backend bucket already has the exact required metadata, versioning, labels, uniform bucket-level access, public access prevention and soft-delete configuration, but its direct IAM policy contains only:

```text
roles/storage.objectAdmin -> user:admin@motionexp.com
```

That role can manage state objects but cannot read bucket metadata or bucket IAM. The dedicated `recover_backend_iam.ps1` tool restores a durable, bucket-scoped policy without weakening `bootstrap_backend.ps1` or changing the accepted project and organization IAM baseline.

## Recovery invariants

Every phase revalidates the local preflight, exact account/project/organization identity, billing, and the checked-in inherited-IAM acceptance contract. The organization policy must always equal its accepted snapshot. The project policy may be only one of two states:

1. the exact accepted baseline; or
2. that full baseline plus this single conditional binding:

```text
role: roles/storage.admin
member: user:admin@motionexp.com
title: hk-rag-backend-iam-recovery
description: Temporary bucket-scoped access for approved backend IAM recovery.
expression: resource.type == "storage.googleapis.com/Bucket" && resource.name == "projects/_/buckets/motionexpaiweb-880586285913-hk-movie-rag-tfstate"
```

The resource-type guard is required before the resource-name comparison. The temporary role is never placed in bucket IAM, and `roles/storage.legacyBucketOwner` is never granted at project scope.

Project IAM changes replace the full policy with policy version 3 and the current live etag. Bucket IAM repair uses the current bucket IAM etag. Each mutating phase performs at most one write. Propagation is handled only by bounded, read-only probes; a write is never repeated automatically. Only the exact observed permission-denied messages for `storage.buckets.get` and `storage.buckets.getIamPolicy` are treated as propagation. Generic 403, mixed errors, unknown policies, unrelated drift and probe exhaustion fail closed.

Temporary policy files use unpredictable names, remain open with read-only sharing while `gcloud` reads them, contain no token or credential, and are closed and removed in `finally`. The tool performs no raw HTTP request and never acquires or prints an OAuth token.

## Phased procedure

Run every command from the repository root. Review the JSON report and audit evidence after each phase before continuing. The default is read-only:

```powershell
pwsh -NoProfile -File infra/terraform/archive/recover_backend_iam.ps1 -Mode Check
```

For the accepted baseline plus inaccessible bucket, `Check` reports `requires_temporary_grant`. Grant the exact temporary conditional binding:

```powershell
pwsh -NoProfile -File infra/terraform/archive/recover_backend_iam.ps1 -Mode GrantTemporary
```

The phase waits for the exact temporary project policy and bucket access using read-only probes, then requires either the exact object-admin-only lockout policy or the already repaired durable policy. A successful unrepaired result is `temporary_granted`.

Repair the direct bucket policy:

```powershell
pwsh -NoProfile -File infra/terraform/archive/recover_backend_iam.ps1 -Mode RepairBucket
```

Before its single write, this phase requires the exact temporary project policy, exact bucket metadata, and exact object-admin-only direct policy. It sets and verifies exactly:

```text
roles/storage.legacyBucketOwner -> user:admin@motionexp.com
roles/storage.objectAdmin -> user:admin@motionexp.com
```

Revoke the temporary project binding only after the durable bucket target is verified:

```powershell
pwsh -NoProfile -File infra/terraform/archive/recover_backend_iam.ps1 -Mode RevokeTemporary
```

This phase writes the full accepted project baseline with the current etag, waits for exact baseline visibility, then freshly verifies the project baseline, organization acceptance, bucket metadata and durable bucket policy. The only successful terminal status is `recovery_complete`. Rerunning `RevokeTemporary` after completion is read-only and verifies the same terminal state.

After recovery, run the normal bootstrap check:

```powershell
pwsh -NoProfile -File infra/terraform/archive/bootstrap_backend.ps1 -Mode Check
```

It must report `ready_existing` before any Terraform initialization, plan or apply. Do not proceed if any recovery phase fails. Inspect the current policies and Cloud Audit Logs; do not broaden the condition, add convenience members, manually retry a write, or update the acceptance snapshot merely to bypass a failure.
