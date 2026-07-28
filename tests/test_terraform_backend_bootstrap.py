from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import hcl2
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_DIR = REPO_ROOT / "infra" / "terraform" / "archive"
BOOTSTRAP_SCRIPT = ARCHIVE_DIR / "bootstrap_backend.ps1"
BACKEND_BUCKET = "motionexpaiweb-880586285913-hk-movie-rag-tfstate"
BACKEND_URI = f"gs://{BACKEND_BUCKET}"
PROJECT_ID = "motionexpaiweb"
PROJECT_NUMBER = "880586285913"
ACCOUNT = "admin@motionexp.com"


def _load_hcl(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        return hcl2.load(handle)


def _unquote(value: str) -> str:
    return value[1:-1] if value.startswith('"') and value.endswith('"') else value


def _resource(document: dict[str, Any], resource_type: str, name: str) -> dict[str, Any]:
    for resource in document["resource"]:
        typed = resource.get(f'"{resource_type}"')
        if typed and f'"{name}"' in typed:
            return typed[f'"{name}"']
    raise AssertionError(f"missing Terraform resource {resource_type}.{name}")


def test_archive_stack_uses_the_dedicated_remote_backend() -> None:
    document = _load_hcl(ARCHIVE_DIR / "versions.tf")
    terraform = document["terraform"][0]

    backend = terraform["backend"][0]['"gcs"']

    assert _unquote(backend["bucket"]) == BACKEND_BUCKET
    assert _unquote(backend["prefix"]) == "hk-movie-rag/archive"


def test_archive_bucket_cannot_be_destroyed_by_terraform() -> None:
    bucket = _resource(
        _load_hcl(ARCHIVE_DIR / "main.tf"), "google_storage_bucket", "source_archive"
    )

    assert bucket["lifecycle"][0]["prevent_destroy"] is True


def test_provider_lock_is_tracked_and_pins_google_provider() -> None:
    lock_path = ARCHIVE_DIR / ".terraform.lock.hcl"
    ignored = subprocess.run(
        ["git", "check-ignore", str(lock_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert ignored.returncode == 1
    lock = _load_hcl(lock_path)
    provider = lock["provider"][0]['"registry.terraform.io/hashicorp/google"']
    assert _unquote(provider["version"]) == "7.41.0"
    assert _unquote(provider["constraints"]) == "7.41.0"
    assert provider["hashes"]


def _valid_preflight() -> dict[str, Any]:
    return {
        "active_account": ACCOUNT,
        "active_project": PROJECT_ID,
        "billing_enabled": True,
        "blockers": [],
        "project_lifecycle": "ACTIVE",
        "project_number": PROJECT_NUMBER,
        "ready_for_archive": True,
    }


def _valid_bucket() -> dict[str, Any]:
    return {
        "name": BACKEND_BUCKET,
        "projectNumber": PROJECT_NUMBER,
        "location": "US-CENTRAL1",
        "iamConfiguration": {
            "uniformBucketLevelAccess": {"enabled": True},
            "publicAccessPrevention": "enforced",
        },
        "versioning": {"enabled": True},
        "softDeletePolicy": {"retentionDurationSeconds": "604800"},
        "labels": {
            "managed-by": "hk-rag-backend-bootstrap",
            "purpose": "terraform-state",
        },
    }


def _target_iam(*, etag: str = "target-etag") -> dict[str, Any]:
    return {
        "bindings": [
            {
                "role": "roles/storage.objectAdmin",
                "members": [f"user:{ACCOUNT}"],
            }
        ],
        "etag": etag,
        "version": 1,
    }


def _default_iam(
    *, project_number: str = PROJECT_NUMBER, etag: str = "default-etag"
) -> dict[str, Any]:
    return {
        "bindings": [
            {
                "role": "roles/storage.legacyBucketOwner",
                "members": [
                    f"projectEditor:{project_number}",
                    f"projectOwner:{project_number}",
                ],
            },
            {
                "role": "roles/storage.legacyBucketReader",
                "members": [f"projectViewer:{project_number}"],
            },
            {
                "role": "roles/storage.legacyObjectOwner",
                "members": [
                    f"projectEditor:{project_number}",
                    f"projectOwner:{project_number}",
                ],
            },
            {
                "role": "roles/storage.legacyObjectReader",
                "members": [f"projectViewer:{project_number}"],
            },
        ],
        "etag": etag,
        "version": 1,
    }


def _valid_state() -> dict[str, Any]:
    return {
        "account": ACCOUNT,
        "configured_account": ACCOUNT,
        "configured_project": PROJECT_ID,
        "project": {
            "projectId": PROJECT_ID,
            "projectNumber": PROJECT_NUMBER,
            "lifecycleState": "ACTIVE",
        },
        "billing": {"billingEnabled": True, "projectId": PROJECT_ID},
        "bucket_status": "exists",
        "bucket": _valid_bucket(),
        "iam": _target_iam(),
    }


FAKE_GCLOUD = r'''
import json
import os
from pathlib import Path
import sys

state_path = Path(os.environ["FAKE_GCLOUD_STATE"])
log_path = Path(os.environ["FAKE_GCLOUD_LOG"])
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\n")

if args[:2] == ["auth", "list"]:
    print(json.dumps([{"account": state["account"], "status": "ACTIVE"}]))
elif args[:2] == ["config", "list"]:
    print(json.dumps({"core": {
        "account": state["configured_account"],
        "project": state["configured_project"],
    }}))
elif args[:2] == ["projects", "describe"]:
    print(json.dumps(state["project"]))
elif args[:3] == ["billing", "projects", "describe"]:
    print(json.dumps(state["billing"]))
elif args[:3] == ["storage", "buckets", "describe"]:
    if state["bucket_status"] == "absent":
        print("ERROR: HTTPError 404: The specified bucket does not exist.", file=sys.stderr)
        raise SystemExit(1)
    if state["bucket_status"] == "forbidden":
        print(
            "ERROR: HTTPError 403: The bucket does not exist or you do not have access.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    print(json.dumps(state["bucket"]))
elif args[:3] == ["storage", "buckets", "get-iam-policy"]:
    print(json.dumps(state["iam"]))
elif args[:3] == ["storage", "buckets", "create"]:
    if state["bucket_status"] != "absent":
        print("ERROR: bucket already exists", file=sys.stderr)
        raise SystemExit(1)
    state["bucket_status"] = "exists"
    state["bucket"] = {
        "name": "motionexpaiweb-880586285913-hk-movie-rag-tfstate",
        "projectNumber": "880586285913",
        "location": "US-CENTRAL1",
        "iamConfiguration": {
            "uniformBucketLevelAccess": {"enabled": True},
            "publicAccessPrevention": "enforced",
        },
        "versioning": {"enabled": False},
        "softDeletePolicy": {"retentionDurationSeconds": "604800"},
    }
    state["iam"] = {
        "bindings": [
            {
                "role": "roles/storage.legacyBucketOwner",
                "members": [
                    "projectEditor:880586285913",
                    "projectOwner:880586285913",
                ],
            },
            {
                "role": "roles/storage.legacyBucketReader",
                "members": ["projectViewer:880586285913"],
            },
            {
                "role": "roles/storage.legacyObjectOwner",
                "members": [
                    "projectEditor:880586285913",
                    "projectOwner:880586285913",
                ],
            },
            {
                "role": "roles/storage.legacyObjectReader",
                "members": ["projectViewer:880586285913"],
            },
        ],
        "etag": "default-etag",
        "version": 1,
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps(state["bucket"]))
elif args[:3] == ["storage", "buckets", "update"]:
    if "--versioning" in args:
        state["bucket"]["versioning"] = {"enabled": True}
    labels_file = next(
        (arg.removeprefix("--labels-file=") for arg in args
         if arg.startswith("--labels-file=")),
        None,
    )
    if labels_file is not None:
        labels_path = Path(labels_file)
        labels = json.loads(labels_path.read_text(encoding="utf-8-sig"))
        try:
            with labels_path.open("a", encoding="utf-8"):
                pass
            write_blocked = False
        except PermissionError:
            write_blocked = True
        try:
            labels_path.unlink()
            delete_blocked = False
        except PermissionError:
            delete_blocked = True
        state.setdefault("file_probes", []).append(
            {
                "delete_blocked": delete_blocked,
                "kind": "labels",
                "path": str(labels_path),
                "write_blocked": write_blocked,
            }
        )
        state["bucket"]["labels"] = labels
    if state.get("update_failure"):
        state_path.write_text(json.dumps(state), encoding="utf-8")
        print("ERROR: simulated bucket update failure", file=sys.stderr)
        raise SystemExit(1)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps(state["bucket"]))
elif args[:3] == ["storage", "buckets", "set-iam-policy"]:
    policy_path = Path(args[4])
    requested_etag = next(
        (arg.removeprefix("--etag=") for arg in args if arg.startswith("--etag=")),
        None,
    )
    if requested_etag != state["iam"].get("etag"):
        print("ERROR: IAM etag precondition failed", file=sys.stderr)
        raise SystemExit(1)
    policy = json.loads(policy_path.read_text(encoding="utf-8-sig"))
    try:
        with policy_path.open("a", encoding="utf-8"):
            pass
        write_blocked = False
    except PermissionError:
        write_blocked = True
    try:
        policy_path.unlink()
        delete_blocked = False
    except PermissionError:
        delete_blocked = True
    state.setdefault("file_probes", []).append(
        {
            "delete_blocked": delete_blocked,
            "kind": "iam-policy",
            "path": str(policy_path),
            "write_blocked": write_blocked,
        }
    )
    state.setdefault("policy_writes", []).append(
        {"etag": requested_etag, "path": str(policy_path), "policy": policy}
    )
    if state.get("set_iam_failure"):
        state_path.write_text(json.dumps(state), encoding="utf-8")
        print("ERROR: simulated IAM policy update failure", file=sys.stderr)
        raise SystemExit(1)
    state["iam"] = {**policy, "etag": "target-etag-after-set"}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps(state["iam"]))
else:
    print(f"unexpected fake gcloud argv: {args!r}", file=sys.stderr)
    raise SystemExit(2)
'''


def _run_bootstrap(
    tmp_path: Path,
    *,
    mode: str = "Check",
    preflight: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], dict[str, Any]]:
    assert BOOTSTRAP_SCRIPT.exists(), "backend bootstrap script is missing"
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    assert powershell is not None, "PowerShell is required for backend bootstrap tests"

    preflight_path = tmp_path / "preflight.json"
    state_path = tmp_path / "state.json"
    log_path = tmp_path / "calls.jsonl"
    fake_python = tmp_path / "fake_gcloud.py"
    fake_command = tmp_path / "gcloud.cmd"
    preflight_path.write_text(json.dumps(preflight or _valid_preflight()), encoding="utf-8")
    state_path.write_text(json.dumps(state or _valid_state()), encoding="utf-8")
    fake_python.write_text(FAKE_GCLOUD, encoding="utf-8")
    fake_command.write_text(
        f'@echo off\r\n"{sys.executable}" "%~dp0fake_gcloud.py" %*\r\n',
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["FAKE_GCLOUD_STATE"] = str(state_path)
    env["FAKE_GCLOUD_LOG"] = str(log_path)

    completed = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-File",
            str(BOOTSTRAP_SCRIPT),
            "-Mode",
            mode,
            "-PreflightPath",
            str(preflight_path),
            "-GcloudExecutable",
            str(fake_command),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )
    assert "A parameter cannot be found" not in completed.stderr
    calls = []
    if log_path.exists():
        calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    final_state = json.loads(state_path.read_text(encoding="utf-8"))
    return completed, calls, final_state


def _mutating_calls(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if call[:3] in (
        ["storage", "buckets", "create"],
        ["storage", "buckets", "update"],
        ["storage", "buckets", "set-iam-policy"],
    )]


def test_check_mode_reports_absent_bucket_without_mutating(tmp_path: Path) -> None:
    state = _valid_state()
    state["bucket_status"] = "absent"

    completed, calls, final_state = _run_bootstrap(tmp_path, state=state)

    assert completed.returncode == 0, completed.stderr
    report = json.loads(completed.stdout)
    assert report == {
        "bucket": BACKEND_BUCKET,
        "mode": "Check",
        "mutated": False,
        "status": "would_create",
    }
    assert _mutating_calls(calls) == []
    assert final_state["bucket_status"] == "absent"


def test_ensure_mode_creates_only_the_exact_bucket_and_post_verifies(tmp_path: Path) -> None:
    state = _valid_state()
    state["bucket_status"] = "absent"

    completed, calls, final_state = _run_bootstrap(tmp_path, mode="Ensure", state=state)

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "created"
    mutating_calls = _mutating_calls(calls)
    assert mutating_calls[0] == [
        "storage",
        "buckets",
        "create",
        BACKEND_URI,
        f"--project={PROJECT_ID}",
        f"--account={ACCOUNT}",
        "--location=US-CENTRAL1",
        "--uniform-bucket-level-access",
        "--public-access-prevention",
        "--soft-delete-duration=7d",
        "--quiet",
        "--format=json",
    ]
    assert mutating_calls[1][:7] == [
        "storage",
        "buckets",
        "update",
        BACKEND_URI,
        f"--project={PROJECT_ID}",
        f"--account={ACCOUNT}",
        "--versioning",
    ]
    assert mutating_calls[1][-2:] == ["--quiet", "--format=json"]
    labels_file_arg = mutating_calls[1][7]
    assert labels_file_arg.startswith("--labels-file=")
    assert not Path(labels_file_arg.removeprefix("--labels-file=")).exists()
    assert mutating_calls[2][:5] == [
        "storage",
        "buckets",
        "set-iam-policy",
        BACKEND_URI,
        final_state["policy_writes"][0]["path"],
    ]
    assert mutating_calls[2][5:] == [
        f"--project={PROJECT_ID}",
        f"--account={ACCOUNT}",
        "--etag=default-etag",
        "--quiet",
        "--format=json",
    ]
    assert final_state["policy_writes"][0]["policy"] == {
        "bindings": [
            {
                "members": [f"user:{ACCOUNT}"],
                "role": "roles/storage.objectAdmin",
            }
        ],
        "version": 1,
    }
    assert not Path(final_state["policy_writes"][0]["path"]).exists()
    assert [
        {key: probe[key] for key in ("kind", "write_blocked", "delete_blocked")}
        for probe in final_state["file_probes"]
    ] == [
        {"kind": "labels", "write_blocked": True, "delete_blocked": True},
        {"kind": "iam-policy", "write_blocked": True, "delete_blocked": True},
    ]
    assert not any(call[:2] == ["auth", "print-access-token"] for call in calls)
    assert final_state["bucket"] == _valid_bucket()
    assert final_state["iam"] == _target_iam(etag="target-etag-after-set")


def test_bootstrap_interface_has_no_storage_api_endpoint_override() -> None:
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    assert powershell is not None, "PowerShell is required for backend bootstrap tests"

    completed = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-Command",
            (
                f"(Get-Command '{BOOTSTRAP_SCRIPT}').Parameters.Keys "
                "| ConvertTo-Json -Compress"
            ),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30,
    )

    assert completed.returncode == 0, completed.stderr
    assert "StorageApiBaseUri" not in json.loads(completed.stdout)


def test_bootstrap_contains_no_raw_token_or_http_transport_path() -> None:
    source = BOOTSTRAP_SCRIPT.read_text(encoding="utf-8")

    for forbidden in (
        "Invoke-RestMethod",
        "Invoke-WebRequest",
        "print-access-token",
        "Authorization",
        "Bearer ",
        "StorageApiBaseUri",
    ):
        assert forbidden not in source


def test_existing_compatible_bucket_is_idempotent(tmp_path: Path) -> None:
    completed, calls, _ = _run_bootstrap(tmp_path, mode="Ensure")

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "ready_existing"
    assert _mutating_calls(calls) == []


def test_check_mode_reports_exact_default_iam_without_mutating(tmp_path: Path) -> None:
    state = _valid_state()
    state["iam"] = _default_iam()
    state["iam"]["bindings"].reverse()
    state["iam"]["bindings"][-1]["members"].reverse()

    completed, calls, final_state = _run_bootstrap(tmp_path, state=state)

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "would_harden_iam"
    assert _mutating_calls(calls) == []
    assert final_state["iam"] == state["iam"]


def test_ensure_mode_hardens_exact_default_iam_with_etag(tmp_path: Path) -> None:
    state = _valid_state()
    state["iam"] = _default_iam()

    completed, calls, final_state = _run_bootstrap(
        tmp_path, mode="Ensure", state=state
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "hardened_iam"
    assert len(_mutating_calls(calls)) == 1
    set_call = _mutating_calls(calls)[0]
    assert set_call[:4] == [
        "storage",
        "buckets",
        "set-iam-policy",
        BACKEND_URI,
    ]
    assert set_call[5:] == [
        f"--project={PROJECT_ID}",
        f"--account={ACCOUNT}",
        "--etag=default-etag",
        "--quiet",
        "--format=json",
    ]
    assert final_state["policy_writes"] == [
        {
            "etag": "default-etag",
            "path": set_call[4],
            "policy": {
                "bindings": [
                    {
                        "members": [f"user:{ACCOUNT}"],
                        "role": "roles/storage.objectAdmin",
                    }
                ],
                "version": 1,
            },
        }
    ]
    assert not Path(set_call[4]).exists()
    assert final_state["iam"] == _target_iam(etag="target-etag-after-set")


def test_transient_iam_policy_file_is_removed_when_gcloud_fails(
    tmp_path: Path,
) -> None:
    state = _valid_state()
    state["iam"] = _default_iam()
    state["set_iam_failure"] = True

    completed, _, final_state = _run_bootstrap(tmp_path, mode="Ensure", state=state)

    assert completed.returncode != 0
    assert len(final_state["policy_writes"]) == 1
    assert not Path(final_state["policy_writes"][0]["path"]).exists()


def test_transient_labels_file_is_removed_when_gcloud_fails(tmp_path: Path) -> None:
    state = _valid_state()
    state["bucket_status"] = "absent"
    state["update_failure"] = True

    completed, _, final_state = _run_bootstrap(tmp_path, mode="Ensure", state=state)

    assert completed.returncode != 0
    labels_probe = next(
        probe for probe in final_state["file_probes"] if probe["kind"] == "labels"
    )
    assert not Path(labels_probe["path"]).exists()


def test_check_mode_reports_combined_versioning_and_iam_recovery(
    tmp_path: Path,
) -> None:
    state = _valid_state()
    state["bucket"]["versioning"]["enabled"] = False
    state["iam"] = _default_iam()

    completed, calls, final_state = _run_bootstrap(tmp_path, state=state)

    assert completed.returncode == 0, completed.stderr
    assert (
        json.loads(completed.stdout)["status"]
        == "would_recover_versioning_and_harden_iam"
    )
    assert _mutating_calls(calls) == []
    assert final_state["bucket"]["versioning"]["enabled"] is False
    assert final_state["iam"] == state["iam"]


def test_ensure_mode_recovers_versioning_before_hardening_iam(
    tmp_path: Path,
) -> None:
    state = _valid_state()
    state["bucket"]["versioning"]["enabled"] = False
    state["iam"] = _default_iam()

    completed, calls, final_state = _run_bootstrap(
        tmp_path, mode="Ensure", state=state
    )

    assert completed.returncode == 0, completed.stderr
    assert (
        json.loads(completed.stdout)["status"]
        == "recovered_versioning_and_hardened_iam"
    )
    assert [call[2] for call in _mutating_calls(calls)] == [
        "update",
        "set-iam-policy",
    ]
    assert final_state["bucket"]["versioning"]["enabled"] is True
    assert final_state["iam"] == _target_iam(etag="target-etag-after-set")


def _incompatible_iam_cases() -> list[dict[str, Any]]:
    outsider = _target_iam()
    outsider["bindings"][0]["members"].append("user:outsider@example.com")
    arbitrary_role = _target_iam()
    arbitrary_role["bindings"][0]["role"] = "roles/storage.admin"
    missing_binding = _default_iam()
    missing_binding["bindings"].pop()
    extra_binding = _default_iam()
    extra_binding["bindings"].append(
        {"role": "roles/storage.objectViewer", "members": [f"user:{ACCOUNT}"]}
    )
    missing_member = _default_iam()
    missing_member["bindings"][0]["members"].pop()
    extra_member = _default_iam()
    extra_member["bindings"][1]["members"].append("user:outsider@example.com")
    wrong_project = _default_iam(project_number="999999999999")
    conditional = _target_iam()
    conditional["bindings"][0]["condition"] = {
        "title": "unexpected",
        "expression": "request.time < timestamp('2030-01-01T00:00:00Z')",
    }
    extra_envelope = _target_iam()
    extra_envelope["auditConfigs"] = []
    return [
        outsider,
        arbitrary_role,
        missing_binding,
        extra_binding,
        missing_member,
        extra_member,
        wrong_project,
        conditional,
        extra_envelope,
    ]


@pytest.mark.parametrize("iam", _incompatible_iam_cases())
def test_noncanonical_bucket_iam_fails_closed_without_mutating(
    tmp_path: Path, iam: dict[str, Any]
) -> None:
    state = _valid_state()
    state["iam"] = iam

    completed, calls, final_state = _run_bootstrap(
        tmp_path, mode="Ensure", state=state
    )

    assert completed.returncode != 0
    assert _mutating_calls(calls) == []
    assert final_state["iam"] == iam


def test_partial_labeled_bucket_is_recovered_with_versioning_only(tmp_path: Path) -> None:
    state = _valid_state()
    state["bucket"]["versioning"]["enabled"] = False

    completed, calls, final_state = _run_bootstrap(tmp_path, mode="Ensure", state=state)

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "recovered_versioning"
    assert _mutating_calls(calls) == [
        [
            "storage",
            "buckets",
                "update",
                BACKEND_URI,
                f"--project={PROJECT_ID}",
                f"--account={ACCOUNT}",
                "--versioning",
            "--quiet",
            "--format=json",
        ]
    ]
    assert final_state["bucket"]["versioning"]["enabled"] is True


def test_check_mode_reports_partial_labeled_bucket_without_recovering(tmp_path: Path) -> None:
    state = _valid_state()
    state["bucket"]["versioning"]["enabled"] = False

    completed, calls, final_state = _run_bootstrap(tmp_path, state=state)

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "would_recover_versioning"
    assert _mutating_calls(calls) == []
    assert final_state["bucket"]["versioning"]["enabled"] is False


@pytest.mark.parametrize(
    "labels",
    [
        {},
        {"managed-by": "hk-rag-backend-bootstrap"},
        {"managed-by": "forged", "purpose": "terraform-state"},
        {"managed-by": "hk-rag-backend-bootstrap", "purpose": "forged"},
        {
            "managed-by": "hk-rag-backend-bootstrap",
            "purpose": "terraform-state",
            "unexpected": "label",
        },
    ],
)
def test_partial_bucket_with_missing_or_wrong_labels_is_not_recovered(
    tmp_path: Path, labels: dict[str, str]
) -> None:
    state = _valid_state()
    state["bucket"]["versioning"]["enabled"] = False
    state["bucket"]["labels"] = labels

    completed, calls, _ = _run_bootstrap(tmp_path, mode="Ensure", state=state)

    assert completed.returncode != 0
    assert _mutating_calls(calls) == []


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("projectNumber",), "999999999999"),
        (("location",), "US-EAST1"),
        (("iamConfiguration", "uniformBucketLevelAccess", "enabled"), False),
        (("iamConfiguration", "publicAccessPrevention"), "inherited"),
        (("softDeletePolicy", "retentionDurationSeconds"), "1209600"),
        (("retentionPolicy",), {"isLocked": True, "retentionPeriod": "86400"}),
    ],
)
def test_existing_incompatible_bucket_fails_closed(
    tmp_path: Path, path: tuple[str, ...], value: Any
) -> None:
    state = _valid_state()
    target = state["bucket"]
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    completed, calls, _ = _run_bootstrap(tmp_path, mode="Ensure", state=state)

    assert completed.returncode != 0
    assert _mutating_calls(calls) == []


