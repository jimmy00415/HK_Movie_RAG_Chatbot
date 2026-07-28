from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        "iam": {"bindings": []},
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
elif args[:3] == ["auth", "print-access-token", "--account=admin@motionexp.com"]:
    print("fake-access-token")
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
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps(state["bucket"]))
elif args[:3] == ["storage", "buckets", "update"]:
    state["bucket"]["versioning"] = {"enabled": True}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps(state["bucket"]))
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
    api_log_path = tmp_path / "api_calls.jsonl"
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

    class StorageApiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            api_call = {
                "authorization": self.headers.get("Authorization"),
                "body": body,
                "path": self.path,
            }
            with api_log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(api_call) + "\n")
            current_state = json.loads(state_path.read_text(encoding="utf-8"))
            current_state["bucket_status"] = "exists"
            current_state["bucket"] = {**body, "projectNumber": PROJECT_NUMBER}
            state_path.write_text(json.dumps(current_state), encoding="utf-8")
            response = json.dumps(current_state["bucket"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    api_server = ThreadingHTTPServer(("127.0.0.1", 0), StorageApiHandler)
    api_thread = threading.Thread(target=api_server.serve_forever, daemon=True)
    api_thread.start()
    try:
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
                "-StorageApiBaseUri",
                f"http://127.0.0.1:{api_server.server_port}/storage/v1",
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
    finally:
        api_server.shutdown()
        api_server.server_close()
        api_thread.join(timeout=5)
    assert "A parameter cannot be found" not in completed.stderr
    calls = []
    if log_path.exists():
        calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    final_state = json.loads(state_path.read_text(encoding="utf-8"))
    final_state["test_api_calls"] = []
    if api_log_path.exists():
        final_state["test_api_calls"] = [
            json.loads(line) for line in api_log_path.read_text(encoding="utf-8").splitlines()
        ]
    return completed, calls, final_state


def _mutating_calls(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if call[:3] in (
        ["storage", "buckets", "create"],
        ["storage", "buckets", "update"],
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
    assert _mutating_calls(calls) == []
    assert final_state["test_api_calls"] == [
        {
            "authorization": "Bearer fake-access-token",
            "body": {
                "iamConfiguration": {
                    "publicAccessPrevention": "enforced",
                    "uniformBucketLevelAccess": {"enabled": True},
                },
                "labels": {
                    "managed-by": "hk-rag-backend-bootstrap",
                    "purpose": "terraform-state",
                },
                "location": "US-CENTRAL1",
                "name": BACKEND_BUCKET,
                "softDeletePolicy": {"retentionDurationSeconds": "604800"},
                "versioning": {"enabled": True},
            },
            "path": "/storage/v1/b?project=motionexpaiweb&projection=full",
        }
    ]
    assert final_state["bucket"] == _valid_bucket()


def test_existing_compatible_bucket_is_idempotent(tmp_path: Path) -> None:
    completed, calls, _ = _run_bootstrap(tmp_path, mode="Ensure")

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "ready_existing"
    assert _mutating_calls(calls) == []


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
