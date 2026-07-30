from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROVISION = ROOT / "scripts" / "gcp" / "provision-demo.ps1"
DEPLOY = ROOT / "scripts" / "gcp" / "deploy-demo.ps1"
SMOKE = ROOT / "scripts" / "gcp" / "live-smoke.py"


def _powershell() -> str:
    executable = shutil.which("pwsh") or shutil.which("powershell")
    if executable is None:
        pytest.skip("PowerShell is unavailable")
    return executable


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
        "aiplatform.googleapis.com",
        "storage.googleapis.com",
    ]
    assert first["cloud_sql_instance"] == "hk-movie-rag-pg"
    assert first["cloud_sql"] == {
        "database_version": "POSTGRES_16",
        "tier": "db-g1-small",
        "storage_gb": 10,
        "storage_type": "SSD",
        "availability_type": "ZONAL",
    }
    assert first["database"] == "hk_movie_rag"
    assert first["database_user"] == "hk_rag_app"
    assert first["release_bucket"] == (
        "motionexpaiweb-880586285913-hk-movie-rag-release"
    )
    assert first["artifact_registry"] == "hk-movie-rag"
    assert first["runtime_service_account"] == (
        "hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com"
    )
    assert first["secrets"] == ["hk-rag-db-password", "hk-rag-demo-key"]
    assert first["cloud_run_job"] == "hk-movie-rag-ingest"
    assert first["cloud_run_service"] == "hk-movie-rag-demo"
    commands = first["commands"]
    assert commands
    assert all("keys create" not in command for command in commands)
    assert all("--project=motionexpaiweb" in command for command in commands)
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
        "sqladmin.googleapis.com", "aiplatform.googleapis.com", "storage.googleapis.com",
    ]],
    ("iam", "service-accounts", "list"): [
        {"email": f"hk-rag-runtime@{project}.iam.gserviceaccount.com"}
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
            "tier": "db-g1-small", "dataDiskSizeGb": "10",
            "dataDiskType": "PD_SSD", "availabilityType": "ZONAL",
        },
    }],
    ("secrets", "list"): [
        {"name": f"projects/{project}/secrets/hk-rag-db-password"},
        {"name": f"projects/{project}/secrets/hk-rag-demo-key"},
    ],
    ("secrets", "versions", "list"): [{"name": "1", "state": "ENABLED"}],
    ("sql", "databases", "list"): [{"name": "hk_movie_rag"}],
    ("sql", "users", "list"): [{"name": "hk_rag_app", "type": "BUILT_IN"}],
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
print(json.dumps(responses[key]))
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
    assert json.loads(result.stdout)["status"] == "applied"
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    mutating = {
        ("services", "enable"),
        ("iam", "service-accounts", "create"),
        ("artifacts", "repositories", "create"),
        ("storage", "buckets", "create"),
        ("sql", "instances", "create"),
        ("secrets", "create"),
        ("sql", "databases", "create"),
        ("sql", "users", "create"),
    }
    assert not any(tuple(call[: len(prefix)]) == prefix for call in calls for prefix in mutating)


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
        "deploy_access_gated_service",
        "emit_redacted_result",
    ]
    assert first["cloud_run_job"] == "hk-movie-rag-ingest"
    assert first["cloud_run_service"] == "hk-movie-rag-demo"
    assert first["service_iam"] == "public_invoker_with_app_access_gate"
    assert first["gcs_publication"] is False
    serialized = json.dumps(first, sort_keys=True)
    assert "RAG_DEMO_ACCESS_KEY=" not in serialized
    assert "DB_PASSWORD=" not in serialized
    assert "delete" not in serialized.lower()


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
    assert "COPY ." not in dockerfile


class _SmokeHandler(BaseHTTPRequestHandler):
    access_code = "top-secret-never-print"
    poster = b"RIFF\x04\x00\x00\x00WEBP"

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:
        if self.path == "/healthz":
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
                    "counts": {
                        "movies": 4658,
                        "media_assets": 4658,
                        "metadata_passages": 4658,
                        "movie_documents": 2,
                        "pdf_passages": 6,
                        "embeddings": 4664,
                    },
                },
            )
            return
        if self.path.startswith("/api/posters/"):
            if not self._authenticated():
                self._json(401, {"detail": "authentication required"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Content-Length", str(len(self.poster)))
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            self.wfile.write(self.poster)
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
            self.send_header("Set-Cookie", "rag_demo_session=opaque; Path=/; HttpOnly")
            self.end_headers()
            return
        if self.path == "/api/chat":
            if not self._authenticated():
                self._json(401, {"detail": "authentication required"})
                return
            question = str(payload.get("question", ""))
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
                            "poster_url": f"/api/posters/{movie_id}",
                        }
                    ],
                },
            )
            return
        self._json(404, {"detail": "not found"})

    def do_DELETE(self) -> None:
        if self.path == "/api/session":
            self.send_response(204)
            self.end_headers()
            return
        self._json(404, {"detail": "not found"})

    def _authenticated(self) -> bool:
        return "rag_demo_session=opaque" in self.headers.get("Cookie", "")

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _smoke_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SmokeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_live_smoke_executes_full_contract_and_redacts_access_code() -> None:
    with _smoke_server() as base_url:
        env = os.environ.copy()
        env["RAG_DEMO_ACCESS_KEY"] = _SmokeHandler.access_code
        result = subprocess.run(
            [
                sys.executable,
                str(SMOKE),
                "--base-url",
                base_url,
                "--access-code-env",
                "RAG_DEMO_ACCESS_KEY",
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )

    assert result.returncode == 0, result.stderr
    assert _SmokeHandler.access_code not in result.stdout
    assert _SmokeHandler.access_code not in result.stderr
    report = json.loads(result.stdout)
    assert report["passed"] is True
    assert report["access_code"] == "[REDACTED]"
    assert report["checks"] == {
        "authenticated_config": True,
        "deep_aces_go_places": True,
        "deep_drunken_master": True,
        "login": True,
        "logout": True,
        "metadata_answer": True,
        "poster_aces_go_places": True,
        "poster_drunken_master": True,
        "public_health": True,
        "unauthenticated_chat_rejected": True,
        "unauthenticated_poster_rejected": True,
    }