def test_existing_public_iam_member_fails_closed(tmp_path: Path) -> None:
    state = _valid_state()
    state["iam"] = {
        "bindings": [{"role": "roles/storage.objectViewer", "members": ["allUsers"]}]
    }

    completed, calls, _ = _run_bootstrap(tmp_path, mode="Ensure", state=state)

    assert completed.returncode != 0
    assert _mutating_calls(calls) == []


def test_inaccessible_existing_bucket_is_not_treated_as_absent(tmp_path: Path) -> None:
    state = _valid_state()
    state["bucket_status"] = "forbidden"

    completed, calls, _ = _run_bootstrap(tmp_path, mode="Ensure", state=state)

    assert completed.returncode != 0
    assert _mutating_calls(calls) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("active_account", "other@example.com"),
        ("active_project", "wrong-project"),
        ("project_number", "999999999999"),
        ("billing_enabled", False),
        ("project_lifecycle", "DELETE_REQUESTED"),
        ("ready_for_archive", False),
        ("blockers", ["not_ready"]),
    ],
)
def test_invalid_preflight_fails_before_gcloud(
    tmp_path: Path, field: str, value: Any
) -> None:
    preflight = _valid_preflight()
    preflight[field] = value

    completed, calls, _ = _run_bootstrap(tmp_path, preflight=preflight)

    assert completed.returncode != 0
    assert calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("account", "other@example.com"),
        ("configured_account", "other@example.com"),
        ("configured_project", "wrong-project"),
    ],
)
def test_live_identity_mismatch_fails_before_bucket_access(
    tmp_path: Path, field: str, value: str
) -> None:
    state = _valid_state()
    state[field] = value

    completed, calls, _ = _run_bootstrap(tmp_path, state=state)

    assert completed.returncode != 0
    assert not any(call[:2] == ["storage", "buckets"] for call in calls)


def test_live_project_or_billing_mismatch_fails_before_bucket_access(tmp_path: Path) -> None:
    state = _valid_state()
    state["billing"]["billingEnabled"] = False

    completed, calls, _ = _run_bootstrap(tmp_path, state=state)

    assert completed.returncode != 0
    assert not any(call[:2] == ["storage", "buckets"] for call in calls)
