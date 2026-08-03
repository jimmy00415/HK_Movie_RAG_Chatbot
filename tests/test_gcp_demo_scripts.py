from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
from _gcp_secret_manager_fake import (
    DB_SECRET,
    DEFAULT_DB_SECRET,
    DEFAULT_DEMO_SECRET,
    DEMO_SECRET,
    enabled_payloads,
    secret_manager_server,
)
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "scripts" / "gcp" / "provision-demo.ps1"
DEPLOY = ROOT / "scripts" / "gcp" / "deploy-demo.ps1"
SMOKE = ROOT / "scripts" / "gcp" / "live-smoke.py"


def _powershell() -> str:
    executable = shutil.which("pwsh") or shutil.which("powershell")
    if executable is None:
        pytest.skip("PowerShell is unavailable")
    return executable


@contextmanager
def _provision_sql_admin_server() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    calls: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_POST(self) -> None:
            self._mutation("POST")

        def do_PUT(self) -> None:
            self._mutation("PUT")

        def _mutation(self, method: str) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            calls.append({"method": method, "path": self.path, "body": json.loads(raw)})
            body = json.dumps({"name": "fixture-operation", "status": "DONE"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", calls
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _run_plan(script: Path, tmp_path: Path) -> dict[str, Any]:
    before = sorted(path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*"))
    result = subprocess.run(
        [
            _powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(script),
            "-ProjectId",
            "motionexpaiweb",
            "-Region",
            "us-central1",
            "-PlanOnly",
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    after = sorted(path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*"))
    assert after == before
    assert result.stderr == ""
    return json.loads(result.stdout)


def test_provision_plan_is_deterministic_exact_and_non_mutating(tmp_path: Path) -> None:
    first = _run_plan(PROVISION, tmp_path)
    second = _run_plan(PROVISION, tmp_path)

    assert first == second
    assert first["mode"] == "plan"
    assert first["project_id"] == "motionexpaiweb"
    assert first["region"] == "us-central1"
    assert first["apis"] == [
        "run.googleapis.com",
        "cloudbuild.googleapis.com",
        "artifactregistry.googleapis.com",
        "secretmanager.googleapis.com",
        "sqladmin.googleapis.com",
        "sql-component.googleapis.com",
        "aiplatform.googleapis.com",
        "storage.googleapis.com",
    ]
    assert first["cloud_sql_instance"] == "hk-movie-rag-pg"
    assert first["cloud_sql"] == {
        "database_version": "POSTGRES_16",
        "edition": "ENTERPRISE",
        "tier": "db-g1-small",
        "storage_gb": 10,
        "storage_type": "SSD",
        "availability_type": "ZONAL",
        "storage_auto_resize": False,
        "deletion_protection": True,
    }
    assert first["database"] == "hk_movie_rag"
    assert first["database_user"] == "hk_rag_app"
    assert first["release_bucket"] == ("motionexpaiweb-880586285913-hk-movie-rag-release")
    assert first["artifact_registry"] == "hk-movie-rag"
    assert first["runtime_service_account"] == (
        "hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com"
    )
    assert first["secrets"] == ["hk-rag-db-password", "hk-rag-demo-key"]
    assert first["cloud_run_job"] == "hk-movie-rag-ingest"
    assert first["poster_verify_job"] == "hk-movie-rag-poster-verify"
    assert first["cloud_run_service"] == "hk-movie-rag-demo"
    commands = first["commands"]
    assert commands
    assert all("keys create" not in command for command in commands)
    assert all("--project=motionexpaiweb" in command for command in commands)
    assert sum("Secret Manager v1" in command for command in commands) == 2
    assert all("secrets versions add" not in command for command in commands)
    assert all("--data-file=-" not in command for command in commands)
    serialized = json.dumps(first, sort_keys=True)
    assert "secret-value" not in serialized
    assert "password=" not in serialized.lower()


def test_provision_apply_is_idempotent_when_exact_resources_exist(tmp_path: Path) -> None:
    fake = tmp_path / "fake_gcloud.py"
    fake.write_text(
        """
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_GCLOUD_LOG"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")

key = tuple(item for item in args if not item.startswith("--"))
project = "motionexpaiweb"
member = "serviceAccount:hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com"
responses = {
    ("services", "list"): [{"config": {"name": name}} for name in [
        "run.googleapis.com", "cloudbuild.googleapis.com",
        "artifactregistry.googleapis.com", "secretmanager.googleapis.com",
        "sqladmin.googleapis.com", "sql-component.googleapis.com",
        "aiplatform.googleapis.com", "storage.googleapis.com",
    ]],
    ("iam", "service-accounts", "list"): [
        {"email": f"hk-rag-runtime@{project}.iam.gserviceaccount.com", "disabled": False}
    ],
    ("artifacts", "repositories", "list"): [{
        "name": f"projects/{project}/locations/us-central1/repositories/hk-movie-rag",
        "format": "DOCKER",
    }],
    ("storage", "buckets", "list"): [{
        "name": "motionexpaiweb-880586285913-hk-movie-rag-release",
        "location": "US-CENTRAL1",
        "uniform_bucket_level_access": True,
        "public_access_prevention": "enforced",
    }],
    ("sql", "instances", "list"): [{
        "name": "hk-movie-rag-pg", "databaseVersion": "POSTGRES_16",
        "region": "us-central1", "settings": {
            "edition": "ENTERPRISE", "tier": "db-g1-small", "dataDiskSizeGb": "10",
            "dataDiskType": "PD_SSD", "availabilityType": "ZONAL",
            "storageAutoResize": False, "deletionProtectionEnabled": True,
        },
    }],
    ("secrets", "list"): [
        {"name": f"projects/{project}/secrets/hk-rag-db-password", "replication": {"automatic": {}}},
        {"name": f"projects/{project}/secrets/hk-rag-demo-key", "replication": {"automatic": {}}},
    ],
    ("secrets", "versions", "list", "hk-rag-db-password"): [
        {"name": "1", "state": "ENABLED"}
    ],
    ("secrets", "versions", "list", "hk-rag-demo-key"): [
        {"name": "1", "state": "ENABLED"}
    ],
    ("secrets", "versions", "access", "latest"): "db-secret-value",
    ("secrets", "describe", "hk-rag-db-password"): {"replication": {"automatic": {}}},
    ("secrets", "describe", "hk-rag-demo-key"): {"replication": {"automatic": {}}},
    ("sql", "databases", "list"): [{"name": "hk_movie_rag"}],
    ("sql", "users", "list"): [{"name": "hk_rag_app", "type": "BUILT_IN"}],
    ("auth", "print-access-token"): "fake-access-token",
    ("projects", "get-iam-policy", project): {"bindings": [
        {"role": "roles/aiplatform.user", "members": [member]},
        {"role": "roles/cloudsql.client", "members": [member]},
    ]},
    ("storage", "buckets", "get-iam-policy", "gs://motionexpaiweb-880586285913-hk-movie-rag-release"): {
        "bindings": [{"role": "roles/storage.objectViewer", "members": [member]}]
    },
    ("secrets", "get-iam-policy", "hk-rag-db-password"): {
        "bindings": [{"role": "roles/secretmanager.secretAccessor", "members": [member]}]
    },
    ("secrets", "get-iam-policy", "hk-rag-demo-key"): {
        "bindings": [{"role": "roles/secretmanager.secretAccessor", "members": [member]}]
    },
}
if key not in responses:
    print(json.dumps({"unexpected": args}), file=sys.stderr)
    raise SystemExit(9)
print("gcloud informational stderr", file=sys.stderr)
value = responses[key]
print(value if isinstance(value, str) else json.dumps(value))
""".strip()
        + "\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        (tmp_path / "gcloud.ps1").write_text(
            f'& "{sys.executable}" "{fake}" @args\nexit $LASTEXITCODE\n', encoding="utf-8"
        )
    else:
        shim = tmp_path / "gcloud"
        shim.write_text(f"#!{sys.executable}\nexec(open({str(fake)!r}).read())\n", encoding="utf-8")
        shim.chmod(0o755)
    log = tmp_path / "gcloud-log.jsonl"
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"
    env["FAKE_GCLOUD_LOG"] = str(log)
    with (
        _provision_sql_admin_server() as (endpoint, api_calls),
        secret_manager_server() as (
            secret_endpoint,
            _,
        ),
    ):
        env["RAG_DEMO_ALLOW_TEST_SQL_ADMIN_API"] = "1"
        env["RAG_DEMO_TEST_SQL_ADMIN_API_BASE_URI"] = endpoint
        env["RAG_DEMO_ALLOW_TEST_SECRET_MANAGER_API"] = "1"
        env["RAG_DEMO_TEST_SECRET_MANAGER_API_BASE_URI"] = secret_endpoint
        result = subprocess.run(
            [
                _powershell(),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(PROVISION),
                "-ProjectId",
                "motionexpaiweb",
                "-Region",
                "us-central1",
                "-Apply",
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    assert DEFAULT_DB_SECRET.decode() not in result.stdout + result.stderr
    assert json.loads(result.stdout)["status"] == "applied"
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    forbidden_mutating = {
        ("services", "enable"),
        ("iam", "service-accounts", "create"),
        ("artifacts", "repositories", "create"),
        ("storage", "buckets", "create"),
        ("sql", "instances", "create"),
        ("secrets", "create"),
        ("sql", "databases", "create"),
    }
    assert not any(
        tuple(call[: len(prefix)]) == prefix for call in calls for prefix in forbidden_mutating
    )
    assert not any(call[:3] == ["sql", "users", "create"] for call in calls)
    assert not any(call[:3] == ["sql", "users", "set-password"] for call in calls)
    assert [call["method"] for call in api_calls] == ["PUT"]
    assert api_calls[0]["body"]["password"] == DEFAULT_DB_SECRET.decode()
    assert all(not argument.startswith("--password") for call in calls for argument in call)
    assert all(DEFAULT_DB_SECRET.decode() not in argument for call in calls for argument in call)


@pytest.mark.parametrize("scenario", ["fresh", "partial"])
def test_provision_apply_converges_fresh_and_partial_without_secret_argv(
    tmp_path: Path, scenario: str
) -> None:
    fake = tmp_path / "fake_provision.py"
    fake.write_text(
        r"""
import json
import os
import sys

args = sys.argv[1:]
key = tuple(item for item in args if not item.startswith("--"))
scenario = os.environ["FAKE_SCENARIO"]
project = "motionexpaiweb"
email = f"hk-rag-runtime@{project}.iam.gserviceaccount.com"
member = f"serviceAccount:{email}"
apis = [
    "run.googleapis.com", "cloudbuild.googleapis.com", "artifactregistry.googleapis.com",
    "secretmanager.googleapis.com", "sqladmin.googleapis.com", "sql-component.googleapis.com",
    "aiplatform.googleapis.com", "storage.googleapis.com",
]
bucket = "motionexpaiweb-880586285913-hk-movie-rag-release"
instance = {
    "name": "hk-movie-rag-pg", "databaseVersion": "POSTGRES_16",
    "region": "us-central1", "connectionName": f"{project}:us-central1:hk-movie-rag-pg",
    "settings": {
        "edition": "ENTERPRISE", "tier": "db-g1-small", "dataDiskSizeGb": "10",
        "dataDiskType": "PD_SSD",
        "availabilityType": "ZONAL", "storageAutoResize": False,
        "deletionProtectionEnabled": True,
    },
}
bucket_value = {
    "name": bucket, "location": "US-CENTRAL1", "uniform_bucket_level_access": True,
    "public_access_prevention": "enforced",
}
secret_value = {"replication": {"automatic": {}}}
unconditional_project = {"bindings": [
    {"role": "roles/aiplatform.user", "members": [member]},
    {"role": "roles/cloudsql.client", "members": [member]},
]}
unconditional_bucket = {"bindings": [
    {"role": "roles/storage.objectViewer", "members": [member]}
]}
unconditional_secret = {"bindings": [
    {"role": "roles/secretmanager.secretAccessor", "members": [member]}
]}
partial = scenario == "partial"
responses = {
    ("services", "list"): [{"config": {"name": name}} for name in apis] if partial else [],
    ("iam", "service-accounts", "list"): [{"email": email, "disabled": False}] if partial else [],
    ("artifacts", "repositories", "list"): [{
        "name": f"projects/{project}/locations/us-central1/repositories/hk-movie-rag",
        "format": "DOCKER",
    }] if partial else [],
    ("storage", "buckets", "list"): [bucket_value] if partial else [],
    ("storage", "buckets", "describe", f"gs://{bucket}"): bucket_value,
    ("sql", "instances", "list"): [instance] if partial else [],
    ("sql", "instances", "describe", "hk-movie-rag-pg"): instance,
    ("secrets", "list"): [
        {"name": f"projects/{project}/secrets/hk-rag-db-password"},
        {"name": f"projects/{project}/secrets/hk-rag-demo-key"},
    ] if partial else [],
    ("secrets", "describe", "hk-rag-db-password"): secret_value,
    ("secrets", "describe", "hk-rag-demo-key"): secret_value,
    ("secrets", "versions", "list", "hk-rag-db-password"): (
        [{"name": "1", "state": "ENABLED"}] if partial else []
    ),
    ("secrets", "versions", "list", "hk-rag-demo-key"): (
        [{"name": "1", "state": "ENABLED"}] if partial else []
    ),
    ("secrets", "versions", "access", "latest"): "db-secret-value",
    ("sql", "databases", "list"): [{"name": "hk_movie_rag"}] if partial else [],
    ("sql", "users", "list"): [],
    ("auth", "print-access-token"): "fake-access-token",
    ("projects", "get-iam-policy", project): unconditional_project if partial else {"bindings": []},
    ("storage", "buckets", "get-iam-policy", f"gs://{bucket}"): (
        unconditional_bucket if partial else {"bindings": []}
    ),
    ("secrets", "get-iam-policy", "hk-rag-db-password"): (
        unconditional_secret if partial else {"bindings": []}
    ),
    ("secrets", "get-iam-policy", "hk-rag-demo-key"): (
        unconditional_secret if partial else {"bindings": []}
    ),
}
mutating = {
    ("services", "enable"), ("iam", "service-accounts", "create"),
    ("artifacts", "repositories", "create"), ("storage", "buckets", "create"),
    ("sql", "instances", "create"), ("secrets", "create"),
    ("secrets", "versions", "add"), ("sql", "databases", "create"),
    ("projects", "add-iam-policy-binding"),
    ("storage", "buckets", "add-iam-policy-binding"),
    ("secrets", "add-iam-policy-binding"),
}
stdin_kind = None
if key[:3] == ("secrets", "versions", "add"):
    value = sys.stdin.read()
    assert value and "\n" not in value and "\r" not in value
    stdin_kind = "secret-version"
with open(os.environ["FAKE_GCLOUD_LOG"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps({
        "args": args,
        "stdin_kind": stdin_kind,
        "ambient_google": {
            name: os.environ.get(name)
            for name in ("GOOGLE_API_KEY", "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_PROJECT")
        },
        "test_scenario": os.environ.get("FAKE_SCENARIO"),
    }) + "\n")
if key in responses:
    value = responses[key]
    print(value if isinstance(value, str) else json.dumps(value))
elif any(key[:len(prefix)] == prefix for prefix in mutating):
    print("{}")
else:
    print(json.dumps({"unexpected": args}), file=sys.stderr)
    raise SystemExit(9)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "gcloud.ps1").write_text(
        f'& "{sys.executable}" "{fake}" @args\nexit $LASTEXITCODE\n', encoding="utf-8"
    )
    log = tmp_path / "provision-log.jsonl"
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"
    env["FAKE_GCLOUD_LOG"] = str(log)
    env["FAKE_SCENARIO"] = scenario
    env["GOOGLE_API_KEY"] = "must-not-reach-gcloud"
    env["GOOGLE_CLOUD_LOCATION"] = "wrong-location"
    env["GOOGLE_CLOUD_PROJECT"] = "wrong-project"
    initial_payloads = {
        DB_SECRET: DEFAULT_DB_SECRET if scenario == "partial" else None,
        DEMO_SECRET: DEFAULT_DEMO_SECRET if scenario == "partial" else None,
    }
    with (
        _provision_sql_admin_server() as (endpoint, api_calls),
        secret_manager_server(initial_payloads) as (secret_endpoint, secret_state),
    ):
        env["RAG_DEMO_ALLOW_TEST_SQL_ADMIN_API"] = "1"
        env["RAG_DEMO_TEST_SQL_ADMIN_API_BASE_URI"] = endpoint
        env["RAG_DEMO_ALLOW_TEST_SECRET_MANAGER_API"] = "1"
        env["RAG_DEMO_TEST_SECRET_MANAGER_API_BASE_URI"] = secret_endpoint
        result = subprocess.run(
            [
                _powershell(),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(PROVISION),
                "-ProjectId",
                "motionexpaiweb",
                "-Region",
                "us-central1",
                "-Apply",
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=60,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    database_password = enabled_payloads(secret_state, DB_SECRET)[0].decode()
    assert database_password not in result.stdout + result.stderr
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    calls = [entry["args"] for entry in entries]
    assert all(set(entry["ambient_google"].values()) == {None} for entry in entries)
    assert all(entry["test_scenario"] == scenario for entry in entries)
    assert all(not arg.startswith("--password") for call in calls for arg in call)
    assert all(database_password not in arg for call in calls for arg in call)
    secret_version_list_calls = [
        call for call in calls if call[:3] == ["secrets", "versions", "list"]
    ]
    assert secret_version_list_calls == []
    assert all(
        not argument.startswith("--secret=")
        for call in secret_version_list_calls
        for argument in call
    )
    assert not any(call[:3] == ["sql", "users", "create"] for call in calls)
    assert not any(call[:3] == ["sql", "users", "set-password"] for call in calls)
    assert [call["method"] for call in api_calls] == ["POST"]
    assert api_calls[0]["body"]["password"] == database_password
    if scenario == "fresh":
        service_enable_calls = [call for call in calls if call[:2] == ["services", "enable"]]
        assert service_enable_calls == [
            [
                "services",
                "enable",
                "run.googleapis.com",
                "cloudbuild.googleapis.com",
                "artifactregistry.googleapis.com",
                "secretmanager.googleapis.com",
                "sqladmin.googleapis.com",
                "sql-component.googleapis.com",
                "aiplatform.googleapis.com",
                "storage.googleapis.com",
                "--project=motionexpaiweb",
                "--quiet",
            ]
        ]
        assert [entry["stdin_kind"] for entry in entries].count("secret-version") == 0
        sql_create_calls = [call for call in calls if call[:3] == ["sql", "instances", "create"]]
        assert sql_create_calls == [
            [
                "sql",
                "instances",
                "create",
                "hk-movie-rag-pg",
                "--database-version=POSTGRES_16",
                "--edition=ENTERPRISE",
                "--tier=db-g1-small",
                "--storage-size=10",
                "--storage-type=SSD",
                "--availability-type=zonal",
                "--no-storage-auto-increase",
                "--deletion-protection",
                "--region=us-central1",
                "--project=motionexpaiweb",
                "--quiet",
            ]
        ]
        runtime_member = "serviceAccount:hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com"
        iam_binding_calls = [
            call
            for call in calls
            if call[:2] == ["projects", "add-iam-policy-binding"]
            or call[:3] == ["storage", "buckets", "add-iam-policy-binding"]
            or call[:2] == ["secrets", "add-iam-policy-binding"]
        ]
        assert iam_binding_calls == [
            [
                "projects",
                "add-iam-policy-binding",
                "motionexpaiweb",
                "--member",
                runtime_member,
                "--role=roles/aiplatform.user",
                "--condition=None",
                "--project=motionexpaiweb",
                "--quiet",
            ],
            [
                "projects",
                "add-iam-policy-binding",
                "motionexpaiweb",
                "--member",
                runtime_member,
                "--role=roles/cloudsql.client",
                "--condition=None",
                "--project=motionexpaiweb",
                "--quiet",
            ],
            [
                "storage",
                "buckets",
                "add-iam-policy-binding",
                "gs://motionexpaiweb-880586285913-hk-movie-rag-release",
                "--member",
                runtime_member,
                "--role=roles/storage.objectViewer",
                "--project=motionexpaiweb",
                "--quiet",
            ],
            [
                "secrets",
                "add-iam-policy-binding",
                "hk-rag-db-password",
                "--member",
                runtime_member,
                "--role=roles/secretmanager.secretAccessor",
                "--condition=None",
                "--project=motionexpaiweb",
                "--quiet",
            ],
            [
                "secrets",
                "add-iam-policy-binding",
                "hk-rag-demo-key",
                "--member",
                runtime_member,
                "--role=roles/secretmanager.secretAccessor",
                "--condition=None",
                "--project=motionexpaiweb",
                "--quiet",
            ],
        ]
        assert all(
            not any(argument.startswith("--member=") for argument in call)
            for call in iam_binding_calls
        )
        assert all(
            "hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com" not in call
            for call in iam_binding_calls
        )
    else:
        assert [entry["stdin_kind"] for entry in entries].count("secret-version") == 0
        assert not any(call[:3] == ["sql", "instances", "create"] for call in calls)


def test_deploy_plan_is_deterministic_and_covers_the_release_contract(tmp_path: Path) -> None:
    first = _run_plan(DEPLOY, tmp_path)
    second = _run_plan(DEPLOY, tmp_path)

    assert first == second
    assert first["mode"] == "plan"
    assert first["project_id"] == "motionexpaiweb"
    assert first["region"] == "us-central1"
    assert first["release_id"] == "v1.2-demo"
    assert first["bundle_counts"] == {
        "movies": 4658,
        "poster_rows": 4658,
        "primary_poster_rows": 4658,
        "approved_poster_objects": 4545,
        "unavailable_poster_rows": 113,
        "documents": 2,
        "pdf_passages": 6,
        "embedding_dimension": 768,
    }
    assert first["poster_upload"] == {
        "count": 4545,
        "content_type": "image/webp",
        "destination_prefix": "assets/posters/derived/",
        "public": False,
    }
    assert first["bundle_upload"] == {
        "destination_prefix": "rag/v1.2-demo-mvp1/",
        "immutable_create_only": True,
    }
    assert first["image_template"] == (
        "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo:<git-sha-12>"
    )
    assert first["steps"] == [
        "verify_source_release",
        "build_and_verify_bundle",
        "validate_exact_poster_allowlist",
        "upload_private_release",
        "build_image",
        "deploy_ingest_job",
        "execute_and_wait_ingest_job",
        "require_zero_embedded_and_4664_skipped",
        "deploy_poster_verify_job",
        "execute_and_wait_poster_verify_job",
        "deploy_access_gated_service",
        "emit_redacted_result",
    ]
    assert first["cloud_run_job"] == "hk-movie-rag-ingest"
    assert first["poster_verify_job"] == "hk-movie-rag-poster-verify"
    assert first["cloud_run_service"] == "hk-movie-rag-demo"
    assert first["service_iam"] == "invoker_iam_check_disabled_with_app_access_gate"
    assert first["gcs_publication"] is False
    serialized = json.dumps(first, sort_keys=True)
    assert "RAG_DEMO_ACCESS_KEY=" not in serialized
    assert "DB_PASSWORD=" not in serialized
    assert "delete" not in serialized.lower()


def test_artifact_describe_matches_current_sdk_parser_and_has_no_location_flag() -> None:
    gcloud = shutil.which("gcloud")
    if gcloud is None:
        pytest.skip("gcloud is unavailable")
    help_result = subprocess.run(
        [gcloud, "artifacts", "docker", "images", "describe", "--help"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert help_result.returncode == 0, help_result.stderr
    synopsis = help_result.stdout.split("DESCRIPTION", 1)[0]
    assert "--location" not in synopsis
    deploy_source = DEPLOY.read_text(encoding="utf-8")
    describe_block = deploy_source.split("'artifacts', 'docker', 'images', 'describe'", 1)[1].split(
        ")", 1
    )[0]
    assert "--location" not in describe_block


def test_deploy_rejects_untracked_provenance_but_ignores_gitignored_outputs(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    script_dir = repo / "scripts" / "gcp"
    script_dir.mkdir(parents=True)
    shutil.copy2(DEPLOY, script_dir / DEPLOY.name)
    (repo / "config").mkdir()
    (repo / "config" / "rag_demo.yaml").write_text("fixture: true\n", encoding="utf-8")
    source = repo / "source"
    source.mkdir()
    (source / ".gitkeep").write_text("", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "tests@example.invalid")
    _git(repo, "config", "user.name", "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")
    (repo / "ignored").mkdir()
    (repo / "ignored" / "generated.tmp").write_text("ignored", encoding="utf-8")
    rogue = repo / "rogue.txt"
    rogue.write_text("must fail", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "gcloud.ps1").write_text("exit 99\n", encoding="utf-8")
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    dirty = _run_deploy_apply(script_dir / DEPLOY.name, source, env)
    assert dirty.returncode != 0
    assert "clean worktree" in dirty.stderr

    rogue.unlink()
    ignored_only = _run_deploy_apply(script_dir / DEPLOY.name, source, env)
    assert ignored_only.returncode != 0
    assert "clean worktree" not in ignored_only.stderr


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _run_deploy_apply(
    script: Path, source: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            _powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(script),
            "-ProjectId",
            "motionexpaiweb",
            "-Region",
            "us-central1",
            "-SourceRoot",
            str(source),
            "-Apply",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
    )


def test_powershell_scripts_parse_without_execution() -> None:
    for script in (PROVISION, DEPLOY):
        command = (
            "$errors=$null; "
            f"[System.Management.Automation.Language.Parser]::ParseFile('{script}',"
            "[ref]$null,[ref]$errors) | Out-Null; "
            "if ($errors.Count) { $errors | ForEach-Object { $_.ToString() }; exit 1 }"
        )
        result = subprocess.run(
            [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert result.returncode == 0, result.stdout + result.stderr


def test_container_context_excludes_data_pdfs_and_credentials() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    assert dockerignore[0] == "**"
    assert "!src/**" in dockerignore
    assert "!pyproject.toml" in dockerignore
    assert "!uv.lock" in dockerignore
    assert all("data" not in line.lower() for line in dockerignore[1:])
    assert all(".env" not in line.lower() for line in dockerignore[1:])
    assert "python:3.13-slim" in dockerfile
    assert "uv sync --frozen --no-dev --no-editable" in dockerfile
    assert "USER app" in dockerfile
    assert "${PORT:-8080}" in dockerfile
    assert "+'/health'" in dockerfile
    assert "healthz" not in dockerfile
    assert "COPY ." not in dockerfile
    assert "src/**/__pycache__/" in dockerignore
    assert "src/**/*.py[cod]" in dockerignore


def _webp_bytes(color: tuple[int, int, int]) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (3, 2), color).save(stream, format="WEBP", lossless=True)
    return stream.getvalue()


class _SmokeHandler(BaseHTTPRequestHandler):
    access_code = "top-secret-never-print"
    session_token = "opaque-session-token-never-print"
    unavailable_movie_id = "1970_MTXD_001"
    extra_recommendation: ClassVar[str | None] = None
    requested_posters: ClassVar[list[str]] = []
    poster_request_headers: ClassVar[list[tuple[str, str]]] = []
    poster_barrier: ClassVar[threading.Barrier | None] = None
    poster_active: ClassVar[int] = 0
    poster_max_active: ClassVar[int] = 0
    poster_lock: ClassVar[threading.Lock] = threading.Lock()
    posters: ClassVar[dict[str, bytes]] = {
        "1978_ZQ_001": _webp_bytes((255, 0, 0)),
        "1982_ZJPD_001": _webp_bytes((0, 0, 255)),
    }

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:
        if self.path in {"/header-success", "/header-error"}:
            body = b"header-value-preservation"
            self.send_response(200 if self.path == "/header-success" else 418)
            self.send_header("X-CaSe-Probe", "MiXeD Value, 123")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/health":
            self._json(200, {"status": "ok"})
            return
        if self.path == "/api/config":
            if not self._authenticated():
                self._json(401, {"detail": "authentication required"})
                return
            self._json(
                200,
                {
                    "access_mode": "restricted_demo",
                    "rag_release_id": "v1.2-demo",
                    "status": "active",
                    "embedding_model": "gemini-embedding-2",
                    "embedding_dimension": 768,
                    "generation_model": "gemini-3.5-flash-lite",
                    "poster_authority_sha256": (
                        "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
                    ),
                    "counts": {
                        "movies": 4658,
                        "media_assets": 4658,
                        "metadata_passages": 4658,
                        "movie_documents": 2,
                        "pdf_passages": 6,
                        "embeddings": 4664,
                    },
                    "facets": {
                        "total": 4658,
                        "tier_s": 50,
                        "tier_a": 313,
                        "tier_b": 4295,
                        "pilot_movies": 24,
                    },
                },
            )
            return
        if self.path.startswith("/api/posters/"):
            if not self._authenticated():
                self._json(401, {"detail": "authentication required"})
                return
            movie_id = self.path.rsplit("/", 1)[-1]
            self.requested_posters.append(movie_id)
            poster = self.posters.get(movie_id)
            if poster is None:
                self._json(404, {"detail": "not found"})
                return
            handler = type(self)
            handler.poster_request_headers.append(
                (self.headers.get("Cookie", ""), self.headers.get("User-Agent", ""))
            )
            barrier = handler.poster_barrier
            if barrier is not None:
                with handler.poster_lock:
                    handler.poster_active += 1
                    handler.poster_max_active = max(
                        handler.poster_max_active, handler.poster_active
                    )
                try:
                    barrier.wait(timeout=5)
                finally:
                    with handler.poster_lock:
                        handler.poster_active -= 1
            self.send_response(200)
            self.send_header("content-type", "image/webp")
            self.send_header("Content-Length", str(len(poster)))
            self.send_header("cache-control", "private, no-store")
            self.send_header("x-rag-rights-status", "unknown")
            self.end_headers()
            self.wfile.write(poster)
            return
        self._json(404, {"detail": "not found"})

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        payload = json.loads(body or b"{}")
        if self.path == "/api/session":
            if payload.get("access_code") != self.access_code:
                self._json(401, {"detail": "invalid demo code"})
                return
            self.send_response(204)
            self.send_header(
                "Set-Cookie",
                f"rag_demo_session={self.session_token}; Path=/; HttpOnly",
            )
            self.end_headers()
            return
        if self.path == "/api/chat":
            if not self._authenticated():
                self._json(401, {"detail": "authentication required"})
                return
            question = str(payload.get("question", ""))
            if "只推薦 S 級" in question:
                movies = [
                    ("1978_ZQ_001", "喜劇 / 動作", "S", "/api/posters/1978_ZQ_001"),
                    ("1982_ZJPD_001", "喜劇 / 動作", "S", "/api/posters/1982_ZJPD_001"),
                    ("S_WITHOUT_POSTER", "喜劇", "S", None),
                ]
                if self.extra_recommendation == "s_tier":
                    movies.append(("S_EXTRA", "喜劇", "S", None))
                self._recommendations(movies)
                return
            if "再推薦" in question:
                history = payload.get("history")
                if not isinstance(history, list) or not history:
                    self._json(422, {"detail": "history required"})
                    return
                movies = [
                    ("FOLLOWUP_001", "喜劇", "A", None),
                    ("FOLLOWUP_002", "動作 / 喜劇", "B", None),
                    ("FOLLOWUP_003", "喜劇", "S", None),
                ]
                if self.extra_recommendation == "followup":
                    movies.append(("FOLLOWUP_004", "喜劇", "A", None))
                self._recommendations(movies)
                return
            if "推薦三部喜劇" in question:
                self._recommendations(
                    [
                        ("1978_ZQ_001", "喜劇 / 動作", "S", "/api/posters/1978_ZQ_001"),
                        ("1982_ZJPD_001", "喜劇 / 動作", "S", "/api/posters/1982_ZJPD_001"),
                        ("2016_SFB_001", "喜劇", "B", None),
                    ]
                )
                return
            if "最佳拍檔" in question:
                citation_id = "pdf:aces-go-places-deep-analysis-v1:p2"
                movie_id = "1982_ZJPD_001"
                page = 2
                kind = "pdf_page"
            elif "美學" in question:
                citation_id = "pdf:drunken-master-deep-analysis-v1:p1"
                movie_id = "1978_ZQ_001"
                page = 1
                kind = "pdf_page"
            else:
                citation_id = "metadata:1978_ZQ_001"
                movie_id = "1978_ZQ_001"
                page = None
                kind = "movie_metadata"
            if "滿天星斗" in question:
                citation_id = "metadata:1970_MTXD_001"
                movie_id = "1970_MTXD_001"
                page = None
                kind = "movie_metadata"
            self._json(
                200,
                {
                    "answer_markdown": f"受控答案 [{citation_id}]",
                    "citations": [
                        {
                            "citation_id": citation_id,
                            "movie_id": movie_id,
                            "movie_title": "測試電影",
                            "source_kind": kind,
                            "page_number": page,
                            "source_filename": "analysis.pdf" if page else None,
                            "excerpt": "受控摘錄",
                        }
                    ],
                    "movies": [
                        {
                            "movie_id": movie_id,
                            "poster_url": (
                                None
                                if movie_id == self.unavailable_movie_id
                                else f"/api/posters/{movie_id}"
                            ),
                        }
                    ],
                },
            )
            return
        self._json(404, {"detail": "not found"})

    def _recommendations(
        self, movies: list[tuple[str, str, str, str | None]]
    ) -> None:
        self._json(
            200,
            {
                "answer_markdown": "受控推薦",
                "citations": [
                    {
                        "citation_id": f"metadata:{movie_id}",
                        "movie_id": movie_id,
                        "movie_title": "測試電影",
                        "source_kind": "movie_metadata",
                        "page_number": None,
                        "source_filename": None,
                        "excerpt": "受控摘錄",
                    }
                    for movie_id, _genre, _tier, _poster in movies
                ],
                "movies": [
                    {
                        "movie_id": movie_id,
                        "chinese_title": "測試電影",
                        "english_title": "Fixture",
                        "release_date": "2000-01-01",
                        "director": "測試導演",
                        "cast": "測試演員",
                        "genre": genre,
                        "tier": tier,
                        "pilot_movie": False,
                        "poster_url": poster,
                    }
                    for movie_id, genre, tier, poster in movies
                ],
            },
        )

    def do_DELETE(self) -> None:
        if self.path == "/api/session":
            self.send_response(204)
            self.send_header("Set-Cookie", "rag_demo_session=; Max-Age=0; Path=/; HttpOnly")
            self.end_headers()
            return
        self._json(404, {"detail": "not found"})

    def _authenticated(self) -> bool:
        return (
            f"rag_demo_session={self.session_token}"
            in self.headers.get("Cookie", "")
        )

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _smoke_server(*, poster_barrier: threading.Barrier | None = None) -> Iterator[str]:
    _SmokeHandler.requested_posters = []
    _SmokeHandler.poster_request_headers = []
    _SmokeHandler.poster_barrier = poster_barrier
    _SmokeHandler.poster_active = 0
    _SmokeHandler.poster_max_active = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SmokeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        _SmokeHandler.poster_barrier = None
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@contextmanager
def _redirecting_poster_servers() -> Iterator[tuple[str, str, list[str]]]:
    sink_cookies: list[str] = []
    poster = _SmokeHandler.posters["1978_ZQ_001"]

    class SinkHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_GET(self) -> None:
            sink_cookies.append(self.headers.get("Cookie", ""))
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Content-Length", str(len(poster)))
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-RAG-Rights-Status", "unknown")
            self.end_headers()
            self.wfile.write(poster)

    sink = ThreadingHTTPServer(("127.0.0.1", 0), SinkHandler)
    sink_thread = threading.Thread(target=sink.serve_forever, daemon=True)
    sink_thread.start()
    sink_host, sink_port = sink.server_address
    sink_url = f"http://{sink_host}:{sink_port}"

    class RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"{sink_url}/captured-poster")
            self.end_headers()

    origin = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    origin_thread = threading.Thread(target=origin.serve_forever, daemon=True)
    origin_thread.start()
    try:
        origin_host, origin_port = origin.server_address
        yield f"http://{origin_host}:{origin_port}", sink_url, sink_cookies
    finally:
        origin.shutdown()
        origin_thread.join(timeout=5)
        origin.server_close()
        sink.shutdown()
        sink_thread.join(timeout=5)
        sink.server_close()


@pytest.mark.parametrize(
    ("path", "expected_status"),
    [("/header-success", 200), ("/header-error", 418)],
)
def test_live_smoke_request_casefolds_success_and_error_headers_without_changing_values(
    path: str, expected_status: int
) -> None:
    module_spec = importlib.util.spec_from_file_location("header_case_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)

    with _smoke_server() as base_url:
        result = module._request(
            urllib.request.build_opener(),
            base_url,
            "GET",
            path,
            timeout=5,
        )

    assert result.status == expected_status
    assert result.body == b"header-value-preservation"
    assert result.headers["x-case-probe"] == "MiXeD Value, 123"
    assert result.headers["content-type"] == "application/octet-stream"
    assert all(name == name.casefold() for name in result.headers)


@pytest.mark.parametrize("configured", [None, "0" * 64])
def test_live_smoke_requires_exact_poster_authority_digest(configured: str | None) -> None:
    """Breaks if live acceptance can approve an unreviewed poster-serving decision."""
    module_spec = importlib.util.spec_from_file_location("authority_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    payload: dict[str, object] = {
        "access_mode": "restricted_demo",
        "rag_release_id": "v1.2-demo",
        "status": "active",
        "embedding_model": "gemini-embedding-2",
        "embedding_dimension": 768,
        "generation_model": "gemini-3.5-flash-lite",
        "counts": {
            "movies": 4658,
            "media_assets": 4658,
            "metadata_passages": 4658,
            "movie_documents": 2,
            "pdf_passages": 6,
            "embeddings": 4664,
        },
        "facets": {
            "total": 4658,
            "tier_s": 50,
            "tier_a": 313,
            "tier_b": 4295,
            "pilot_movies": 24,
        },
    }
    if configured is not None:
        payload["poster_authority_sha256"] = configured
    result = module.HttpResult(200, {}, json.dumps(payload).encode("utf-8"))

    with pytest.raises(module.SmokeFailure, match="release contract"):
        module._assert_config(result)


def test_live_smoke_fetches_returned_posters_concurrently_with_isolated_mobile_requests(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Breaks if poster workers share auth state, serialize, or omit the mobile contract."""
    module_spec = importlib.util.spec_from_file_location("parallel_mobile_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    answer = {
        "movies": [
            {
                "movie_id": movie_id,
                "poster_url": f"/api/posters/{movie_id}",
            }
            for movie_id in ("1978_ZQ_001", "1982_ZJPD_001")
        ]
    }
    cookie_header = f"rag_demo_session={_SmokeHandler.session_token}"

    with _smoke_server(poster_barrier=threading.Barrier(2)) as base_url:
        module._assert_returned_posters(base_url, answer, 5, cookie_header)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert _SmokeHandler.session_token not in captured.out + captured.err
    assert _SmokeHandler.poster_max_active == 2
    assert _SmokeHandler.poster_active == 0
    assert len(_SmokeHandler.poster_request_headers) == 2
    assert all(cookie == cookie_header for cookie, _user_agent in _SmokeHandler.poster_request_headers)
    assert all(
        "iPhone" in user_agent and "Mobile" in user_agent
        for _cookie, user_agent in _SmokeHandler.poster_request_headers
    )


def test_live_smoke_refuses_cross_origin_poster_redirect_without_forwarding_cookie() -> None:
    """Breaks if a poster redirect can carry the authenticated Cookie to another origin."""
    module_spec = importlib.util.spec_from_file_location("redirect_safe_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    answer = {
        "movies": [
            {
                "movie_id": "1978_ZQ_001",
                "poster_url": "/api/posters/1978_ZQ_001",
            }
        ]
    }
    cookie_header = f"rag_demo_session={_SmokeHandler.session_token}"
    failure: Exception | None = None

    with _redirecting_poster_servers() as (origin_url, sink_url, sink_cookies):
        assert urllib.parse.urlsplit(origin_url).netloc != urllib.parse.urlsplit(sink_url).netloc
        try:
            module._assert_returned_posters(origin_url, answer, 5, cookie_header)
        except module.SmokeFailure as exc:
            failure = exc

    assert sink_cookies == []
    assert failure is not None
    assert "redirect" in str(failure)


@pytest.mark.parametrize(
    "answer_markdown",
    [
        "目前沒有足夠的檢索證據回答這個問題。",
        "抱歉，我無法推薦三部電影。",
        "I am unable to recommend three films.",
    ],
)
def test_live_smoke_rejects_refusal_language_in_successful_chat_payloads(
    answer_markdown: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if an HTTP-200 refusal can satisfy the live answer gate."""
    module_spec = importlib.util.spec_from_file_location("refusal_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    payload = {
        "answer_markdown": answer_markdown,
        "citations": [{"citation_id": "metadata:A", "movie_id": "A"}],
        "movies": [{"movie_id": "A", "poster_url": None}],
    }
    monkeypatch.setattr(
        module,
        "_request",
        lambda *_args, **_kwargs: module.HttpResult(
            200,
            {"content-type": "application/json"},
            json.dumps(payload).encode("utf-8"),
        ),
    )

    with pytest.raises(module.SmokeFailure, match="refusal"):
        module._chat(urllib.request.build_opener(), "http://localhost", "question", 5)


def test_live_smoke_requires_exact_ordered_citation_card_equality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if set equality disguises reversed or extra recommendation evidence."""
    module_spec = importlib.util.spec_from_file_location("ordered_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    payload = {
        "answer_markdown": "受控推薦。",
        "citations": [
            {"citation_id": "metadata:B", "movie_id": "B"},
            {"citation_id": "metadata:A", "movie_id": "A"},
        ],
        "movies": [
            {"movie_id": "A", "poster_url": None},
            {"movie_id": "B", "poster_url": None},
        ],
    }
    monkeypatch.setattr(
        module,
        "_request",
        lambda *_args, **_kwargs: module.HttpResult(
            200,
            {"content-type": "application/json"},
            json.dumps(payload).encode("utf-8"),
        ),
    )

    with pytest.raises(module.SmokeFailure, match="ordered citation/card"):
        module._chat(urllib.request.build_opener(), "http://localhost", "question", 5)


def test_live_smoke_allows_repeated_page_citations_for_one_ordered_movie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if repeated evidence pages are mistaken for extra movie cards."""
    module_spec = importlib.util.spec_from_file_location("repeated_page_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    payload = {
        "answer_markdown": "兩頁證據支持同一部電影。",
        "citations": [
            {"citation_id": "pdf:A:p1", "movie_id": "A"},
            {"citation_id": "pdf:A:p2", "movie_id": "A"},
        ],
        "movies": [{"movie_id": "A", "poster_url": None}],
    }
    monkeypatch.setattr(
        module,
        "_request",
        lambda *_args, **_kwargs: module.HttpResult(
            200,
            {"content-type": "application/json"},
            json.dumps(payload).encode("utf-8"),
        ),
    )

    assert module._chat(
        urllib.request.build_opener(), "http://localhost", "question", 5
    ) == payload


def test_live_smoke_recommendations_require_raw_one_to_one_citation_card_order() -> None:
    """Breaks if duplicate recommendation citations collapse into one accepted card."""
    module_spec = importlib.util.spec_from_file_location("one_to_one_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    payload = {
        "answer_markdown": "受控推薦。",
        "citations": [
            {"citation_id": "metadata:A:first", "movie_id": "A"},
            {"citation_id": "metadata:A:duplicate", "movie_id": "A"},
        ],
        "movies": [
            {
                "movie_id": "A",
                "genre": "喜劇",
                "tier": "S",
                "poster_url": None,
            }
        ],
    }

    with pytest.raises(module.SmokeFailure, match="recommendation citation/card"):
        module._movie_cards(payload)


@pytest.mark.parametrize("extra_recommendation", ["followup", "s_tier"])
def test_live_smoke_requires_exactly_three_results_for_every_recommendation_turn(
    extra_recommendation: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Breaks if follow-up or S-tier acceptance permits more than three cards."""
    module_spec = importlib.util.spec_from_file_location(
        f"exact_three_{extra_recommendation}_live_smoke", SMOKE
    )
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    module._EXPECTED_POSTERS = {
        movie_id: {
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
            "mime_type": "image/webp",
            "rights_status": "unknown",
        }
        for movie_id, body in _SmokeHandler.posters.items()
    }
    _SmokeHandler.extra_recommendation = extra_recommendation
    try:
        with _smoke_server() as base_url:
            monkeypatch.setenv("RAG_DEMO_ACCESS_KEY", _SmokeHandler.access_code)
            monkeypatch.setattr(
                sys,
                "argv",
                [str(SMOKE), "--base-url", base_url],
            )
            exit_code = module.main()
    finally:
        _SmokeHandler.extra_recommendation = None

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert report["passed"] is False
    assert "contract failed" in report["error"]


def test_live_smoke_executes_full_contract_and_atomically_writes_redacted_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module_spec = importlib.util.spec_from_file_location("task6_live_smoke", SMOKE)
    assert module_spec is not None and module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    module._EXPECTED_POSTERS = {
        movie_id: {
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
            "mime_type": "image/webp",
            "rights_status": "unknown",
        }
        for movie_id, body in _SmokeHandler.posters.items()
    }
    output = tmp_path / "nested" / "smoke.json"
    with _smoke_server() as base_url:
        monkeypatch.setenv("RAG_DEMO_ACCESS_KEY", _SmokeHandler.access_code)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                str(SMOKE),
                "--base-url",
                base_url,
                "--access-code-env",
                "RAG_DEMO_ACCESS_KEY",
                "--output",
                str(output),
            ],
        )
        exit_code = module.main()

    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert _SmokeHandler.access_code not in captured.out
    assert _SmokeHandler.access_code not in captured.err
    assert _SmokeHandler.session_token not in captured.out
    assert _SmokeHandler.session_token not in captured.err
    assert output.is_file()
    assert not list(output.parent.glob(f".{output.name}.*.tmp"))
    assert output.read_text(encoding="utf-8").strip() == captured.out.strip()
    report = json.loads(captured.out)
    assert _SmokeHandler.session_token not in json.dumps(report)
    assert report["passed"] is True
    assert report["access_code"] == "[REDACTED]"
    assert report["checks"] == {
        "authenticated_config": True,
        "comedy_exact_three": True,
        "deep_aces_go_places": True,
        "deep_drunken_master": True,
        "followup_inherits_comedy_and_excludes_prior": True,
        "login": True,
        "logout": True,
        "metadata_answer": True,
        "known_unavailable_poster": True,
        "known_unavailable_poster_card": True,
        "poster_aces_go_places": True,
        "poster_drunken_master": True,
        "returned_posters": True,
        "post_logout_chat_rejected": True,
        "post_logout_config_rejected": True,
        "public_health": True,
        "s_tier_only_excludes_b_tier": True,
        "unauthenticated_chat_rejected": True,
        "unauthenticated_poster_rejected": True,
    }
    assert _SmokeHandler.requested_posters.count("1978_ZQ_001") == 5
    assert _SmokeHandler.requested_posters.count("1982_ZJPD_001") == 4
    assert _SmokeHandler.requested_posters.count(_SmokeHandler.unavailable_movie_id) == 1
